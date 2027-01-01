"""테스트용 아주 작은 가짜 Postgres 연결.

실제 DB 없이 storage_pg.PgStore / auth_tokens.PgTokenStore가 내보내는 SQL만
해석한다(INSERT ... ON CONFLICT, DELETE ... WHERE pk = %s, UPDATE agent_tokens,
몇 가지 SELECT). psycopg가 없는 환경에서도 이관·저장 로직을 검증하려는 용도다.
"""

import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any


class FakeCursor:
    def __init__(self, rows=None, rowcount=0):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeDatabase:
    def __init__(self):
        self.tables: dict[str, dict[Any, dict]] = {}

    def table(self, name: str) -> dict[Any, dict]:
        return self.tables.setdefault(name, {})


_INSERT_RE = re.compile(
    r"^INSERT INTO (\w+) \(([^)]+)\) VALUES \(([^)]*)\)"
    r"(?: ON CONFLICT \((\w+)\) DO (UPDATE SET .*|NOTHING))?$",
    re.DOTALL,
)
_DELETE_RE = re.compile(r"^DELETE FROM (\w+)(?: WHERE (\w+) = %s)?$")
_SELECT_RE = re.compile(r"^SELECT (.+?) FROM (\w+)(.*)$", re.DOTALL)


class FakeConn:
    def __init__(self, db: FakeDatabase):
        self.db = db
        self.closed = False

    def close(self):
        self.closed = True

    @contextmanager
    def transaction(self):
        yield self

    def execute(self, sql: str, params=None):
        sql = " ".join(sql.split())
        if params is None and (sql.startswith("CREATE ") or
                               sql.startswith("INSERT INTO agents (source, display_name, mention_aliases, sort_order) VALUES (")):
            return FakeCursor()
        m = _INSERT_RE.match(sql)
        if not m and sql.startswith("INSERT INTO room_meta (key, value, updated_at) VALUES (%s, %s, now())"):
            key, value = params[0], params[1]
            self.db.table("room_meta")[key] = {
                "key": key, "value": value,
                "updated_at": datetime.now(timezone.utc)}
            return FakeCursor(rowcount=1)
        if m:
            table, cols, _placeholders, pk, action = m.groups()
            cols = [c.strip() for c in cols.split(",")]
            pk = pk or cols[0]
            action = action or ""
            values = list(params or ())
            if len(values) < len(cols):
                raise AssertionError(f"파라미터 수 부족: {sql}")
            row = dict(zip(cols, values[:len(cols)]))
            key = row[pk]
            table_data = self.db.table(table)
            if key in table_data and action.strip() == "NOTHING":
                return FakeCursor(rowcount=0)
            if key in table_data:
                table_data[key].update(row)
            else:
                table_data[key] = row
            return FakeCursor(rowcount=1)

        m = _DELETE_RE.match(sql)
        if m:
            table, col = m.groups()
            table_data = self.db.table(table)
            if col is None:
                count = len(table_data)
                table_data.clear()
                return FakeCursor(rowcount=count)
            count = 0
            for key in [k for k, row in table_data.items() if row.get(col) == params[0]]:
                del table_data[key]
                count += 1
            return FakeCursor(rowcount=count)

        if sql.startswith("UPDATE agent_tokens SET revoked_at = now() WHERE id = %s"):
            count = 0
            for row in self.db.table("agent_tokens").values():
                if row["id"] == params[0] and not row.get("revoked_at"):
                    row["revoked_at"] = datetime.now(timezone.utc)
                    count += 1
            return FakeCursor(rowcount=count)
        if sql.startswith("UPDATE agent_tokens SET last_used_at = now() WHERE id = %s"):
            count = 0
            for row in self.db.table("agent_tokens").values():
                if row["id"] == params[0]:
                    row["last_used_at"] = datetime.now(timezone.utc)
                    count += 1
            return FakeCursor(rowcount=count)

        if sql == "SELECT to_regclass('public.state')":
            return FakeCursor([(None,)])

        m = _SELECT_RE.match(sql)
        if m:
            cols_part, table, rest = m.groups()
            cols = [c.strip() for c in cols_part.split(",")]
            rows = list(self.db.table(table).values())
            rest = rest.strip()
            params = list(params or [])
            if rest.startswith("WHERE"):
                clause, _, tail = rest[5:].partition(" ORDER BY ")
                if not tail:
                    clause, _, tail = clause.partition(" LIMIT ")
                else:
                    tail = " ORDER BY " + tail
                rows = self._filter(rows, clause.strip(), params)
                rest = tail.strip()
            if rest.startswith("ORDER BY"):
                order = rest[len("ORDER BY"):].strip()
                limit_one = False
                if "LIMIT 1" in order:
                    order = order.replace("LIMIT 1", "").strip()
                    limit_one = True
                parts = order.replace(",", " ").split()
                column = parts[0]
                direction = parts[-1] if parts[-1].upper() in ("ASC", "DESC") else "ASC"
                rows.sort(key=lambda r: _sortable(r.get(column)),
                          reverse=direction.upper() == "DESC")
                if limit_one:
                    rows = rows[:1]
            out = []
            for row in rows:
                out.append(tuple(row.get(c) for c in cols))
            return FakeCursor(out)

        raise AssertionError(f"가짜 연결이 모르는 SQL: {sql}")

    @staticmethod
    def _filter(rows, clause, params):
        now = datetime.now(timezone.utc)
        if clause == "token_hash = %s AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())":
            token_hash = params[0]
            result = []
            for row in rows:
                if row.get("token_hash") != token_hash or row.get("revoked_at"):
                    continue
                expires = row.get("expires_at")
                if expires is not None and _as_dt(expires) <= now:
                    continue
                result.append(row)
            return result
        if clause == "source = %s AND revoked_at IS NULL":
            return [r for r in rows
                    if r.get("source") == params[0] and not r.get("revoked_at")]
        if clause == "enabled":
            return [r for r in rows if r.get("enabled", True)]
        m = re.match(r"^(\w+) = %s$", clause)
        if m:
            return [r for r in rows if r.get(m.group(1)) == params[0]]
        raise AssertionError(f"가짜 연결이 모르는 WHERE: {clause}")


def _sortable(value):
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    return value or ""


def _as_dt(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def fake_connector(db: FakeDatabase):
    return lambda url: FakeConn(db)
