"""비서별 개별 토큰 관리 — 2단계 개조(보안 강화).

- 토큰은 `aio_` + 256비트 랜덤(URL-safe base64, 43자) = 47자.
- 저장소에는 평문을 절대 남기지 않고 SHA-256 16진 해시만 둔다(토큰 자체가 고엔트로피라
  소금 없는 SHA-256으로 충분 — speedwagon-fedi의 agents.token_hash와 같은 방식).
- 권한(scopes)은 토큰마다 jsonb 배열로 둔다:
    poll       GET  /api/chat/signal, /api/chat/pending
    claim      POST /api/chat/claim
    reply      POST /api/chat/reply
    message    POST /api/chat/agent-message
    conclusion POST /api/chat/conclusion
    feed       GET  /api/chat/agent-feed
    upload     POST /api/chat/upload, GET/DELETE /api/chat/attachment/{id}
    agenda     POST /api/chat/agenda, /api/chat/agenda/status

CLI 예:
  python3 auth_tokens.py issue --source pickle --label "땡스 폰"
  python3 auth_tokens.py rotate --source pickle
  python3 auth_tokens.py revoke --id <token_id>
  python3 auth_tokens.py list
  python3 auth_tokens.py add-agent --source naver-bird --name 버드 --aliases "버드,naver-bird"

저장소 선택: --database-url 또는 환경변수 DATABASE_URL 이 있으면 Postgres(agent_tokens),
없으면 --file(기본 agent_tokens.json) 로컬 파일(개발·파일 폴백 모드 전용).
이 파일은 토큰 발급 시에만 평문 토큰을 출력한다. 출력물을 로그·채팅에 남기지 말 것.
"""

import argparse
import hashlib
import json
import os
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

TOKEN_PREFIX = "aio_"
ALL_SCOPES = ("poll", "claim", "reply", "message", "conclusion", "feed",
              "upload", "agenda")
DEFAULT_SCOPES = ALL_SCOPES
LAST_USED_TOUCH_SECONDS = 3600


class TokenError(Exception):
    pass


@dataclass(frozen=True)
class AgentIdentity:
    """인증된 호출자. legacy=True면 공용 RELAY_SHARED_KEY(전환 기간 전용)다."""
    source: Optional[str]
    token_id: Optional[str] = None
    scopes: frozenset = field(default_factory=frozenset)
    legacy: bool = False

    def has_scope(self, scope: str) -> bool:
        return self.legacy or scope in self.scopes


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_hint(token: str) -> str:
    """목록에서 토큰을 구분하기 위한 앞 12자 힌트(전체 47자 중 일부, 비밀 유지)."""
    return token[:12]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_scopes(scopes) -> list[str]:
    if not scopes:
        return list(DEFAULT_SCOPES)
    if isinstance(scopes, str):
        scopes = [s.strip() for s in scopes.split(",") if s.strip()]
    unknown = [s for s in scopes if s not in ALL_SCOPES]
    if unknown:
        raise TokenError(f"알 수 없는 권한 범위: {', '.join(unknown)} "
                         f"(가능: {', '.join(ALL_SCOPES)})")
    return list(dict.fromkeys(scopes))


def _public(record: dict) -> dict:
    return {k: v for k, v in record.items() if k != "token_hash"}


