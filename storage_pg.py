"""Postgres 저장 어댑터 (Neon 무료 플랜 등) — 1단계 개조.

기존 `main.py`의 `PostgresStore`는 방 전체 상태를 `state(id=1, data jsonb)` 한 행에
통째로 upsert했다. 이 모듈은 같은 `state` 딕셔너리 인터페이스(`store.state`,
`store.lock`, `store.save()`, `store.backend`)를 그대로 유지하면서 실제 저장은
정규화된 테이블(items, meetings, agendas, room_meta)에 바뀐 행만 골라 쓴다.

- 부팅 시: 테이블·인덱스·뷰를 보장(`SCHEMA_SQL`)하고, 테이블에서 방 상태를 메모리로 읽는다.
- 조회(signal/pending 등)는 메모리만 읽는다 → 5분 폴링이 DB를 깨우지 않는다.
- save()는 직전 저장 스냅샷과 비교해 바뀐 행만 upsert/delete한다(쓰기 증폭 최소화).
- 단일 프로세스 전제는 기존과 같다. `threading.Lock`은 호출자(`with store.lock:`)가 잡고
  그 안에서 save()를 부른다(FileStore와 같은 계약이므로 save()는 스스로 lock을 잡지 않는다).

`DATABASE_URL`이 없거나 연결에 실패하면 `main.make_store()`가 기존 FileStore로 폴백한다.
"""

import json
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Optional

SCHEMA_VERSION = 1
SCHEMA_NAME = "stage1-normalized"

# ---------------------------------------------------------------- DDL
# 이 문자열이 정본이다. deliverables/02-schema.sql은 이 SCHEMA_SQL + agents.seed_sql()을
# 그대로 옮긴 것이다(PSQL 편집기에서 직접 실행하고 싶을 때 사용).

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version integer PRIMARY KEY,
    name text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);

-- 방 단위 메타 값: next_seq, cleared_before_seq, cleared_at, guide_downloads
CREATE TABLE IF NOT EXISTS room_meta (
    key text PRIMARY KEY,
    value jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 비서 슬롯 레지스트리. 새 비서(naver-bird 등)는 행 추가만으로 붙는다.
CREATE TABLE IF NOT EXISTS agents (
    source text PRIMARY KEY,
    display_name text NOT NULL,
    mention_aliases jsonb NOT NULL DEFAULT '[]'::jsonb,
    enabled boolean NOT NULL DEFAULT true,
    sort_order integer NOT NULL DEFAULT 100,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 비서별 개별 토큰. 평문은 저장하지 않고 SHA-256 해시만 둔다.
CREATE TABLE IF NOT EXISTS agent_tokens (
    id text PRIMARY KEY,
    source text NOT NULL REFERENCES agents(source),
    label text NOT NULL DEFAULT '',
    token_hash text NOT NULL UNIQUE,
    token_hint text NOT NULL DEFAULT '',
    scopes jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_used_at timestamptz,
    expires_at timestamptz,
    revoked_at timestamptz,
    rotated_from text
);

CREATE INDEX IF NOT EXISTS agent_tokens_source_active
    ON agent_tokens (source) WHERE revoked_at IS NULL;

-- 메시지·결론 카드·요약 카드 (기존 state["items"]의 각 항목 = 한 행)
CREATE TABLE IF NOT EXISTS items (
    id text PRIMARY KEY,
    seq integer NOT NULL,
    display_seq integer NOT NULL,
    source text NOT NULL,
    kind text NOT NULL DEFAULT 'chat',
    status text NOT NULL DEFAULT 'done',
    message text NOT NULL DEFAULT '',
    reply text,
    passed boolean NOT NULL DEFAULT false,
    mentioned jsonb NOT NULL DEFAULT '[]'::jsonb,
    mode text NOT NULL DEFAULT 'free',
    created_at timestamptz,
    replied_at timestamptz,
    acked boolean NOT NULL DEFAULT false,
    meeting_id text,
    topic text,
    turn_index integer,
    meeting_turns integer,
    participants jsonb NOT NULL DEFAULT '[]'::jsonb,
    target text,
    conclusion jsonb,
    reply_to text,
    reply_quote jsonb,
    agenda_id text,
    attachments jsonb NOT NULL DEFAULT '[]'::jsonb,
    visibility text NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'private')),
    visible_to jsonb NOT NULL DEFAULT '[]'::jsonb,
    extra jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS items_pending_by_source
    ON items (source, seq) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS items_meeting
    ON items (meeting_id) WHERE meeting_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS items_display_seq ON items (display_seq);
CREATE INDEX IF NOT EXISTS items_created_at ON items (created_at);
CREATE INDEX IF NOT EXISTS items_conclusion
    ON items (created_at) WHERE kind = 'conclusion';

-- 회의 (기존 state["meetings"]의 각 항목 = 한 행)
CREATE TABLE IF NOT EXISTS meetings (
    meeting_id text PRIMARY KEY,
    topic text NOT NULL DEFAULT '',
    participants jsonb NOT NULL DEFAULT '[]'::jsonb,
    mode text NOT NULL DEFAULT 'free',
    meeting_turns integer NOT NULL DEFAULT 8,
    target text,
    ended boolean NOT NULL DEFAULT false,
    consensus boolean NOT NULL DEFAULT false,
    speech_count integer NOT NULL DEFAULT 0,
    last_speaker text,
    passes jsonb NOT NULL DEFAULT '[]'::jsonb,
    claim_queue jsonb NOT NULL DEFAULT '[]'::jsonb,
    mentioned jsonb NOT NULL DEFAULT '[]'::jsonb,
    last_activity double precision,
    conclusion_id text,
    agenda_id text,
    agenda_title text,
    seq integer,
    visibility text NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'private')),
    visible_to jsonb NOT NULL DEFAULT '[]'::jsonb,
    extra jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS meetings_active
    ON meetings (last_activity DESC) WHERE ended = false;

