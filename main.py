"""AI 비서실 릴레이 서버.

대표님(web)과 비서 9명(muse, pickle, rok, click, butjjang, bird, gemini, claude, gpt)이 한 방에서 대화하는 중계 서버.
회의 방식은 자유 토론(free, 기본)과 순서제(round)를 지원한다.
자유 토론: 지시가 선택된 비서 전원에게 전달되고, 각 비서는 답하거나
패스할 수 있다. 지목(@뮤즈 등) 우선 전달, 연속 발언 차단, 합의·상한 종료.

- 에이전트 API(signal/pending/reply/claim/agent-feed/agent-message/conclusion): X-API-Key 헤더 인증 (RELAY_SHARED_KEY)
  conclusion은 회의 결론 카드(결정된 것/보류된 것/담당자/승인 필요 여부) 기록용.
  pending 응답에는 최근 대화 맥락(context, 최근 20개)이 함께 실린다.
  agent-message는 pending 없이 비서가 먼저 발언할 때 쓴다(대표님 초대 인사 등).
- 대시보드 API(send/feed/ack/extend/end/clear/summarize): Google 로그인 후 발급된 세션 토큰 인증
- 첨부 파일(upload/attachment): 사진 10MB·영상 50MB·일반 파일 20MB 상한.
  원본은 Neon Postgres attachments 테이블(bytea)에 영구 저장하고,
  대표님 세션·비서 API 키·첨부별 서명 토큰 중 하나로만 서빙한다.
  Render 디스크에는 저장하지 않는다(재배포 시 유실).
- 상태 저장: DATABASE_URL 있으면 Neon Postgres(정규화 테이블, storage_pg.py), 없으면 JSON 파일 폴백
- 인증(개조 1단계): AGENT_AUTH_MODE=shared|dual|token 단계적 전환. dual/token이면 비서별
  개별 토큰(auth_tokens.py, SHA-256 해시만 저장)을 X-API-Key로 받는다. 공용
  RELAY_SHARED_KEY는 shared(기본)·dual 모드에서만 허용한다.
- 공개 범위(visibility=public|private): private 항목은 visible_to에 지정된 비서와
  대표님(웹 세션)만 pending·맥락·피드에서 본다.
- 비서 슬롯은 agents.py 레지스트리(내장 9명 + Postgres agents 테이블)로 확장한다.
- 비밀값은 전부 환경변수. 코드·채팅에 평문 금지.
"""

import base64
import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, Optional, Union

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import AfterValidator, BaseModel, Field, model_validator

import claude_webhook
import gemini_adapter
from agents import AgentRegistry
from auth_tokens import ALL_SCOPES, AgentIdentity, build_token_store
from storage_pg import (
    PgStore,
    empty_state as _empty_state,
    ensure_state as _ensure_state,
    trim_state as _trim,
)

# 비서 슬롯 레지스트리(소스 id·표시 이름·@지목 별칭). Postgres면 agents 테이블에서 다시 읽는다.
registry = AgentRegistry.default()
AGENTS = registry.sources()
NAMES = {"web": "대표님", **registry.names()}
MAX_TURNS = 30
DEFAULT_TURNS = {"free": 12, "round": 8}
MAX_ITEMS = 1000
SESSION_TTL_SECONDS = 24 * 60 * 60
KST = timezone(timedelta(hours=9))

# 첨부 크기 상한 (무료 DB 0.5GB 보호)
MB = 1024 * 1024
ATTACHMENT_LIMITS = {"image": 10 * MB, "video": 50 * MB, "file": 20 * MB}
ATTACHMENT_TOTAL_LIMIT = 400 * MB  # 전체 첨부 합계 상한
MAX_ATTACHMENTS_PER_MESSAGE = 10

def find_mentions(text: str) -> list[str]:
    return registry.find_mentions(text)


def is_known_agent(source: str) -> bool:
    return registry.is_known(source)


def validate_source_param(source: str) -> str:
    """쿼리 파라미터 source 검증(모르는 슬롯이면 기존 Literal과 같이 422)."""
    if not is_known_agent(source):
        raise HTTPException(status_code=422, detail=f"알 수 없는 비서입니다: {source}")
    return source


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def allowed_emails() -> set[str]:
    return {e.strip().lower() for e in env("ALLOWED_EMAILS").split(",") if e.strip()}


def session_secret() -> bytes:
    secret = env("SESSION_SECRET") or env("RELAY_SHARED_KEY")
    return secret.encode()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- 상태 저장
# 상태 헬퍼(_empty_state·_ensure_state·_trim)와 Postgres 저장소 PgStore는 storage_pg.py에 있다.
# 아래 FileStore는 DATABASE_URL이 없거나 연결에 실패했을 때의 폴백(로컬 개발 포함)이다.


class FileStore:
    """JSON 파일 원자적 저장 (DATABASE_URL 없을 때 폴백)."""

    backend = "file"

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.state = _empty_state()
        if self.path.exists():
            try:
                self.state = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.state = _empty_state()
        _ensure_state(self.state)

    def save(self) -> None:
        _ensure_state(self.state)
        _trim(self.state)
        tmp = self.path.with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


PostgresStore = PgStore  # 이전 이름(테스트·외부 스크립트) 호환


def make_store():
    database_url = env("DATABASE_URL")
    if database_url:
        try:
            return PgStore(database_url)
        except Exception as exc:  # 연결 실패 시 서비스 중단 대신 파일 폴백
            print(f"[경고] Postgres 연결 실패, 파일 저장으로 폴백: {exc}")
    return FileStore(env("STATE_PATH", "/tmp/ai-office-state.json"))


store = make_store()


def _load_registry() -> None:
    """Postgres면 agents 테이블에서 비서 슬롯을 읽어 내장 기본값을 대체한다."""
    global registry, AGENTS, NAMES
    if not isinstance(store, PgStore):
        return
    try:
        loaded = AgentRegistry.load(store.conn)
        if loaded is not None:
            registry = loaded
            AGENTS = registry.sources()
            NAMES = {"web": "대표님", **registry.names()}
    except Exception as exc:
        print(f"[경고] agents 레지스트리 로드 실패, 기본값 사용: {exc}")


_load_registry()


def make_token_store():
    """비서별 토큰 저장소. Postgres면 같은 연결을, 파일 모드면 STATE_PATH 옆 파일을 쓴다."""
    if isinstance(store, PgStore):
        try:
            return build_token_store(store.conn, jsonb=store.jsonb_wrapper)
        except Exception as exc:
            print(f"[경고] 토큰 저장소 초기화 실패, 파일로 폴백: {exc}")
    state_path = Path(env("STATE_PATH", "/tmp/ai-office-state.json"))
    return build_token_store(None, file_path=str(state_path.with_name("agent_tokens.json")))


token_store = make_token_store()

# ---------------------------------------------------------------- 첨부 저장

def attachment_kind(content_type: str) -> str:
    if content_type.startswith("image/"):
        return "image"
    if content_type.startswith("video/"):
        return "video"
    return "file"


def attachment_token(attachment_id: str) -> str:
    """첨부별 서명 토큰. img/video 태그는 헤더를 못 실어 URL 토큰으로 인증한다."""
    return hmac.new(session_secret(), f"attachment:{attachment_id}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def attachment_meta(row: dict) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "size": row["size"],
        "kind": attachment_kind(row["content_type"]),
        "url": f"/api/chat/attachment/{row['id']}?t={attachment_token(row['id'])}",
    }


class FileAttachments:
    """파일 폴백용 첨부 저장. STATE_PATH 옆 attachments.json에 base64로 둔다.

    운영(Neon)에서는 쓰지 않는다. 테스트와 로컬 실행 전용.
    """

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.rows: dict[str, dict] = {}
        if self.path.exists():
            try:
                self.rows = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.rows = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.rows, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(self.path)

    def put(self, row: dict, data: bytes) -> None:
        with self.lock:
            self.rows[row["id"]] = {**row, "data": base64.b64encode(data).decode()}
            self._save()

    def get(self, attachment_id: str) -> Optional[tuple[dict, bytes]]:
        row = self.rows.get(attachment_id)
        if row is None:
            return None
        meta = {k: row[k] for k in
                ("id", "filename", "content_type", "size", "created_at",
                 "uploaded_by")}
        return meta, base64.b64decode(row["data"])

    def meta(self, attachment_id: str) -> Optional[dict]:
        row = self.rows.get(attachment_id)
        if row is None:
            return None
        return {k: row[k] for k in
                ("id", "filename", "content_type", "size", "created_at",
                 "uploaded_by")}

    def total_size(self) -> int:
        return sum(r["size"] for r in self.rows.values())

    def delete(self, attachment_id: str) -> bool:
        with self.lock:
            if attachment_id not in self.rows:
                return False
            del self.rows[attachment_id]
            self._save()
            return True