class _BaseTokenStore:
    def __init__(self):
        self._touched: dict[str, float] = {}
        self._touch_lock = threading.Lock()

    # 서브클래스가 구현: _find_by_hash, _insert, _update_revoked, _list_records,
    #                    _touch_last_used, _find_by_id, _latest_active
    def _should_touch(self, token_id: str) -> bool:
        now = time.time()
        with self._touch_lock:
            last = self._touched.get(token_id)
            if last is not None and now - last < LAST_USED_TOUCH_SECONDS:
                return False
            self._touched[token_id] = now
            return True

    def verify(self, token: str) -> Optional[AgentIdentity]:
        if not token or not token.startswith(TOKEN_PREFIX):
            return None
        record = self._find_by_hash(hash_token(token))
        if record is None:
            return None
        if record.get("revoked_at"):
            return None
        expires = record.get("expires_at")
        if expires:
            try:
                if datetime.fromisoformat(str(expires)) <= datetime.now(timezone.utc):
                    return None
            except ValueError:
                return None
        if self._should_touch(record["id"]):
            try:
                self._touch_last_used(record["id"])
            except Exception:
                pass
        scopes = record.get("scopes") or []
        if isinstance(scopes, str):
            try:
                scopes = json.loads(scopes)
            except ValueError:
                scopes = []
        return AgentIdentity(source=record["source"], token_id=record["id"],
                             scopes=frozenset(scopes), legacy=False)

    def issue(self, source: str, label: str = "", scopes=None,
              expires_days: Optional[int] = None, rotated_from: Optional[str] = None):
        token = new_token()
        now = datetime.now(timezone.utc)
        record = {
            "id": secrets.token_hex(12),
            "source": source,
            "label": label or "",
            "token_hash": hash_token(token),
            "token_hint": token_hint(token),
            "scopes": _norm_scopes(scopes),
            "created_at": now.isoformat(),
            "last_used_at": None,
            "expires_at": (now + timedelta(days=expires_days)).isoformat()
            if expires_days else None,
            "revoked_at": None,
            "rotated_from": rotated_from,
        }
        self._insert(record)
        return _public(record), token

    def rotate(self, token_id: Optional[str] = None, source: Optional[str] = None):
        if token_id:
            old = self._find_by_id(token_id)
        elif source:
            old = self._latest_active(source)
        else:
            raise TokenError("--id 또는 --source 가 필요합니다")
        if old is None:
            raise TokenError("회전할 활성 토큰을 찾을 수 없습니다")
        if old.get("revoked_at"):
            raise TokenError("이미 폐기된 토큰입니다")
        self._mark_revoked(old["id"])
        expires_days = None
        expires = old.get("expires_at")
        if expires:
            try:
                delta = datetime.fromisoformat(str(expires)) - datetime.now(timezone.utc)
                expires_days = max(0, int(delta.total_seconds() // 86400))
            except (ValueError, TypeError):
                expires_days = None
        return self.issue(old["source"], label=old.get("label") or "",
                          scopes=old.get("scopes"), expires_days=expires_days,
                          rotated_from=old["id"])

    def revoke(self, token_id: Optional[str] = None, source: Optional[str] = None) -> int:
        if token_id:
            return self._mark_revoked(token_id)
        if source:
            count = 0
            for record in self._list_records():
                if record["source"] == source and not record.get("revoked_at"):
                    count += self._mark_revoked(record["id"])
            return count
        raise TokenError("--id 또는 --source 가 필요합니다")

    def list(self, source: Optional[str] = None, include_revoked: bool = False) -> list[dict]:
        records = self._list_records()
        out = []
        for record in records:
            if source and record["source"] != source:
                continue
            if record.get("revoked_at") and not include_revoked:
                continue
            out.append(_public(record))
        return out


class FileTokenStore(_BaseTokenStore):
    """개발·파일 저장 모드용. 해시만 담긴 JSON 파일 하나를 원자적으로 쓴다."""

    def __init__(self, path: str):
        super().__init__()
        self.path = Path(path)
        self._lock = threading.Lock()
        self._records: dict[str, dict] = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self._records = data.get("records", {}) if isinstance(data, dict) else {}
            except (json.JSONDecodeError, OSError):
                self._records = {}

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({"records": self._records}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(self.path)

    def _find_by_hash(self, token_hash: str) -> Optional[dict]:
        with self._lock:
            record = self._records.get(token_hash)
            return dict(record) if record else None

    def _find_by_id(self, token_id: str) -> Optional[dict]:
        with self._lock:
            for record in self._records.values():
                if record["id"] == token_id:
                    return dict(record)
        return None

    def _latest_active(self, source: str) -> Optional[dict]:
        candidates = [r for r in self.list(source=source) if r["source"] == source]
        if not candidates:
            return None
        candidates.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        return candidates[0]

    def _insert(self, record: dict) -> None:
        with self._lock:
            self._records[record["token_hash"]] = dict(record)
            self._persist()

    def _mark_revoked(self, token_id: str) -> int:
        with self._lock:
            for record in self._records.values():
                if record["id"] == token_id and not record.get("revoked_at"):
                    record["revoked_at"] = _now_iso()
                    self._persist()
                    return 1
        return 0

    def _list_records(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._records.values()]

    def _touch_last_used(self, token_id: str) -> None:
        with self._lock:
            for record in self._records.values():
                if record["id"] == token_id:
                    record["last_used_at"] = _now_iso()
                    self._persist()
                    return


class PgTokenStore(_BaseTokenStore):
    """Postgres agent_tokens 테이블 저장소. conn은 storage_pg.PgConn."""

    SELECT_COLS = ("id, source, label, token_hint, scopes, created_at, "
                   "last_used_at, expires_at, revoked_at, rotated_from")

    def __init__(self, conn, jsonb=None):
        super().__init__()
        self.conn = conn
        if jsonb is None:
            try:
                from psycopg.types.json import Jsonb

                jsonb = Jsonb
            except ImportError:
                jsonb = lambda value: value  # noqa: E731
        self._jsonb = jsonb

    @staticmethod
    def _record(row: tuple) -> dict:
        keys = ("id", "source", "label", "token_hint", "scopes", "created_at",
                "last_used_at", "expires_at", "revoked_at", "rotated_from")
        record = dict(zip(keys, row))
        for key in ("created_at", "last_used_at", "expires_at", "revoked_at"):
            value = record.get(key)
            if value is not None and not isinstance(value, str):
                record[key] = value.isoformat()
        scopes = record.get("scopes")
        if isinstance(scopes, str):
            try:
                record["scopes"] = json.loads(scopes)
            except ValueError:
                record["scopes"] = []
        return record

    def _find_by_hash(self, token_hash: str) -> Optional[dict]:
        row = self.conn.execute(
            f"SELECT {self.SELECT_COLS} FROM agent_tokens "
            "WHERE token_hash = %s AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > now())",
            (token_hash,),
        ).fetchone()
        return self._record(row) if row else None

    def _find_by_id(self, token_id: str) -> Optional[dict]:
        row = self.conn.execute(
            f"SELECT {self.SELECT_COLS} FROM agent_tokens WHERE id = %s",
            (token_id,),
        ).fetchone()
        return self._record(row) if row else None

    def _latest_active(self, source: str) -> Optional[dict]:
        row = self.conn.execute(
            f"SELECT {self.SELECT_COLS} FROM agent_tokens "
            "WHERE source = %s AND revoked_at IS NULL "
            "ORDER BY created_at DESC LIMIT 1",
            (source,),
        ).fetchone()
        return self._record(row) if row else None

    @staticmethod
    def _dt(value):
        if value is None or isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            return None

    def _insert(self, record: dict) -> None:
        self.conn.execute(
            "INSERT INTO agent_tokens (id, source, label, token_hash, token_hint, "
            "scopes, created_at, expires_at, rotated_from) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (record["id"], record["source"], record["label"], record["token_hash"],
             record["token_hint"], self._jsonb(record["scopes"]),
             self._dt(record["created_at"]), self._dt(record["expires_at"]),
             record["rotated_from"]),
        )

    def _mark_revoked(self, token_id: str) -> int:
        cur = self.conn.execute(
            "UPDATE agent_tokens SET revoked_at = now() "
            "WHERE id = %s AND revoked_at IS NULL", (token_id,))
        return cur.rowcount or 0

    def _list_records(self) -> list[dict]:
        cur = self.conn.execute(
            f"SELECT {self.SELECT_COLS} FROM agent_tokens ORDER BY created_at DESC")
        return [self._record(row) for row in cur.fetchall()]

    def _touch_last_used(self, token_id: str) -> None:
        self.conn.execute(
            "UPDATE agent_tokens SET last_used_at = now() WHERE id = %s",
            (token_id,))


def build_token_store(conn=None, file_path: Optional[str] = None,
                      jsonb=None) -> _BaseTokenStore:
    """conn(PgConn)이 있으면 Postgres, 없으면 파일 저장소."""
    if conn is not None:
        return PgTokenStore(conn, jsonb=jsonb)
    return FileTokenStore(file_path or "agent_tokens.json")


# ---------------------------------------------------------------- CLI

def _connect(database_url: str):
    from storage_pg import PgConn, SCHEMA_SQL, iter_statements

    conn = PgConn(database_url)
    for stmt in iter_statements(SCHEMA_SQL):
        conn.execute(stmt)
    from agents import seed_sql

    conn.execute(seed_sql())
    return conn


def _pg_store(database_url: str) -> PgTokenStore:
    from storage_pg import PgConn

    conn = _connect(database_url)
    from psycopg.types.json import Jsonb

    return PgTokenStore(conn, jsonb=Jsonb)


def _store_from_args(args):
    database_url = getattr(args, "database_url", None) or os.environ.get("DATABASE_URL", "").strip()
    if database_url and getattr(args, "file", None) is None:
        return _pg_store(database_url), True
    path = (getattr(args, "file", None) or os.environ.get("AGENT_TOKENS_FILE", "").strip()
            or "agent_tokens.json")
    return FileTokenStore(path), False


def _print_record(record: dict) -> None:
    print(f"  id={record['id']}  source={record['source']}  "
          f"label={record.get('label', '')!r}  hint={record.get('token_hint', '')}  "
          f"scopes={','.join(record.get('scopes') or [])}  "
          f"created={record.get('created_at')}  "
          f"expires={record.get('expires_at')}  revoked={record.get('revoked_at')}")


def _add_agent(database_url: str, source: str, name: str, aliases: list[str],
               sort_order: int) -> None:
    from agents import SOURCE_RE

    if not SOURCE_RE.match(source):
        raise TokenError("source는 영문 소문자·숫자·-·_ 2~32자여야 합니다")
    conn = _connect(database_url)
    from psycopg.types.json import Jsonb

    conn.execute(
        "INSERT INTO agents (source, display_name, mention_aliases, sort_order) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (source) DO UPDATE SET "
        "display_name = EXCLUDED.display_name, "
        "mention_aliases = EXCLUDED.mention_aliases, "
        "sort_order = EXCLUDED.sort_order, enabled = true",
        (source, name, Jsonb(aliases), sort_order),
    )
    print(f"agents 테이블에 '{source}' 저장 완료. 릴레이를 재시작하면 슬롯이 열립니다.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AI 비서실 비서별 토큰 관리")
    parser.add_argument("--database-url", default=None,
                        help="Postgres URL(없으면 DATABASE_URL 환경변수)")
    parser.add_argument("--file", default=None,
                        help="파일 토큰 저장소 경로(개발 전용). DATABASE_URL보다 우선")
    sub = parser.add_subparsers(dest="command", required=True)

    p_issue = sub.add_parser("issue", help="새 토큰 발급(평문은 이때 한 번만 표시)")
    p_issue.add_argument("--source", required=True)
    p_issue.add_argument("--label", default="")
    p_issue.add_argument("--scopes", default=",".join(DEFAULT_SCOPES))
    p_issue.add_argument("--expires-days", type=int, default=None)

    p_rotate = sub.add_parser("rotate", help="토큰 회전(옛 토큰 즉시 무효)")
    p_rotate.add_argument("--id", default=None)
    p_rotate.add_argument("--source", default=None)

    p_revoke = sub.add_parser("revoke", help="토큰 폐기")
    p_revoke.add_argument("--id", default=None)
    p_revoke.add_argument("--source", default=None)

    p_list = sub.add_parser("list", help="토큰 목록(해시 제외)")
    p_list.add_argument("--source", default=None)
    p_list.add_argument("--all", action="store_true", help="폐기된 토큰 포함")

    p_agent = sub.add_parser("add-agent", help="비서 슬롯 추가(Postgres agents 테이블)")
    p_agent.add_argument("--source", required=True)
    p_agent.add_argument("--name", required=True)
    p_agent.add_argument("--aliases", default="")
    p_agent.add_argument("--sort", type=int, default=100)

    args = parser.parse_args(argv)
    try:
        if args.command == "add-agent":
            database_url = args.database_url or os.environ.get("DATABASE_URL", "").strip()
            if not database_url:
                raise TokenError("add-agent는 Postgres가 필요합니다(--database-url 또는 DATABASE_URL)")
            aliases = [a.strip() for a in args.aliases.split(",") if a.strip()] or [args.source]
            _add_agent(database_url, args.source, args.name, aliases, args.sort)
            return 0

        store, is_pg = _store_from_args(args)
        if args.command == "issue":
            if is_pg and args.source not in _known_pg_sources(store):
                raise TokenError(f"agents 테이블에 '{args.source}' 슬롯이 없습니다. "
                                 "먼저 add-agent로 추가하세요.")
            record, token = store.issue(args.source, label=args.label,
                                        scopes=args.scopes,
                                        expires_days=args.expires_days)
            _print_record(record)
            print("\nTOKEN (지금 한 번만 표시 — 금고/환경변수에만 저장):")
            print(token)
        elif args.command == "rotate":
            record, token = store.rotate(token_id=args.id, source=args.source)
            _print_record(record)
            print("\nTOKEN (지금 한 번만 표시 — 옛 토큰은 즉시 무효):")
            print(token)
        elif args.command == "revoke":
            count = store.revoke(token_id=args.id, source=args.source)
            print(f"폐기된 토큰: {count}개")
        elif args.command == "list":
            for record in store.list(source=args.source, include_revoked=args.all):
                _print_record(record)
        return 0
    except TokenError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1


def _known_pg_sources(store: PgTokenStore) -> set:
    rows = store.conn.execute(
        "SELECT source FROM agents WHERE enabled").fetchall()
    return {row[0] for row in rows}


if __name__ == "__main__":
    raise SystemExit(main())