-- 안건 (기존 state["agendas"])
CREATE TABLE IF NOT EXISTS agendas (
    id text PRIMARY KEY,
    title text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT 'waiting',
    meeting_id text,
    created_at timestamptz,
    updated_at timestamptz,
    created_by text,
    extra jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS agendas_status ON agendas (status, created_at);

-- 첨부 원본(기존 PostgresAttachments와 같은 모양). 파일 폴백은 attachments.json을 쓴다.
CREATE TABLE IF NOT EXISTS attachments (
    id text PRIMARY KEY,
    filename text NOT NULL,
    content_type text NOT NULL,
    size bigint NOT NULL,
    data bytea NOT NULL,
    uploaded_by text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS attachments_created_at ON attachments (created_at);

-- 발언권 큐: meetings.claim_queue(jsonb 배열)가 정본이고, 조회용 뷰로 펼친다.
CREATE OR REPLACE VIEW v_meeting_claims AS
SELECT m.meeting_id,
       q.source,
       q.ord::integer AS position
FROM meetings m,
     jsonb_array_elements_text(m.claim_queue) WITH ORDINALITY AS q(source, ord);

-- 결론 카드: items(kind='conclusion')의 conclusion jsonb를 컬럼으로 펼친 조회용 뷰.
CREATE OR REPLACE VIEW v_conclusions AS
SELECT id AS item_id,
       meeting_id,
       source,
       created_at,
       conclusion -> 'decided' AS decided,
       conclusion -> 'held' AS held,
       conclusion -> 'owners' AS owners,
       conclusion -> 'approval_needed' AS approval_needed
FROM items
WHERE kind = 'conclusion' AND conclusion IS NOT NULL;

-- 참고(직접 SQL로 signal을 볼 때의 경량 쿼리 — 기본 경로는 메모리 조회라 DB를 안 깬다):
--   SELECT count(*) FROM items
--    WHERE source = $1 AND status = 'pending'
--      AND (visibility = 'public' OR visible_to ? $1);
"""


def iter_statements(sql: str) -> list[str]:
    """SCHEMA_SQL을 개별 statement로 나눈다(문자열 리터럴 안에 ';'가 없는 DDL 전제)."""
    lines = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("--"):
            continue
        lines.append(line)
    cleaned = "\n".join(lines)
    return [stmt.strip() for stmt in cleaned.split(";") if stmt.strip()]


# ---------------------------------------------------------------- 상태 헬퍼
# 기존 main.py에 있던 것을 저장 계층으로 옮겼다(main이 그대로 import한다).


def empty_state() -> dict:
    return {"items": [], "meetings": {}, "agendas": [],
            "cleared_before_seq": 0, "cleared_at": None, "next_seq": 1,
            "guide_downloads": {"total": 0, "days": {}}}


def ensure_state(state: dict) -> dict:
    """기존 저장 데이터 마이그레이션. 원본은 보존하고 새 필드만 채운다."""
    state.setdefault("items", [])
    state.setdefault("meetings", {})
    state.setdefault("agendas", [])
    state.setdefault("cleared_before_seq", 0)
    state.setdefault("cleared_at", None)
    # 설치 가이드 PDF 다운로드 카운터(공개 집계). 기존 저장 데이터에는 없을 수 있다.
    downloads = state.setdefault("guide_downloads", {"total": 0, "days": {}})
    if not isinstance(downloads, dict):
        downloads = state["guide_downloads"] = {"total": 0, "days": {}}
    try:
        downloads["total"] = int(downloads.get("total") or 0)
    except (TypeError, ValueError):
        downloads["total"] = 0
    if not isinstance(downloads.get("days"), dict):
        downloads["days"] = {}
    next_seq = state.get("next_seq") or 1
    for idx, item in enumerate(state["items"], start=1):
        item.setdefault("seq", idx)
        item.setdefault("display_seq", item["seq"])
        item.setdefault("reply_to", None)
        item.setdefault("reply_quote", None)
        item.setdefault("agenda_id", None)
        item.setdefault("attachments", [])
        item.setdefault("visibility", "public")
        item.setdefault("visible_to", [])
        next_seq = max(next_seq, item["display_seq"] + 1, item["seq"] + 1)
    state["next_seq"] = next_seq
    for meeting in state["meetings"].values():
        meeting.setdefault("visibility", "public")
        meeting.setdefault("visible_to", [])
    for agenda in state["agendas"]:
        agenda.setdefault("status", "waiting")
        agenda.setdefault("meeting_id", None)
    return state


def trim_state(state: dict, max_items: int = 1000) -> None:
    """상한 초과 시 오래된 done+acked부터 정리. pending은 절대 지우지 않는다."""
    items = state["items"]
    if len(items) > max_items:
        removable = [i for i in items if i["status"] == "done" and i.get("acked")]
        excess = len(items) - max_items
        drop_ids = {i["id"] for i in removable[:excess]}
        state["items"] = [i for i in items if i["id"] not in drop_ids]


# ---------------------------------------------------------------- 행 매핑

ITEM_COLUMNS = (
    "id", "seq", "display_seq", "source", "kind", "status", "message", "reply",
    "passed", "mentioned", "mode", "created_at", "replied_at", "acked",
    "meeting_id", "topic", "turn_index", "meeting_turns", "participants",
    "target", "conclusion", "reply_to", "reply_quote", "agenda_id",
    "attachments", "visibility", "visible_to",
)
MEETING_COLUMNS = (
    "meeting_id", "topic", "participants", "mode", "meeting_turns", "target",
    "ended", "consensus", "speech_count", "last_speaker", "passes",
    "claim_queue", "mentioned", "last_activity", "conclusion_id", "agenda_id",
    "agenda_title", "seq", "visibility", "visible_to",
)
AGENDA_COLUMNS = (
    "id", "title", "status", "meeting_id", "created_at", "updated_at",
    "created_by",
)

ITEM_JSON = {"mentioned", "participants", "conclusion", "reply_quote",
             "attachments", "visible_to"}
ITEM_TS = {"created_at", "replied_at"}
MEETING_JSON = {"participants", "passes", "claim_queue", "mentioned",
                "visible_to"}
AGENDA_TS = {"created_at", "updated_at"}
AGENDA_JSON_KEYS: set = set()
META_KEYS = ("next_seq", "cleared_before_seq", "cleared_at", "guide_downloads")


def _upsert_sql(table: str, columns: tuple[str, ...], pk: str) -> str:
    cols = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns if c != pk)
    return (f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) "
            f"ON CONFLICT ({pk}) DO UPDATE SET {updates}")


ITEM_UPSERT = _upsert_sql("items", ITEM_COLUMNS + ("extra", "updated_at"), "id")
MEETING_UPSERT = _upsert_sql("meetings",
                             MEETING_COLUMNS + ("extra", "updated_at"),
                             "meeting_id")
AGENDA_UPSERT = _upsert_sql("agendas", AGENDA_COLUMNS + ("extra",), "id")
META_UPSERT = ("INSERT INTO room_meta (key, value, updated_at) VALUES (%s, %s, now()) "
               "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
               "updated_at = now()")


def _dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class PgConn:
    """단일 연결을 재사용하는 최소 커넥션 홀더.

    Neon은 유휴 시 컴퓨트를 정지하므로, 요청마다 새로 connect하지 않고 한 연결을
    오래 쓰되(keep-alive), 끊김(OperationalError 등)이면 한 번 다시 연결한다.
    `connector`는 테스트용 주입 지점(기본은 psycopg.connect).
    """

    def __init__(self, url: str, connector: Optional[Callable] = None,
                 connect_timeout: int = 10):
        self.url = url
        self._connector = connector
        self._connect_timeout = connect_timeout
        self._conn = None
        self._lock = threading.RLock()

    def _connect(self):
        if self._connector is not None:
            return self._connector(self.url)
        import psycopg  # 지연 임포트: 파일 폴백 시 패키지 없어도 동작

        return psycopg.connect(self.url, autocommit=True,
                               connect_timeout=self._connect_timeout)

    @staticmethod
    def _is_disconnect(exc: Exception) -> bool:
        if type(exc).__name__ in ("OperationalError", "InterfaceError"):
            return True
        text = str(exc).lower()
        return ("server closed" in text or "connection is closed" in text
                or "consuming input failed" in text or "terminating connection" in text)

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _get(self):
        conn = self._conn
        if conn is None or getattr(conn, "closed", False):
            conn = self._connect()
            self._conn = conn
        return conn

    def execute(self, sql: str, params=None):
        with self._lock:
            for attempt in (1, 2):
                try:
                    conn = self._get()
                    return conn.execute(sql) if params is None else conn.execute(sql, params)
                except Exception as exc:
                    if attempt == 1 and self._is_disconnect(exc):
                        self._drop()
                        continue
                    raise

    @contextmanager
    def transaction(self):
        """여러 문장을 한 트랜잭션으로. autocommit=True 연결에서도 원자적으로 묶는다."""
        with self._lock:
            for attempt in (1, 2):
                try:
                    conn = self._get()
                    with conn.transaction():
                        yield conn
                    return
                except Exception as exc:
                    if attempt == 1 and self._is_disconnect(exc):
                        self._drop()
                        continue
                    raise

    def close(self) -> None:
        with self._lock:
            self._drop()


class PgStore:
    """정규화 테이블 기반 저장소. FileStore와 같은 인터페이스를 제공한다."""

    backend = "postgres"

    def __init__(self, database_url: str, connector: Optional[Callable] = None):
        self.url = database_url
        self.conn = PgConn(database_url, connector=connector)
        self.lock = threading.Lock()
        self.state = empty_state()
        self._snapshot = self._empty_snapshot()
        if connector is None:
            from psycopg.types.json import Jsonb

            self._jsonb = Jsonb
        else:
            self._jsonb = lambda value: value  # 테스트용 가짜 연결은 파이썬 값을 그대로 받는다
        self.jsonb_wrapper = self._jsonb
        self._apply_schema()
        self._load()

    # ------------------------------------------------------------ 스키마·로드
    def _apply_schema(self) -> None:
        for stmt in iter_statements(SCHEMA_SQL):
            self.conn.execute(stmt)
        from agents import seed_sql

        self.conn.execute(seed_sql())
        self.conn.execute(
            "INSERT INTO schema_migrations (version, name) VALUES (%s, %s) "
            "ON CONFLICT (version) DO NOTHING",
            (SCHEMA_VERSION, SCHEMA_NAME),
        )

    def _load(self) -> None:
        cur = self.conn.execute(
            f"SELECT {', '.join(ITEM_COLUMNS)}, extra FROM items ORDER BY seq")
        items = [self._item_from_row(row) for row in cur.fetchall()]
        cur = self.conn.execute(
            f"SELECT {', '.join(MEETING_COLUMNS)}, extra FROM meetings")
        meetings = {}
        for row in cur.fetchall():
            meeting = self._meeting_from_row(row)
            meetings[meeting["meeting_id"]] = meeting
        cur = self.conn.execute(
            f"SELECT {', '.join(AGENDA_COLUMNS)}, extra FROM agendas")
        agendas = [self._agenda_from_row(row) for row in cur.fetchall()]
        meta = {}
        cur = self.conn.execute("SELECT key, value FROM room_meta")
        for key, value in cur.fetchall():
            meta[key] = value
        state = empty_state()
        state["items"] = items
        state["meetings"] = meetings
        state["agendas"] = agendas
        for key in META_KEYS:
            if key in meta:
                state[key] = meta[key]
        ensure_state(state)
        if not items and not meetings and not agendas:
            self._try_legacy_jsonb(state)
        self.state = state
        self._snapshot = self._snapshot_of(self.state)

    def _try_legacy_jsonb(self, state: dict) -> None:
        """이전 코드의 state(id=1, data jsonb) 한 행이 있으면 한 번 가져온다."""
        try:
            row = self.conn.execute(
                "SELECT to_regclass('public.state')").fetchone()
            if not row or row[0] is None:
                return
            found = self.conn.execute("SELECT data FROM state WHERE id = 1").fetchone()
            if found and isinstance(found[0], dict) and (
                    found[0].get("items") or found[0].get("meetings")
                    or found[0].get("agendas")):
                state.clear()
                state.update(found[0])
                ensure_state(state)
        except Exception as exc:  # 구버전 테이블이 없거나 모양이 다르면 무시
            print(f"[경고] 이전 JSONB 상태 확인 실패(무시): {exc}")

    # ------------------------------------------------------------ 행 변환
    def _item_from_row(self, row: tuple) -> dict:
        item = dict(zip(ITEM_COLUMNS, row[:len(ITEM_COLUMNS)]))
        for col in ITEM_TS:
            item[col] = _iso(item[col])
        extra = row[len(ITEM_COLUMNS)] if len(row) > len(ITEM_COLUMNS) else None
        if isinstance(extra, dict):
            for key, value in extra.items():
                if key not in ITEM_COLUMNS:
                    item[key] = value
        return item

    def _meeting_from_row(self, row: tuple) -> dict:
        meeting = dict(zip(MEETING_COLUMNS, row[:len(MEETING_COLUMNS)]))
        extra = row[len(MEETING_COLUMNS)] if len(row) > len(MEETING_COLUMNS) else None
        if isinstance(extra, dict):
            for key, value in extra.items():
                if key not in MEETING_COLUMNS:
                    meeting[key] = value
        return meeting

    def _agenda_from_row(self, row: tuple) -> dict:
        agenda = dict(zip(AGENDA_COLUMNS, row[:len(AGENDA_COLUMNS)]))
        for col in AGENDA_TS:
            agenda[col] = _iso(agenda[col])
        extra = row[len(AGENDA_COLUMNS)] if len(row) > len(AGENDA_COLUMNS) else None
        if isinstance(extra, dict):
            for key, value in extra.items():
                if key not in AGENDA_COLUMNS:
                    agenda[key] = value
        return agenda

    def _item_row(self, item: dict) -> dict:
        row = {
            "id": item.get("id") or "",
            "seq": int(item.get("seq") or 0),
            "display_seq": int(item.get("display_seq") or item.get("seq") or 0),
            "source": item.get("source") or "web",
            "kind": item.get("kind") or "chat",
            "status": item.get("status") or "done",
            "message": item.get("message") or "",
            "reply": item.get("reply"),
            "passed": bool(item.get("passed")),
            "mentioned": item.get("mentioned") or [],
            "mode": item.get("mode") or "free",
            "created_at": item.get("created_at"),
            "replied_at": item.get("replied_at"),
            "acked": bool(item.get("acked")),
            "meeting_id": item.get("meeting_id"),
            "topic": item.get("topic"),
            "turn_index": item.get("turn_index"),
            "meeting_turns": item.get("meeting_turns"),
            "participants": item.get("participants") or [],
            "target": item.get("target"),
            "conclusion": item.get("conclusion"),
            "reply_to": item.get("reply_to"),
            "reply_quote": item.get("reply_quote"),
            "agenda_id": item.get("agenda_id"),
            "attachments": item.get("attachments") or [],
            "visibility": item.get("visibility") or "public",
            "visible_to": item.get("visible_to") or [],
            "extra": {k: v for k, v in item.items()
                      if k not in ITEM_COLUMNS and k != "updated_at"},
        }
        return row

    def _meeting_row(self, meeting: dict) -> dict:
        return {
            "meeting_id": meeting.get("meeting_id") or "",
            "topic": meeting.get("topic") or "",
            "participants": meeting.get("participants") or [],
            "mode": meeting.get("mode") or "free",
            "meeting_turns": int(meeting.get("meeting_turns") or 8),
            "target": meeting.get("target"),
            "ended": bool(meeting.get("ended")),
            "consensus": bool(meeting.get("consensus")),
            "speech_count": int(meeting.get("speech_count") or 0),
            "last_speaker": meeting.get("last_speaker"),
            "passes": meeting.get("passes") or [],
            "claim_queue": meeting.get("claim_queue") or [],
            "mentioned": meeting.get("mentioned") or [],
            "last_activity": meeting.get("last_activity"),
            "conclusion_id": meeting.get("conclusion_id"),
            "agenda_id": meeting.get("agenda_id"),
            "agenda_title": meeting.get("agenda_title"),
            "seq": meeting.get("seq"),
            "visibility": meeting.get("visibility") or "public",
            "visible_to": meeting.get("visible_to") or [],
            "extra": {k: v for k, v in meeting.items()
                      if k not in MEETING_COLUMNS and k != "updated_at"},
        }

    def _agenda_row(self, agenda: dict) -> dict:
        return {
            "id": agenda.get("id") or "",
            "title": agenda.get("title") or "",
            "status": agenda.get("status") or "waiting",
            "meeting_id": agenda.get("meeting_id"),
            "created_at": agenda.get("created_at"),
            "updated_at": agenda.get("updated_at"),
            "created_by": agenda.get("created_by"),
            "extra": {k: v for k, v in agenda.items() if k not in AGENDA_COLUMNS},
        }

    # ------------------------------------------------------------ 파라미터 변환
    def _params(self, row: dict, columns: tuple[str, ...], json_cols: set,
                ts_cols: set, include_extra: bool, with_updated_at: bool) -> list:
        params = []
        for col in columns:
            value = row.get(col)
            if col in json_cols:
                if value is not None:
                    value = self._jsonb(value)
            elif col in ts_cols:
                value = _dt(value)
            params.append(value)
        if include_extra:
            params.append(self._jsonb(row.get("extra") or {}))
        if with_updated_at:
            params.append(_dt(_now_iso()))
        return params

    @staticmethod
    def _digest(row: dict, columns: tuple[str, ...], extra_key: str = "extra") -> str:
        plain = {c: row.get(c) for c in columns}
        plain[extra_key] = row.get(extra_key) or {}
        return json.dumps(plain, sort_keys=True, ensure_ascii=False, default=str)

    def _snapshot_of(self, state: dict) -> dict:
        return {
            "items": {r["id"]: self._digest(r, ITEM_COLUMNS)
                      for r in (self._item_row(i) for i in state["items"])},
            "meetings": {r["meeting_id"]: self._digest(r, MEETING_COLUMNS)
                         for r in (self._meeting_row(m)
                                   for m in state["meetings"].values())},
            "agendas": {r["id"]: self._digest(r, AGENDA_COLUMNS)
                        for r in (self._agenda_row(a) for a in state["agendas"])},
            "meta": {k: json.dumps(state.get(k), sort_keys=True,
                                   ensure_ascii=False, default=str)
                     for k in META_KEYS},
        }

    @staticmethod
    def _empty_snapshot() -> dict:
        return {"items": {}, "meetings": {}, "agendas": {}, "meta": {}}

    # ------------------------------------------------------------ 저장
    def save(self) -> None:
        """바뀐 행만 upsert/delete. 호출자가 store.lock을 잡은 상태를 전제한다."""
        ensure_state(self.state)
        trim_state(self.state)
        item_rows = [self._item_row(i) for i in self.state["items"]]
        meeting_rows = [self._meeting_row(m) for m in self.state["meetings"].values()]
        agenda_rows = [self._agenda_row(a) for a in self.state["agendas"]]
        new_snap = {
            "items": {r["id"]: self._digest(r, ITEM_COLUMNS) for r in item_rows},
            "meetings": {r["meeting_id"]: self._digest(r, MEETING_COLUMNS)
                         for r in meeting_rows},
            "agendas": {r["id"]: self._digest(r, AGENDA_COLUMNS) for r in agenda_rows},
            "meta": {k: json.dumps(self.state.get(k), sort_keys=True,
                                   ensure_ascii=False, default=str)
                     for k in META_KEYS},
        }
        old = self._snapshot
        items_up = [r for r in item_rows if old["items"].get(r["id"]) != new_snap["items"][r["id"]]]
        meetings_up = [r for r in meeting_rows
                       if old["meetings"].get(r["meeting_id"]) != new_snap["meetings"][r["meeting_id"]]]
        agendas_up = [r for r in agenda_rows if old["agendas"].get(r["id"]) != new_snap["agendas"][r["id"]]]
        items_del = [i for i in old["items"] if i not in new_snap["items"]]
        meetings_del = [i for i in old["meetings"] if i not in new_snap["meetings"]]
        agendas_del = [i for i in old["agendas"] if i not in new_snap["agendas"]]
        meta_up = [k for k in META_KEYS if old["meta"].get(k) != new_snap["meta"][k]]

        if not (items_up or meetings_up or agendas_up or items_del or meetings_del
                or agendas_del or meta_up):
            return

        with self.conn.transaction() as conn:
            for item_id in items_del:
                conn.execute("DELETE FROM items WHERE id = %s", (item_id,))
            for meeting_id in meetings_del:
                conn.execute("DELETE FROM meetings WHERE meeting_id = %s", (meeting_id,))
            for agenda_id in agendas_del:
                conn.execute("DELETE FROM agendas WHERE id = %s", (agenda_id,))
            for row in items_up:
                conn.execute(ITEM_UPSERT, self._params(
                    row, ITEM_COLUMNS, ITEM_JSON, ITEM_TS, True, True))
            for row in meetings_up:
                conn.execute(MEETING_UPSERT, self._params(
                    row, MEETING_COLUMNS, MEETING_JSON, set(), True, True))
            for row in agendas_up:
                conn.execute(AGENDA_UPSERT, self._params(
                    row, AGENDA_COLUMNS, AGENDA_JSON_KEYS, AGENDA_TS, True, False))
            for key in meta_up:
                conn.execute(META_UPSERT,
                             (key, self._jsonb(self.state.get(key))))
        self._snapshot = new_snap

    # ------------------------------------------------------------ 이관용
    def replace_all(self, state: dict) -> None:
        """DB의 방 데이터를 주어진 state로 완전히 교체한다(이관 스크립트 전용)."""
        ensure_state(state)
        with self.conn.transaction() as conn:
            conn.execute("DELETE FROM items")
            conn.execute("DELETE FROM meetings")
            conn.execute("DELETE FROM agendas")
            conn.execute("DELETE FROM room_meta")
        self.state = state
        self._snapshot = self._empty_snapshot()
        self.save()

    def merge_state(self, state: dict) -> None:
        """현재 DB 상태와 주어진 state를 합친다(같은 id는 새 state 우선)."""
        ensure_state(state)
        merged = empty_state()
        merged["meetings"] = {**self.state["meetings"], **state["meetings"]}
        items = {i["id"]: i for i in self.state["items"]}
        items.update({i["id"]: i for i in state["items"]})
        merged["items"] = sorted(items.values(),
                                 key=lambda i: (i.get("display_seq") or 0,
                                                i.get("seq") or 0))
        agendas = {a["id"]: a for a in self.state["agendas"]}
        agendas.update({a["id"]: a for a in state["agendas"]})
        merged["agendas"] = list(agendas.values())
        merged["next_seq"] = max(
            int(self.state.get("next_seq") or 1),
            int(state.get("next_seq") or 1),
            max((max(i.get("display_seq") or 0, i.get("seq") or 0)
                 for i in merged["items"]), default=0) + 1,
        )
        merged["cleared_before_seq"] = max(
            int(self.state.get("cleared_before_seq") or 0),
            int(state.get("cleared_before_seq") or 0))
        cleared = [c for c in (self.state.get("cleared_at"), state.get("cleared_at")) if c]
        merged["cleared_at"] = max(cleared) if cleared else None
        dl_old = self.state.get("guide_downloads") or {"total": 0, "days": {}}
        dl_new = state.get("guide_downloads") or {"total": 0, "days": {}}
        days = dict(dl_old.get("days") or {})
        for day, count in (dl_new.get("days") or {}).items():
            days[day] = max(int(days.get(day) or 0), int(count or 0))
        merged["guide_downloads"] = {
            "total": max(int(dl_old.get("total") or 0), int(dl_new.get("total") or 0)),
            "days": days,
        }
        ensure_state(merged)
        self.state = merged
        self.save()