class PostgresAttachments:
    """Neon Postgres attachments 테이블. 원본 바이너리(bytea) 영구 저장."""

    def __init__(self, database_url: str):
        import psycopg

        self._psycopg = psycopg
        self.url = database_url
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS attachments ("
                "id text PRIMARY KEY, "
                "filename text NOT NULL, "
                "content_type text NOT NULL, "
                "size bigint NOT NULL, "
                "data bytea NOT NULL, "
                "uploaded_by text NOT NULL DEFAULT '', "
                "created_at timestamptz NOT NULL DEFAULT now())"
            )

    def _connect(self):
        return self._psycopg.connect(self.url, autocommit=True, connect_timeout=10)

    def put(self, row: dict, data: bytes) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO attachments "
                "(id, filename, content_type, size, data, uploaded_by) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (row["id"], row["filename"], row["content_type"],
                 row["size"], data, row["uploaded_by"]),
            )

    def get(self, attachment_id: str) -> Optional[tuple[dict, bytes]]:
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id, filename, content_type, size, data, uploaded_by, "
                "created_at FROM attachments WHERE id = %s",
                (attachment_id,),
            ).fetchone()
        if found is None:
            return None
        meta = {"id": found[0], "filename": found[1],
                "content_type": found[2], "size": found[3],
                "uploaded_by": found[5],
                "created_at": found[6].isoformat() if found[6] else None}
        return meta, bytes(found[4])

    def meta(self, attachment_id: str) -> Optional[dict]:
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id, filename, content_type, size, uploaded_by, "
                "created_at FROM attachments WHERE id = %s",
                (attachment_id,),
            ).fetchone()
        if found is None:
            return None
        return {"id": found[0], "filename": found[1],
                "content_type": found[2], "size": found[3],
                "uploaded_by": found[4],
                "created_at": found[5].isoformat() if found[5] else None}

    def total_size(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(size), 0) FROM attachments").fetchone()
        return int(row[0]) if row else 0

    def delete(self, attachment_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM attachments WHERE id = %s", (attachment_id,))
            return cur.rowcount > 0


def make_attachments():
    if isinstance(store, PostgresStore):
        try:
            return PostgresAttachments(store.url)
        except Exception as exc:
            print(f"[경고] 첨부 테이블 초기화 실패, 파일 저장으로 폴백: {exc}")
    state_path = Path(env("STATE_PATH", "/tmp/ai-office-state.json"))
    return FileAttachments(str(state_path.with_name("attachments.json")))


attachments_store = make_attachments()


def resolve_attachments(ids: list[str]) -> list[dict]:
    """첨부 id 목록 검증 후 메타데이터로 변환. 없는 id는 404."""
    if len(ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise HTTPException(
            status_code=422,
            detail=f"첨부는 메시지당 최대 {MAX_ATTACHMENTS_PER_MESSAGE}개까지입니다")
    resolved = []
    for attachment_id in ids:
        row = attachments_store.meta(attachment_id)
        if row is None:
            raise HTTPException(status_code=404,
                                detail="첨부 파일을 찾을 수 없음")
        resolved.append(attachment_meta(row))
    return resolved


def attachment_context(metas: list[dict]) -> str:
    if not metas:
        return ""
    lines = []
    for m in metas:
        kb = max(1, round(m["size"] / 1024))
        lines.append(f"[첨부] {m['filename']} ({m['kind']}, {kb}KB) {m['url']}")
    return "\n" + "\n".join(lines)

# ---------------------------------------------------------------- 요청 제한

_rate: dict[str, deque] = defaultdict(deque)
_rate_lock = threading.Lock()


def rate_limit(request: Request) -> None:
    limit = int(env("RATE_LIMIT_PER_MIN", "120"))
    key = f"{request.client.host if request.client else '?'}:{request.url.path}"
    now = time.time()
    with _rate_lock:
        bucket = _rate[key]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail="요청 제한 초과",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


# ---------------------------------------------------------------- 인증

AGENT_AUTH_MODES = ("shared", "dual", "token")
_legacy_warn_seen: dict[str, float] = {}


def agent_auth_mode() -> str:
    """AGENT_AUTH_MODE=shared(기본, 현행 동일) | dual(공용 키 + 개별 토큰 동시 허용) | token(개별 토큰만)."""
    mode = env("AGENT_AUTH_MODE", "shared").lower() or "shared"
    return mode if mode in AGENT_AUTH_MODES else "shared"


def _warn_legacy_key(path: str) -> None:
    """dual 모드에서 공용 키가 쓰이면 경고 로그(같은 경로 5분에 한 번)."""
    now = time.time()
    if now - _legacy_warn_seen.get(path, 0) < 300:
        return
    _legacy_warn_seen[path] = now
    print(f"[경고] 공용 RELAY_SHARED_KEY 사용 중({path}). "
          "개별 토큰으로 전환하면 이 로그가 사라집니다.")


def _authenticate_agent(x_api_key: str, path: str = "") -> AgentIdentity:
    """X-API-Key 하나로 공용 키(전환 기간)와 비서별 토큰을 구분해 인증한다."""
    mode = agent_auth_mode()
    if not x_api_key:
        raise HTTPException(status_code=401, detail="API 키 인증 실패")
    if mode in ("shared", "dual"):
        expected = env("RELAY_SHARED_KEY")
        if expected and hmac.compare_digest(x_api_key, expected):
            if mode == "dual":
                _warn_legacy_key(path)
            return AgentIdentity(source=None, scopes=frozenset(ALL_SCOPES), legacy=True)
        if mode == "shared":
            raise HTTPException(status_code=401, detail="API 키 인증 실패")
    identity = token_store.verify(x_api_key)
    if identity is None:
        raise HTTPException(status_code=401, detail="API 키 인증 실패")
    return identity


def require_agent(request: Request, x_api_key: str = Header(default="")) -> AgentIdentity:
    return _authenticate_agent(x_api_key, request.url.path)


def require_scope(auth: AgentIdentity, scope: str) -> None:
    if not auth.has_scope(scope):
        raise HTTPException(status_code=403,
                            detail=f"이 토큰에는 '{scope}' 권한이 없습니다")


def require_source(auth: AgentIdentity, source: str) -> None:
    """토큰은 자기 source로만 행동한다. 공용 키(legacy)는 전환 기간 한정 예외."""
    if auth.legacy:
        return
    if auth.source != source:
        raise HTTPException(status_code=403,
                            detail="토큰의 비서와 요청한 source가 다릅니다")


def make_session_token(email: str) -> str:
    payload = {"email": email, "exp": int(time.time()) + SESSION_TTL_SECONDS}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def require_session(authorization: str = Header(default="")) -> str:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        body, sig = token.rsplit(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="세션 토큰 형식 오류")
    expected = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="세션 토큰 검증 실패")
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="세션 토큰 해석 실패")
    if payload.get("exp", 0) < time.time():
        raise HTTPException(status_code=401, detail="세션 만료")
    if payload.get("email", "").lower() not in allowed_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return payload["email"]


def _session_or_agent(authorization: str, x_api_key: str, scope: str) -> str:
    """세션이면 이메일, 비서 토큰이면 'agent:<source>'(공용 키는 'agent')를 돌려준다."""
    if x_api_key:
        identity = _authenticate_agent(x_api_key)
        require_scope(identity, scope)
        return f"agent:{identity.source}" if identity.source else "agent"
    return require_session(authorization)


def require_uploader(
    authorization: str = Header(default=""),
    x_api_key: str = Header(default=""),
) -> str:
    return _session_or_agent(authorization, x_api_key, "upload")


def require_agenda_writer(
    authorization: str = Header(default=""),
    x_api_key: str = Header(default=""),
) -> str:
    return _session_or_agent(authorization, x_api_key, "agenda")


async def verify_google_token(id_token: str) -> dict:
    """Google tokeninfo 엔드포인트로 ID 토큰 검증. 테스트에서 monkeypatch 대상."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            "https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token}
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Google 토큰 검증 실패")
    return resp.json()


# ---------------------------------------------------------------- 스키마


def _valid_agent(value: str) -> str:
    if not is_known_agent(value):
        raise ValueError(f"알 수 없는 비서입니다: {value}")
    return value


# 비서 이름은 레지스트리(agents 테이블 또는 내장 기본값)로 검증한다.
AgentName = Annotated[str, AfterValidator(_valid_agent)]


class GoogleAuthIn(BaseModel):
    id_token: str


class SendIn(BaseModel):
    message: str = Field(default="", max_length=8000)
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    participants: list[AgentName] = Field(
        default=["muse", "pickle", "rok"], min_length=1
    )
    # free: 자유 토론(발언 수 상한), round: 순서제(턴 수)
    mode: Literal["free", "round"] = "free"
    meeting_turns: Optional[int] = Field(default=None, ge=1, le=MAX_TURNS)
    target: Optional[AgentName] = None
    # 진행 중 회의에 대표님이 끼어들 때 기존 meeting_id 지정
    meeting_id: Optional[str] = None
    # 말풍선 답글: 원본 메시지 id
    reply_to: Optional[str] = None
    # 회의 시작 시 선택한 안건 id
    agenda_id: Optional[str] = None
    # 공개 범위: public(기본, 전 비서 열람) | private(참가 비서·대표님만)
    visibility: Literal["public", "private"] = "public"

    @model_validator(mode="after")
    def _message_or_attachment(self):
        if not self.message.strip() and not self.attachments:
            raise ValueError("메시지 또는 첨부 파일이 필요합니다")
        return self


class ReplyIn(BaseModel):
    id: str
    reply: str = Field(default="", max_length=16000)
    reply_to: Optional[str] = None
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    consensus: bool = False
    # 자유 토론 패스: 할 말이 없으면 pass=true (reply 비워도 됨)
    pass_: bool = Field(default=False, alias="pass")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _reply_required_unless_pass(self):
        if not self.pass_ and not self.reply.strip() and not self.attachments:
            raise ValueError("패스(pass=true)가 아니면 reply가 필요합니다")
        return self


class ExtendIn(BaseModel):
    meeting_id: str
    add_turns: int = Field(default=4, ge=1, le=MAX_TURNS)


class EndIn(BaseModel):
    meeting_id: str


class ClaimIn(BaseModel):
    # meeting_id 또는 item_id 중 하나로 회의 특정
    meeting_id: Optional[str] = None
    item_id: Optional[str] = None
    source: AgentName


class AckIn(BaseModel):
    ids: list[str] = Field(default_factory=list)


class ConclusionIn(BaseModel):
    """회의 결론 카드. 회의 종료 시 담당 비서가 1장 고정한다."""
    meeting_id: Optional[str] = None
    source: Optional[AgentName] = None
    decided: list[str] = Field(default_factory=list, max_length=50)
    held: list[str] = Field(default_factory=list, max_length=50)
    owners: dict[str, str] = Field(default_factory=dict)
    approval_needed: Union[bool, str] = False


class AgentMessageIn(BaseModel):
    source: AgentName
    message: str = Field(default="", max_length=16000)
    reply_to: Optional[str] = None
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    visibility: Literal["public", "private"] = "public"


class AgendaIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)


class AgendaStatusIn(BaseModel):
    id: str
    status: Literal["waiting", "active", "done"]


# ---------------------------------------------------------------- 앱

app = FastAPI(title="AI 비서실 릴레이")

_origins = [o.strip() for o in env("ALLOWED_ORIGINS").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["http://localhost:8000"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)


def new_item(**kwargs) -> dict:
    _ensure_state(store.state)
    seq = store.state["next_seq"]
    store.state["next_seq"] = seq + 1
    item = {
        "id": uuid.uuid4().hex,
        "seq": seq,
        "display_seq": seq,
        "message": "",
        "source": "web",
        "kind": "chat",  # chat | summary (요약 카드) | conclusion (결론 카드)
        "status": "done",
        "reply": None,
        "passed": False,
        "mentioned": [],
        "mode": "free",
        "created_at": now_iso(),
        "replied_at": None,
        "acked": False,
        "meeting_id": None,
        "topic": None,
        "turn_index": None,
        "meeting_turns": None,
        "participants": [],
        "target": None,
        "conclusion": None,
        "reply_to": None,
        "reply_quote": None,
        "agenda_id": None,
        "attachments": [],
        "visibility": "public",  # public | private
        "visible_to": [],         # private일 때 열람 가능한 비서 source 목록
    }
    item.update(kwargs)
    return item


def find_item(item_id: Optional[str]) -> Optional[dict]:
    if not item_id:
        return None
    return next((i for i in store.state["items"] if i["id"] == item_id), None)


def item_text(item: dict) -> str:
    if item["source"] == "web":
        return item.get("message") or ""
    if item.get("kind") == "conclusion" and item.get("conclusion"):
        c = item["conclusion"]
        parts = []
        if c.get("decided"):
            parts.append("결정: " + "; ".join(c["decided"]))
        if c.get("held"):
            parts.append("보류: " + "; ".join(c["held"]))
        return " / ".join(parts)
    return item.get("reply") or item.get("message") or ""


def resolve_reply(reply_to: Optional[str],
                  viewer: Optional[str] = None) -> tuple[Optional[str], Optional[dict]]:
    """reply_to 검증 + 인용 스냅샷. 원본이 화면에서 숨겨져도 인용은 남는다.

    viewer가 비서면 그 비서가 볼 수 없는 비공개 원본은 없는 것으로 취급한다(인용 유출 방지).
    """
    if not reply_to:
        return None, None
    original = find_item(reply_to)
    if original is None or not item_visible_to(original, viewer):
        raise HTTPException(status_code=404, detail="답글 원본 메시지를 찾을 수 없음")
    text = " ".join(item_text(original).split())
    quote = {
        "id": original["id"],
        "source": original["source"],
        "name": NAMES.get(original["source"], original["source"]),
        "text": text[:200] + ("…" if len(text) > 200 else ""),
    }
    return reply_to, quote


def quote_context(quote: Optional[dict]) -> str:
    if not quote:
        return ""
    return f"\n[답글 대상] {quote['name']}: {quote['text']}"


def is_visible(item: dict) -> bool:
    """화면 비우기 이후 표시 여부. 원본 삭제가 아니라 표시 기준선이다."""
    return item.get("display_seq", item.get("seq", 0)) >= store.state.get(
        "cleared_before_seq", 0)


def visible_items() -> list[dict]:
    _ensure_state(store.state)
    return [i for i in store.state["items"] if is_visible(i)]


def item_visible_to(item: dict, viewer: Optional[str]) -> bool:
    """viewer=None이면 대표님(전체 열람). 비서는 public 또는 자기에게 지정된 private만 본다."""
    if viewer is None:
        return True
    if (item.get("visibility") or "public") != "private":
        return True
    if item.get("source") == viewer:
        return True
    return viewer in (item.get("visible_to") or [])


def meeting_visible_to(meeting: dict, viewer: Optional[str]) -> bool:
    if viewer is None:
        return True
    if (meeting.get("visibility") or "public") != "private":
        return True
    return viewer in (meeting.get("visible_to") or [])


def visible_to_for(visibility: str, participants: list[str],
                   extra: Optional[list[str]] = None) -> list[str]:
    """private일 때 열람 가능 비서 목록. public이면 빈 목록."""
    if visibility != "private":
        return []
    return sorted(set(list(participants or []) + list(extra or [])))


def touch_display(item: dict) -> None:
    """비우기 전에 만들어진 pending이 비운 뒤 답변되면 화면에 보이게 한다."""
    _ensure_state(store.state)
    item["display_seq"] = store.state["next_seq"]
    store.state["next_seq"] += 1


def find_agenda(agenda_id: Optional[str]) -> Optional[dict]:
    if not agenda_id:
        return None
    _ensure_state(store.state)
    return next((a for a in store.state["agendas"] if a["id"] == agenda_id), None)


def set_agenda_status(agenda: Optional[dict], status: str,
                      meeting_id: Optional[str] = None) -> None:
    if agenda is None:
        return
    agenda["status"] = status
    if meeting_id:
        agenda["meeting_id"] = meeting_id
    agenda["updated_at"] = now_iso()


def claim_wait_seconds() -> float:
    try:
        return float(env("CLAIM_WAIT_SECONDS", "60"))
    except ValueError:
        return 60.0


def queue_turn(meeting: dict, turn_index: int, message: str) -> dict:
    """순서제(round) 전용: 다음 차례 비서에게 턴 큐잉."""
    participants = meeting["participants"]
    assignee = participants[(turn_index - 1) % len(participants)]
    item = new_item(
        message=message,
        source=assignee,
        status="pending",
        mode="round",
        meeting_id=meeting["meeting_id"],
        topic=meeting["topic"],
        turn_index=turn_index,
        meeting_turns=meeting["meeting_turns"],
        participants=participants,
        target=meeting.get("target"),
        agenda_id=meeting.get("agenda_id"),
        visibility=meeting.get("visibility", "public"),
        visible_to=list(meeting.get("visible_to") or []),
    )
    store.state["items"].append(item)
    return item


def notify_claude_pending(meeting_id: Optional[str], origin: str = "web") -> int:
    """클로드 몫 pending이 생겼거나 지목이 붙었을 때 루틴 웹훅을 (조건부) 예약한다.

    발송 여부·형식은 claude_webhook 모듈이 결정한다(환경변수 미설정 시 완전 비활성).
    origin은 이 pending을 만든 발화자("web" 또는 비서 source) — 클로드 자신의
    발언으로는 깨우지 않는다. 웹훅 쪽 문제는 본 요청에 전파하지 않는다.
    """
    try:
        items = [
            i for i in store.state["items"]
            if i.get("source") == claude_webhook.TARGET_SOURCE
            and i.get("status") == "pending"
            and (meeting_id is None or i.get("meeting_id") == meeting_id)
        ]
        return claude_webhook.notify_pending(items, origin=origin)
    except Exception as exc:
        print(f"[claude-webhook] 건너뜀 {type(exc).__name__}")
        return 0


def gemini_public_context(exclude_id: Optional[str] = None) -> list[dict]:
    """제미나이에 넘길 직전 공개 발언만 추린다(비공개·대기·패스·안내·요약 제외).

    무료 티어 토큰 한도와 학습 활용 리스크를 줄이기 위해 전체 기록은 보내지 않는다.
    """
    limit = gemini_adapter.context_limit()
    if limit <= 0:
        return []
    out: list[dict] = []
    for i in store.state["items"]:
        if exclude_id and i.get("id") == exclude_id:
            continue
        if (i.get("visibility") or "public") == "private":
            continue
        if i.get("status") != "done" or i.get("passed"):
            continue
        if i.get("kind") in ("summary", "conclusion", "notice"):
            continue
        text = item_text(i).strip()
        if not text:
            continue
        name = (NAMES["web"] if i.get("source") == "web"
                else NAMES.get(i.get("source"), i.get("source")))
        out.append({"source": i.get("source"), "name": name, "text": text})
    return out[-limit:]


def _apply_gemini_result(result: dict) -> None:
    """제미나이 응답(또는 짧은 오류 안내)을 방에 반영한다. 새 pending은 만들지 않는다."""
    text = result.get("text") or gemini_adapter.ERROR_NOTICE_GENERIC
    is_error = bool(result.get("is_error"))
    web_item_id = result.get("web_item_id")
    meeting_id = result.get("meeting_id")
    with store.lock:
        _ensure_state(store.state)
        web_item = find_item(web_item_id)
        if meeting_id is None and web_item is not None:
            meeting_id = web_item.get("meeting_id")
        meeting = store.state["meetings"].get(meeting_id or "")
        # 이 질문으로 생긴 제미나이 pending이 있으면 그 말풍선을 답으로 채운다.
        pending_item = None
        if meeting_id:
            base_seq = web_item.get("seq", -1) if web_item is not None else -1
            for i in store.state["items"]:
                if (i.get("source") == gemini_adapter.TARGET_SOURCE
                        and i.get("status") == "pending"
                        and i.get("meeting_id") == meeting_id
                        and i.get("seq", 0) > base_seq):
                    pending_item = i
                    break
        visibility = "public"
        visible_to: list[str] = []
        if web_item is not None:
            visibility = web_item.get("visibility", "public")
            visible_to = list(web_item.get("visible_to") or [])
        elif meeting:
            visibility = meeting.get("visibility", "public")
            visible_to = list(meeting.get("visible_to") or [])
        if (visibility == "private"
                and gemini_adapter.TARGET_SOURCE not in visible_to):
            visible_to = sorted(set(visible_to + [gemini_adapter.TARGET_SOURCE]))
        source_meta = meeting or web_item or {}
        topic = source_meta.get("topic")
        participants = list(source_meta.get("participants")
                            or [gemini_adapter.TARGET_SOURCE])
        if pending_item is not None:
            pending_item["status"] = "done"
            pending_item["reply"] = text
            pending_item["replied_at"] = now_iso()
            pending_item["kind"] = "notice" if is_error else "chat"
            pending_item["mentioned"] = []
            if web_item_id and not pending_item.get("reply_to"):
                pending_item["reply_to"] = web_item_id
            touch_display(pending_item)
        else:
            store.state["items"].append(new_item(
                message="", source=gemini_adapter.TARGET_SOURCE, status="done",
                kind="notice" if is_error else "chat",
                reply=text, replied_at=now_iso(), mentioned=[],
                mode=source_meta.get("mode", "free") or "free",
                meeting_id=meeting_id, topic=topic,
                meeting_turns=source_meta.get("meeting_turns"),
                participants=participants,
                target=source_meta.get("target"),
                reply_to=web_item_id,
                agenda_id=source_meta.get("agenda_id"),
                visibility=visibility, visible_to=visible_to,
            ))
        # 자유 토론이면 발언 수에 반영하되, 후속 pending은 만들지 않는다(1회 응답·무한 루프 방지).
        if meeting and not meeting.get("ended") and meeting.get("mode") == "free":
            meeting["speech_count"] = meeting.get("speech_count", 0) + 1
            meeting["last_speaker"] = gemini_adapter.TARGET_SOURCE
            meeting["passes"] = []
            meeting["mentioned"] = []
            meeting["last_activity"] = time.time()
            if meeting["speech_count"] >= meeting["meeting_turns"]:
                end_meeting(meeting)
        store.save()


def notify_gemini_question(meeting_id: Optional[str], web_item: Optional[dict],
                           message: str) -> int:
    """대표님이 @제미나이/@gemini로 직접 지목한 메시지만 제미나이에게 1회 묻는다."""
    try:
        if web_item is None or not gemini_adapter.should_respond("web", message):
            return 0
        context = gemini_public_context(exclude_id=web_item.get("id"))
        return gemini_adapter.notify_question(
            web_item_id=web_item.get("id") or "",
            meeting_id=meeting_id,
            question=message,
            context=context,
            callback=_apply_gemini_result,
            source="web",
        )
    except Exception as exc:
        print(f"[gemini] 건너뜀 {type(exc).__name__}")
        return 0


def has_pending(meeting_id: str, source: str) -> bool:
    return any(
        i["meeting_id"] == meeting_id
        and i["source"] == source
        and i["status"] == "pending"
        for i in store.state["items"]
    )


def queue_free(meeting: dict, message: str, mentioned: list[str]) -> list[dict]:
    """자유 토론: 선택된 비서 전원에게 전달 (이미 pending 있으면 지목만 갱신)."""
    created = []
    for agent in meeting["participants"]:
        if has_pending(meeting["meeting_id"], agent):
            if agent in mentioned:
                for i in store.state["items"]:
                    if (
                        i["meeting_id"] == meeting["meeting_id"]
                        and i["source"] == agent
                        and i["status"] == "pending"
                    ):
                        i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=message,
            source=agent,
            status="pending",
            mode="free",
            mentioned=[agent] if agent in mentioned else [],
            meeting_id=meeting["meeting_id"],
            topic=meeting["topic"],
            turn_index=meeting.get("speech_count", 0) + 1,
            meeting_turns=meeting["meeting_turns"],
            participants=meeting["participants"],
            target=meeting.get("target"),
            agenda_id=meeting.get("agenda_id"),
            visibility=meeting.get("visibility", "public"),
            visible_to=list(meeting.get("visible_to") or []),
        )
        store.state["items"].append(item)
        created.append(item)
    return created


def free_prompt(meeting: dict, context: str) -> str:
    return (
        f"[자유 토론 발언 {meeting.get('speech_count', 0)}/{meeting['meeting_turns']}] "
        f"주제: {meeting['topic']}\n{context}\n"
        "규칙: 할 말이 있으면 먼저 POST /api/chat/claim 으로 손을 드세요. "
        "발언권 큐 맨 앞이거나 지목(@비서)받았을 때 발언할 수 있습니다. "
        "할 말이 없으면 pass=true로 패스하세요. "
        "발언할 때는 직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
        "합의에 도달하면 consensus=true를 보내고, 회의 종료 후 결론 카드"
        "(POST /api/chat/conclusion)를 남기세요."
    )


def end_meeting(meeting: dict, consensus: bool = False) -> None:
    meeting["ended"] = True
    set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                      meeting["meeting_id"])
    if consensus:
        meeting["consensus"] = True
    meeting["claim_queue"] = []
    # 남은 pending은 패스 처리로 정리
    for i in store.state["items"]:
        if i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending":
            i["status"] = "done"
            i["passed"] = True
            i["replied_at"] = now_iso()


APP_VERSION = "2026.12.31-stage1-upgrade"


@app.get("/healthz")
def healthz():
    return {"ok": True, "storage": store.backend, "version": APP_VERSION,
            "auth_mode": agent_auth_mode(), "agents": len(AGENTS),
            "claude_webhook": claude_webhook.status(),
            "gemini": gemini_adapter.status()}


# ---------------------------------------------------------------- 공개 카운터
# 설치 가이드 PDF 다운로드 수. 로그인 없이 읽고 올릴 수 있는 공개 집계이며,
# 대화 상태와 같은 저장소(Postgres JSONB 또는 파일 폴백)에 영구 보존된다.

def kst_day() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def guide_download_stats() -> dict:
    downloads = store.state["guide_downloads"]
    days = downloads.get("days") or {}
    day = kst_day()
    return {"total": int(downloads.get("total") or 0),
            "today": int(days.get(day) or 0), "day": day}


@app.get("/api/public/guide-downloads")
def guide_downloads_get():
    """설치 가이드 다운로드 누적·오늘 수 (공개, 인증 없음)."""
    with store.lock:
        _ensure_state(store.state)
        return {"ok": True, **guide_download_stats()}


@app.post("/api/public/guide-downloads", dependencies=[Depends(rate_limit)])
def guide_downloads_hit():
    """다운로드 1회 집계. 누적과 KST 날짜별로 1씩 올린다."""
    with store.lock:
        _ensure_state(store.state)
        downloads = store.state["guide_downloads"]
        day = kst_day()
        days = downloads.setdefault("days", {})
        downloads["total"] = int(downloads.get("total") or 0) + 1
        days[day] = int(days.get(day) or 0) + 1
        if len(days) > 400:
            for old in sorted(days)[:-400]:
                days.pop(old, None)
        store.save()
        return {"ok": True, **guide_download_stats()}


@app.post("/api/auth/google", dependencies=[Depends(rate_limit)])
async def auth_google(body: GoogleAuthIn):
    info = await verify_google_token(body.id_token)
    if info.get("aud") != env("GOOGLE_CLIENT_ID"):
        raise HTTPException(status_code=401, detail="클라이언트 ID 불일치")
    email = (info.get("email") or "").lower()
    if info.get("email_verified") not in (True, "true"):
        raise HTTPException(status_code=401, detail="이메일 미인증 계정")
    if email not in allowed_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return {"session_token": make_session_token(email), "email": email}


@app.post("/api/chat/send", dependencies=[Depends(rate_limit)])
def chat_send(body: SendIn, email: str = Depends(require_session)):
    with store.lock:
        _ensure_state(store.state)
        reply_to, reply_quote = resolve_reply(body.reply_to)
        attached = resolve_attachments(body.attachments)
        message = body.message.strip() or "(첨부 파일)"
        # 대표님 개입: 진행 중 회의에 끼어들기
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
            # 중간 합류: 개입 시 선택된 참가자 토글과 @지목된 비서를
            # 진행 중 회의 참가자로 추가한다 (기존 참가자는 유지).
            # participants를 명시하지 않은 개입은 기본값으로 기존 회의를
            # 오염시키지 않도록 @지목만 합류시킨다.
            selected = (list(body.participants)
                        if "participants" in body.model_fields_set else [])
            wanted = list(dict.fromkeys(
                selected + find_mentions(body.message)))
            added_participants = [a for a in wanted
                                  if a not in meeting["participants"]]
            meeting["participants"] = (list(meeting["participants"])
                                       + added_participants)
            mentioned = [a for a in find_mentions(body.message)
                         if a in meeting["participants"]]
            # 공개 범위: 명시하면 회의의 공개 범위를 바꾸고, 아니면 회의 값을 따른다.
            if "visibility" in body.model_fields_set:
                meeting["visibility"] = body.visibility
                meeting["visible_to"] = visible_to_for(
                    body.visibility, meeting["participants"])
            web_item = new_item(
                message=message, source="web", status="done", acked=True,
                mode=meeting.get("mode", "free"), mentioned=mentioned,
                meeting_id=meeting["meeting_id"], topic=meeting["topic"],
                meeting_turns=meeting["meeting_turns"],
                participants=meeting["participants"],
                target=meeting.get("target"),
                reply_to=reply_to, reply_quote=reply_quote,
                agenda_id=meeting.get("agenda_id"),
                attachments=attached,
                visibility=meeting.get("visibility", "public"),
                visible_to=list(meeting.get("visible_to") or []),
            )
            store.state["items"].append(web_item)
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["last_speaker"] = None  # 대표님 개입 후 연속 발언 제한 해제
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["last_activity"] = time.time()
            if meeting.get("mode") == "free":
                queue_free(meeting, free_prompt(
                    meeting, f"대표님: {message}" + quote_context(reply_quote)
                    + attachment_context(attached)),
                    mentioned)
            store.save()
            # @클로드 지목이 붙은 claude pending(새 항목 또는 기존 항목)이면 루틴 웹훅
            notify_claude_pending(meeting["meeting_id"], origin="web")
            # 대표님이 @제미나이/@gemini로 직접 지목하면 1회 응답 예약
            notify_gemini_question(meeting["meeting_id"], web_item, message)
            return {"meeting_id": meeting["meeting_id"], "interjected": True,
                    "mentioned": mentioned, "reply_to": reply_to,
                    "participants": list(meeting["participants"]),
                    "added_participants": added_participants,
                    "agenda_id": meeting.get("agenda_id")}

        agenda = None
        if body.agenda_id:
            agenda = find_agenda(body.agenda_id)
            if agenda is None:
                raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        participants = list(dict.fromkeys(body.participants))
        if body.target:
            participants = [body.target]
        turns = body.meeting_turns or DEFAULT_TURNS[body.mode]
        meeting_id = uuid.uuid4().hex
        mentioned = [a for a in find_mentions(body.message) if a in participants]
        meeting_visibility = body.visibility
        meeting = {
            "meeting_id": meeting_id,
            "topic": message,
            "participants": participants,
            "mode": body.mode,
            "meeting_turns": turns,
            "target": body.target,
            "ended": False,
            "consensus": False,
            "speech_count": 0,
            "last_speaker": None,
            "passes": [],
            "claim_queue": [],
            "mentioned": mentioned,
            "last_activity": time.time(),
            "conclusion_id": None,
            "agenda_id": agenda["id"] if agenda else None,
            "agenda_title": agenda["title"] if agenda else None,
            "seq": store.state["next_seq"],
            "visibility": meeting_visibility,
            "visible_to": visible_to_for(meeting_visibility, participants),
        }
        set_agenda_status(agenda, "active", meeting_id)
        store.state["meetings"][meeting_id] = meeting
        web_item = new_item(
            message=message, source="web", status="done", acked=True,
            mode=body.mode, mentioned=mentioned,
            meeting_id=meeting_id, topic=message,
            meeting_turns=turns, participants=participants,
            target=body.target,
            reply_to=reply_to, reply_quote=reply_quote,
            agenda_id=agenda["id"] if agenda else None,
            attachments=attached,
            visibility=meeting_visibility,
            visible_to=meeting["visible_to"],
        )
        store.state["items"].append(web_item)
        if body.mode == "free":
            agenda_line = f"\n[안건] {agenda['title']}" if agenda else ""
            created = queue_free(
                meeting,
                free_prompt(meeting, f"대표님 지시: {message}"
                            + agenda_line + quote_context(reply_quote)
                            + attachment_context(attached)),
                mentioned,
            )
            store.save()
            notify_claude_pending(meeting_id, origin="web")
            notify_gemini_question(meeting_id, web_item, message)
            return {"meeting_id": meeting_id, "mode": "free",
                    "delivered_to": [i["source"] for i in created],
                    "mentioned": mentioned, "reply_to": reply_to,
                    "agenda_id": agenda["id"] if agenda else None}
        if turns > 1:
            prompt = (
                f"[자동 회의 1/{turns}] 주제: {message}\n"
                f"참가자: {', '.join(participants)}. 첫 의견을 내주세요. "
                "합의에 도달했다고 판단하면 reply와 함께 consensus=true를 보내세요."
            )
        else:
            prompt = message
        if agenda:
            prompt += f"\n[안건] {agenda['title']}"
        prompt += quote_context(reply_quote)
        prompt += attachment_context(attached)
        first = queue_turn(meeting, 1, prompt)
        store.save()
        notify_claude_pending(meeting_id, origin="web")
        notify_gemini_question(meeting_id, web_item, message)
    return {"meeting_id": meeting_id, "mode": "round",
            "first_turn_id": first["id"], "assignee": first["source"],
            "reply_to": reply_to,
            "agenda_id": agenda["id"] if agenda else None}


@app.get("/api/chat/signal", dependencies=[Depends(rate_limit)])
def chat_signal(source: str, auth: AgentIdentity = Depends(require_agent)):
    require_scope(auth, "poll")
    validate_source_param(source)
    require_source(auth, source)
    count = sum(
        1
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
        and item_visible_to(i, source)
    )
    return {"has_pending": count > 0, "count": count}


CONTEXT_LIMIT = 20


def recent_context(limit: int = CONTEXT_LIMIT,
                   viewer: Optional[str] = None) -> list[dict]:
    """최근 대화 맥락. 비서가 직전 발언들을 보고 답할 수 있게 pending에 동봉.

    대표님 지시와 비서 발언(요약 카드 포함)만 담고, 패스·답변 대기는 제외한다.
    viewer(비서 source)가 주어지면 그 비서가 볼 수 없는 private 항목은 뺀다.
    """
    messages = []
    for i in visible_items():
        if not item_visible_to(i, viewer):
            continue
        if i["source"] == "web":
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": "web", "name": NAMES["web"],
                "at": i["created_at"], "text": i["message"],
                "attachments": i.get("attachments", []),
            })
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            parts = []
            if c.get("decided"):
                parts.append("결정: " + "; ".join(c["decided"]))
            if c.get("held"):
                parts.append("보류: " + "; ".join(c["held"]))
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"], "name": "결론 카드",
                "at": i["created_at"], "text": " / ".join(parts),
            })
        elif i.get("reply") or i.get("attachments"):
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"],
                "name": "요약" if i.get("kind") == "summary"
                        else NAMES.get(i["source"], i["source"]),
                "at": i.get("replied_at"), "text": i.get("reply") or "",
                "attachments": i.get("attachments", []),
            })
    return messages[-limit:]


@app.get("/api/chat/pending", dependencies=[Depends(rate_limit)])
def chat_pending(source: str, auth: AgentIdentity = Depends(require_agent)):
    require_scope(auth, "poll")
    validate_source_param(source)
    require_source(auth, source)
    items = [
        i
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
        and item_visible_to(i, source)
    ]
    # 지목받은 항목 우선
    items.sort(key=lambda i: 0 if source in i.get("mentioned", []) else 1)
    return {"items": items, "context": recent_context(viewer=auth.source)}


@app.post("/api/chat/claim", dependencies=[Depends(rate_limit)])
def chat_claim(body: ClaimIn, auth: AgentIdentity = Depends(require_agent)):
    """발언권 신청(손들기). 먼저 신청한 순서대로 큐 형성."""
    require_scope(auth, "claim")
    require_source(auth, body.source)
    with store.lock:
        meeting = None
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
        elif body.item_id:
            item = next((i for i in store.state["items"] if i["id"] == body.item_id),
                        None)
            if item:
                meeting = store.state["meetings"].get(item["meeting_id"] or "")
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        if meeting.get("mode") != "free":
            raise HTTPException(status_code=422, detail="순서제 회의에서는 손들기가 없습니다")
        if meeting["ended"]:
            raise HTTPException(status_code=409, detail="이미 종료된 회의입니다")
        if body.source not in meeting["participants"]:
            raise HTTPException(status_code=403, detail="참가 비서가 아닙니다")
        queue = meeting.setdefault("claim_queue", [])
        if body.source not in queue:
            queue.append(body.source)
        meeting["last_activity"] = time.time()
        store.save()
        return {"ok": True, "claim_queue": list(queue),
                "position": queue.index(body.source) + 1}


def _free_reply(body: ReplyIn, item: dict, meeting: dict) -> dict:
    source = item["source"]
    queue = meeting.setdefault("claim_queue", [])
    mentioned = meeting.get("mentioned", [])

    if body.pass_:
        item["status"] = "done"
        item["passed"] = True
        item["replied_at"] = now_iso()
        touch_display(item)
        if source in queue:
            queue.remove(source)
        if source in mentioned:
            mentioned.remove(source)
        passes = meeting.setdefault("passes", [])
        if source not in passes:
            passes.append(source)
        # 마지막 발언자를 제외한 전원이 패스하면 토론 종료
        others = [p for p in meeting["participants"]
                  if p != meeting.get("last_speaker")]
        if others and all(p in passes for p in others) and not queue:
            end_meeting(meeting)
        meeting["last_activity"] = time.time()
        return {"ok": True, "passed": True, "duplicate": False,
                "claim_queue": list(queue),
                "meeting_ended": meeting["ended"]}

    # 연속 발언 차단: 직전 발언자는 다른 발언/대표님 개입 전 재발언 불가
    if (len(meeting["participants"]) > 1
            and meeting.get("last_speaker") == source):
        raise HTTPException(
            status_code=409,
            detail="연속 발언은 허용되지 않습니다. 다른 비서 발언이나 대표님 개입 후 발언하세요",
        )
    # 발언권: 지목 우선 > 손들기 큐 맨 앞 > 큐 비고 대기 시간 경과 시 자유 발언
    # 1:1(참가자 1명)은 손들기 없이 바로 발언
    if len(meeting["participants"]) == 1 or source in mentioned:
        pass  # 지목받으면 큐보다 우선
    elif queue:
        if queue[0] != source:
            raise HTTPException(
                status_code=409,
                detail=f"발언권 대기 중입니다. 현재 차례: {queue[0]}",
            )
    else:
        waited = time.time() - meeting.get("last_activity", 0)
        if waited < claim_wait_seconds():
            raise HTTPException(
                status_code=409,
                detail="먼저 손들기(claim)를 하거나 대기 시간이 지난 뒤 발언하세요",
            )

    item["status"] = "done"
    item["reply"] = body.reply
    item["replied_at"] = now_iso()
    touch_display(item)
    if source in queue:
        queue.remove(source)
    meeting["speech_count"] = meeting.get("speech_count", 0) + 1
    meeting["last_speaker"] = source
    meeting["passes"] = []
    meeting["last_activity"] = time.time()
    # 발언 속 지목은 다음 발언 우선권으로
    new_mentioned = [a for a in find_mentions(body.reply)
                     if a in meeting["participants"] and a != source]
    meeting["mentioned"] = new_mentioned

    if body.consensus:
        end_meeting(meeting, consensus=True)
    elif meeting["speech_count"] >= meeting["meeting_turns"]:
        end_meeting(meeting)
    else:
        # 후속 발언 기회: 발언자 제외 전원에게 전달
        context = (f"직전 발언({source}): {body.reply}"
                   + attachment_context(item.get("attachments", [])))
        targets = [p for p in meeting["participants"] if p != source] \
            or meeting["participants"]
        saved = meeting["participants"]
        meeting["participants"] = targets
        queue_free(meeting, free_prompt(meeting, context), new_mentioned)
        meeting["participants"] = saved
    return {"ok": True, "passed": False, "duplicate": False,
            "speech_count": meeting["speech_count"],
            "claim_queue": list(queue), "mentioned": new_mentioned,
            "meeting_ended": meeting["ended"]}


@app.post("/api/chat/reply", dependencies=[Depends(rate_limit)])
def chat_reply(body: ReplyIn, auth: AgentIdentity = Depends(require_agent)):
    require_scope(auth, "reply")
    with store.lock:
        item = next((i for i in store.state["items"] if i["id"] == body.id), None)
        if item is None or not item_visible_to(item, auth.source):
            raise HTTPException(status_code=404, detail="항목을 찾을 수 없음")
        require_source(auth, item["source"])
        if item["status"] == "done":
            return {"ok": True, "duplicate": True, "next_turn_id": None}

        if body.reply_to:
            item["reply_to"], item["reply_quote"] = resolve_reply(
                body.reply_to, viewer=auth.source)
        if body.attachments:
            item["attachments"] = resolve_attachments(body.attachments)
        meeting = store.state["meetings"].get(item["meeting_id"] or "")
        if meeting and meeting.get("mode") == "free" and not meeting["ended"]:
            result = _free_reply(body, item, meeting)
            store.save()
            # 후속 pending 생성의 발화자는 방금 답한 비서다(클로드 자신이면 깨우지 않음).
            notify_claude_pending(item.get("meeting_id"), origin=item["source"])
            return result

        item["status"] = "done"
        item["reply"] = body.reply
        item["replied_at"] = now_iso()
        touch_display(item)

        next_item = None
        if meeting and not meeting["ended"]:
            turn_index = item["turn_index"] or 1
            if body.consensus:
                meeting["ended"] = True
                meeting["consensus"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            elif turn_index >= meeting["meeting_turns"]:
                meeting["ended"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            else:
                has_pending = any(
                    i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending"
                    for i in store.state["items"]
                )
                if not has_pending:
                    next_index = turn_index + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{meeting['meeting_turns']}] "
                        f"주제: {meeting['topic']}\n"
                        f"직전 의견({item['source']}): {body.reply}\n"
                        "흐름을 이어서 보완·반박·결론을 내주세요. "
                        "직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
                        "합의에 도달하면 consensus=true를 보내세요."
                    )
                    next_item = queue_turn(meeting, next_index, prompt)
        store.save()
        if next_item is not None:
            notify_claude_pending(item.get("meeting_id"), origin=item["source"])
    return {
        "ok": True,
        "duplicate": False,
        "next_turn_id": next_item["id"] if next_item else None,
        "next_assignee": next_item["source"] if next_item else None,
        "meeting_ended": bool(meeting and meeting["ended"]),
    }


@app.post("/api/chat/extend", dependencies=[Depends(rate_limit)])
def chat_extend(body: ExtendIn, email: str = Depends(require_session)):
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        new_total = meeting["meeting_turns"] + body.add_turns
        if new_total > MAX_TURNS:
            raise HTTPException(
                status_code=422, detail=f"회의 턴은 최대 {MAX_TURNS}턴까지입니다"
            )
        meeting["meeting_turns"] = new_total
        for i in store.state["items"]:
            if i["meeting_id"] == body.meeting_id:
                i["meeting_turns"] = new_total

        revived = None
        if meeting["ended"] and not meeting["consensus"]:
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["passes"] = []
            meeting["last_activity"] = time.time()
            if meeting.get("mode") == "free":
                if meeting.get("speech_count", 0) < new_total:
                    created = queue_free(
                        meeting,
                        free_prompt(meeting, "대표님이 토론을 연장했습니다. 결론을 향해 이어가 주세요."),
                        meeting.get("mentioned", []),
                    )
                    revived = created[0] if created else None
                else:
                    meeting["ended"] = True
            else:
                done_turns = [
                    i
                    for i in store.state["items"]
                    if i["meeting_id"] == body.meeting_id and i["turn_index"]
                ]
                last = max(done_turns, key=lambda i: i["turn_index"], default=None)
                if last and last["turn_index"] < new_total:
                    next_index = last["turn_index"] + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{new_total}] 주제: {meeting['topic']}\n"
                        f"직전 의견({last['source']}): {last['reply']}\n"
                        "대표님이 회의를 연장했습니다. 결론을 향해 이어가 주세요."
                    )
                    revived = queue_turn(meeting, next_index, prompt)
                else:
                    meeting["ended"] = True
        store.save()
        if revived is not None:
            notify_claude_pending(body.meeting_id, origin="web")
    return {
        "ok": True,
        "meeting_turns": new_total,
        "revived_turn_id": revived["id"] if revived else None,
    }


@app.post("/api/chat/end", dependencies=[Depends(rate_limit)])
def chat_end(body: EndIn, email: str = Depends(require_session)):
    """대표님 종료 버튼."""
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        end_meeting(meeting)
        store.save()
    return {"ok": True, "meeting_ended": True}


def feed_payload(agent: bool = False, viewer: Optional[str] = None) -> dict:
    """viewer=None이면 대표님/관리자(전체). viewer가 비서 source면 비공개 항목을 걸러 낸다."""
    _ensure_state(store.state)
    base_items = store.state["items"] if agent else visible_items()
    shown_items = [i for i in base_items if item_visible_to(i, viewer)]
    meetings = store.state["meetings"]
    active = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "meeting_turns": m["meeting_turns"],
            "speech_count": m.get("speech_count", 0),
            "claim_queue": m.get("claim_queue", []),
            "mentioned": m.get("mentioned", []),
            "waiting_for_claim": (
                m.get("mode") == "free" and not m.get("claim_queue")
                and not m.get("mentioned")
            ),
            "ended": m["ended"],
            "consensus": m["consensus"],
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
            "visibility": m.get("visibility", "public"),
        }
        for m in meetings.values()
        if not m["ended"] and meeting_visible_to(m, viewer)
    ]
    for entry in active:
        m = meetings[entry["meeting_id"]]
        entry["conclusion_missing"] = not m.get("conclusion_id")
    conclusions = [i for i in shown_items
                   if i.get("kind") == "conclusion" and i.get("conclusion")]
    latest_conclusion = None
    if conclusions:
        last = conclusions[-1]
        latest_conclusion = {
            "id": last["id"],
            "meeting_id": last["meeting_id"],
            "source": last["source"],
            "created_at": last["created_at"],
            **last["conclusion"],
        }
    ended = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "consensus": m["consensus"],
            "conclusion_missing": not m.get("conclusion_id"),
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values() if m["ended"] and meeting_visible_to(m, viewer) and (
            agent or m.get("seq", 0) >= store.state.get("cleared_before_seq", 0))
    ]
    return {"items": shown_items, "active_meetings": active,
            "latest_conclusion": latest_conclusion,
            "ended_meetings": ended[-5:],
            "agendas": store.state["agendas"],
            "cleared_at": store.state.get("cleared_at"),
            "cleared_before_seq": store.state.get("cleared_before_seq", 0),
            "hidden_count": len(store.state["items"]) - len(visible_items()),
            "total_items": len(store.state["items"])}


@app.get("/api/chat/feed", dependencies=[Depends(rate_limit)])
def chat_feed(email: str = Depends(require_session)):
    return feed_payload()


@app.get("/api/chat/agent-feed", dependencies=[Depends(rate_limit)])
def chat_agent_feed(auth: AgentIdentity = Depends(require_agent)):
    """에이전트용 피드. 화면에서 숨김 원본까지 포함한다(아카이브용).

    개별 토큰이면 그 비서가 볼 수 있는 항목만(public + 자기 몫 private), 공용 키는 전체.
    """
    require_scope(auth, "feed")
    viewer = None if auth.legacy else auth.source
    return feed_payload(agent=True, viewer=viewer)


@app.get("/api/chat/agents", dependencies=[Depends(rate_limit)])
def chat_agents(email: str = Depends(require_session)):
    """비서 슬롯 목록(웹 화면·새 슬롯 확인용)."""
    return {"agents": registry.as_list()}


AGENT_MESSAGE_LIMIT_PER_MIN = 5
_agent_message_rate: dict[str, deque] = defaultdict(deque)


def check_agent_message_rate(source: str) -> None:
    """같은 비서의 주도 발언 스팸 방지: 분당 5회."""
    now = time.time()
    with _rate_lock:
        bucket = _agent_message_rate[source]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= AGENT_MESSAGE_LIMIT_PER_MIN:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail="주도 발언은 분당 5회까지입니다",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


@app.post("/api/chat/agent-message",
          dependencies=[Depends(rate_limit)])
def chat_agent_message(body: AgentMessageIn,
                       auth: AgentIdentity = Depends(require_agent)):
    """비서 주도 발언. pending이 없어도 먼저 말을 걸 수 있다.

    대표님이 방에서 "대화에 참여해"라고 초대하셨을 때 참여 인사를 남기는 용도.
    진행 중 회의가 있고 발언자가 참가자면 회의 발언으로 연결해 발언 수를
    올리고, 없으면 단독 발언으로 기록한다. 피드에는 기존 reply 말풍선과
    같은 형태로 표시된다.
    """
    require_scope(auth, "message")
    require_source(auth, body.source)
    if not body.message.strip() and not body.attachments:
        raise HTTPException(status_code=422, detail="message가 비어 있습니다")
    check_agent_message_rate(body.source)
    with store.lock:
        reply_to, reply_quote = resolve_reply(body.reply_to, viewer=auth.source)
        attached = resolve_attachments(body.attachments)
        active = [
            m for m in store.state["meetings"].values()
            if not m["ended"] and body.source in m["participants"]
        ]
        meeting = max(active, key=lambda m: m.get("last_activity", 0),
                      default=None)
        mentioned = [a for a in find_mentions(body.message) if a != body.source]
        if meeting:
            mentioned = [a for a in mentioned if a in meeting["participants"]]
        # 공개 범위: 명시하지 않으면 회의 값을 따르고, 단독 발언은 public 기본.
        if "visibility" in body.model_fields_set:
            item_visibility = body.visibility
        elif meeting:
            item_visibility = meeting.get("visibility", "public")
        else:
            item_visibility = "public"
        if item_visibility == "private":
            base = meeting["participants"] if meeting else []
            item_visible_to = visible_to_for("private", base, [body.source])
        else:
            item_visible_to = []
        item = new_item(
            message="", source=body.source, status="done",
            reply=body.message, replied_at=now_iso(), mentioned=mentioned,
            mode=meeting.get("mode", "free") if meeting else "free",
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [body.source],
            target=meeting.get("target") if meeting else None,
            reply_to=reply_to, reply_quote=reply_quote,
            agenda_id=meeting.get("agenda_id") if meeting else None,
            attachments=attached,
            visibility=item_visibility,
            visible_to=item_visible_to,
        )
        store.state["items"].append(item)
        meeting_ended = False
        speech_count = None
        if meeting:
            meeting["speech_count"] = meeting.get("speech_count", 0) + 1
            speech_count = meeting["speech_count"]
            meeting["last_speaker"] = body.source
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["last_activity"] = time.time()
            if (meeting.get("mode") == "free"
                    and speech_count >= meeting["meeting_turns"]):
                end_meeting(meeting)
                meeting_ended = True
        store.save()
    return {"ok": True, "id": item["id"], "reply_to": reply_to,
            "meeting_id": meeting["meeting_id"] if meeting else None,
            "speech_count": speech_count, "meeting_ended": meeting_ended}


@app.post("/api/chat/conclusion",
          dependencies=[Depends(rate_limit)])
def chat_conclusion(body: ConclusionIn,
                    auth: AgentIdentity = Depends(require_agent)):
    """회의 결론 카드 기록. 피드 상단에 최신 카드 1장이 고정 표시된다."""
    require_scope(auth, "conclusion")
    source = body.source or (auth.source or "muse")
    require_source(auth, source)
    decided = [d.strip() for d in body.decided if d.strip()]
    held = [h.strip() for h in body.held if h.strip()]
    owners = {k.strip(): v.strip() for k, v in body.owners.items()
              if k.strip() and v.strip()}
    if not decided and not held:
        raise HTTPException(status_code=422,
                            detail="결정된 것 또는 보류된 것이 필요합니다")
    with store.lock:
        meeting = None
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        conclusion = {
            "decided": decided,
            "held": held,
            "owners": owners,
            "approval_needed": body.approval_needed,
        }
        visibility = meeting.get("visibility", "public") if meeting else "public"
        item = new_item(
            message="", source=source, kind="conclusion",
            status="done", acked=True, conclusion=conclusion,
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            participants=meeting["participants"] if meeting else [],
            visibility=visibility,
            visible_to=(visible_to_for("private", meeting["participants"])
                        if meeting else []),
        )
        store.state["items"].append(item)
        if meeting:
            meeting["conclusion_id"] = item["id"]
        store.save()
    return {"ok": True, "id": item["id"],
            "latest_conclusion": {"id": item["id"],
                                  "meeting_id": item["meeting_id"],
                                  "source": item["source"],
                                  "created_at": item["created_at"],
                                  **conclusion}}


@app.post("/api/chat/ack", dependencies=[Depends(rate_limit)])
def chat_ack(body: AckIn, email: str = Depends(require_session)):
    ids = set(body.ids)
    with store.lock:
        for i in store.state["items"]:
            if i["id"] in ids:
                i["acked"] = True
        store.save()
    return {"ok": True}


# ---------------------------------------------------------------- 첨부 파일

@app.post("/api/chat/upload", dependencies=[Depends(rate_limit)])
async def chat_upload(request: Request, file: UploadFile = File(...),
                      who: str = Depends(require_uploader)):
    """파일 업로드. 원본은 Neon attachments 테이블에 영구 저장한다."""
    content_type = (file.content_type or "application/octet-stream").lower()
    kind = attachment_kind(content_type)
    limit = ATTACHMENT_LIMITS[kind]
    label = {"image": "사진", "video": "영상", "file": "파일"}[kind]
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"{label}은 {limit // MB}MB까지 올릴 수 있습니다")
    if not data:
        raise HTTPException(status_code=422, detail="빈 파일입니다")
    if attachments_store.total_size() + len(data) > ATTACHMENT_TOTAL_LIMIT:
        raise HTTPException(
            status_code=413,
            detail="첨부 저장 공간이 가득 찼습니다. 오래된 첨부를 정리해 주세요")
    filename = Path(file.filename or "첨부파일").name[:200] or "첨부파일"
    row = {
        "id": uuid.uuid4().hex,
        "filename": filename,
        "content_type": content_type,
        "size": len(data),
        "uploaded_by": who,
        "created_at": now_iso(),
    }
    attachments_store.put(row, data)
    meta = attachment_meta(row)
    meta["absolute_url"] = str(request.base_url).rstrip("/") + meta["url"]
    return {"ok": True, "attachment": meta}


@app.get("/api/chat/attachment/{attachment_id}",
         dependencies=[Depends(rate_limit)])
def chat_attachment(attachment_id: str, t: str = "",
                    authorization: str = Header(default=""),
                    x_api_key: str = Header(default="")):
    """첨부 서빙. 세션·API 키·첨부 서명 토큰 중 하나가 있어야 한다."""
    authorized = bool(t) and hmac.compare_digest(
        t, attachment_token(attachment_id))
    if not authorized:
        # 토큰이 없거나 틀리면 세션/비서 토큰 인증으로 폴백 (실패 시 401)
        require_uploader(authorization, x_api_key)
    found = attachments_store.get(attachment_id)
    if found is None:
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    meta, data = found
    kind = attachment_kind(meta["content_type"])
    disposition = "inline" if kind in ("image", "video") else "attachment"
    # 한글 파일명은 RFC 5987 인코딩으로
    from urllib.parse import quote
    filename_q = quote(meta["filename"])
    return Response(
        content=data,
        media_type=meta["content_type"],
        headers={
            "Content-Disposition":
                f"{disposition}; filename*=UTF-8''{filename_q}",
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.delete("/api/chat/attachment/{attachment_id}",
            dependencies=[Depends(rate_limit)])
def chat_attachment_delete(attachment_id: str,
                           who: str = Depends(require_uploader)):
    if not attachments_store.delete(attachment_id):
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    return {"ok": True}


# ---------------------------------------------------------------- 안건

@app.post("/api/chat/agenda", dependencies=[Depends(rate_limit)])
def chat_agenda_add(body: AgendaIn,
                    who: str = Depends(require_agenda_writer)):
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="안건 제목이 비어 있습니다")
    with store.lock:
        _ensure_state(store.state)
        agenda = {
            "id": uuid.uuid4().hex,
            "title": title,
            "status": "waiting",
            "meeting_id": None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "created_by": who,
        }
        store.state["agendas"].append(agenda)
        store.save()
    return {"ok": True, "agenda": agenda, "agendas": store.state["agendas"]}


@app.post("/api/chat/agenda/status", dependencies=[Depends(rate_limit)])
def chat_agenda_status(body: AgendaStatusIn,
                       who: str = Depends(require_agenda_writer)):
    with store.lock:
        agenda = find_agenda(body.id)
        if agenda is None:
            raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        set_agenda_status(agenda, body.status)
        store.save()
    return {"ok": True, "agenda": agenda, "agendas": store.state["agendas"]}


# ---------------------------------------------------------------- 비우기·요약

@app.post("/api/chat/clear", dependencies=[Depends(rate_limit)])
def chat_clear(email: str = Depends(require_session)):
    """화면 비우기: 원본은 서버 DB에 보존하고 표시만 숨긴다.

    비운 시점 이후 메시지만 피드에 표시되며, 새로고침해도 유지된다.
    원본 전체는 에이전트 피드(agent-feed)로 계속 읽을 수 있다.
    진행 중 회의와 안건은 그대로 이어진다.
    """
    with store.lock:
        _ensure_state(store.state)
        hidden = len(visible_items())
        store.state["cleared_before_seq"] = store.state["next_seq"]
        store.state["cleared_at"] = now_iso()
        store.save()
    return {"ok": True, "hidden_items": hidden,
            "cleared_items": hidden,
            "cleared_at": store.state["cleared_at"],
            "total_items": len(store.state["items"])}


def _fmt_kst(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST).strftime("%Y-%m-%d %H:%M")


def build_transcript(items: list[dict]) -> str:
    """대화 전문을 사람이 읽는 형태로. 요약 요청·저장에 공용."""
    lines = []
    for i in items:
        name = NAMES.get(i["source"], i["source"])
        if i["source"] == "web":
            lines.append(f"{name} ({_fmt_kst(i['created_at'])}): {i['message']}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            lines.append(f"결론 카드 ({_fmt_kst(i['created_at'])}): "
                         f"결정 {c.get('decided', [])} / 보류 {c.get('held', [])} / "
                         f"담당 {c.get('owners', {})} / "
                         f"승인 필요 {c.get('approval_needed')}")
        elif i.get("passed"):
            lines.append(f"({name} 패스)")
        elif i.get("reply") or i.get("attachments"):
            label = "요약" if i.get("kind") == "summary" else name
            lines.append(f"{label} ({_fmt_kst(i.get('replied_at'))}): {i.get('reply') or ''}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        # pending(답변 대기)은 전문에서 제외
    return "\n".join(lines)


@app.post("/api/chat/summarize", dependencies=[Depends(rate_limit)])
def chat_summarize(email: str = Depends(require_session)):
    """요약 요청: 대화 전문을 담아 뮤즈에게 pending으로 전달.

    뮤즈가 reply로 요약을 보내면 피드에 kind=summary 카드로 표시된다.
    """
    with store.lock:
        existing = next(
            (i for i in store.state["items"]
             if i.get("kind") == "summary" and i["status"] == "pending"),
            None,
        )
        if existing:
            return {"ok": True, "duplicate": True, "id": existing["id"]}
        transcript = build_transcript(
            [i for i in visible_items() if i.get("kind") != "summary"]
        )
        if not transcript.strip():
            raise HTTPException(status_code=422, detail="요약할 대화가 없습니다")
        if len(transcript) > 60000:
            transcript = "(앞부분 생략)\n" + transcript[-60000:]
        prompt = (
            "[요약 요청] 아래 AI 비서실 대화 전문을 한국어로 깔끔하게 요약해 주세요.\n"
            "형식(마크다운): ## 핵심 요약 / ## 결정·합의 사항 / ## 할 일 / "
            "## 쟁점·미결 사항. 해당 없는 항목은 생략하세요.\n\n"
            f"--- 대화 전문 ---\n{transcript}"
        )
        item = new_item(
            message=prompt, source="muse", kind="summary", status="pending",
            mentioned=["muse"], participants=["muse"], target="muse",
            topic="대화 요약",
        )
        store.state["items"].append(item)
        store.save()
    return {"ok": True, "duplicate": False, "id": item["id"]}
