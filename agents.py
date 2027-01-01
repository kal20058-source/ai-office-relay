"""비서 슬롯 레지스트리.

지금까지 `main.py`에 하드코딩돼 있던 비서 목록(소스 id·표시 이름·@지목 별칭)을
한 곳으로 모은다. Postgres의 `agents` 테이블에 행이 있으면 그것을 쓰고,
없거나 파일 저장 모드면 내장 기본값(DEFAULT_AGENTS)을 쓴다.

새 비서(예: naver-bird)를 붙일 때 코드를 고치지 않고
`python3 auth_tokens.py add-agent --source naver-bird --name 버드 --aliases "버드,naver-bird"`
로 행과 토큰만 추가하면 된다.
"""

import re
from typing import Iterable, Optional

# (source, 표시 이름, @지목 별칭들) — 순서가 곧 지목 우선순위·표시 순서다.
DEFAULT_AGENTS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("muse", "뮤즈", ("뮤즈", "muse")),
    ("pickle", "피클", ("피클", "pickle")),
    ("rok", "록비서", ("록비서", "rok")),
    ("click", "클릭", ("클릭", "click")),
    ("butjjang", "붓짱", ("붓짱", "butjjang")),
    ("bird", "버드", ("버드", "bird")),
    ("gemini", "제미나이", ("제미나이", "gemini")),
    ("claude", "클로드", ("클로드", "claude")),
    ("gpt", "챗지피티", ("챗지피티", "gpt", "chatgpt")),
)

SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _json_array_literal(values: Iterable[str]) -> str:
    import json

    return _sql_literal(json.dumps(list(values), ensure_ascii=False)) + "::jsonb"


def seed_sql() -> str:
    """기본 9명을 agents 테이블에 넣는 시드 SQL. 이미 있는 행은 건드리지 않는다."""
    rows = []
    for idx, (source, name, aliases) in enumerate(DEFAULT_AGENTS, start=1):
        rows.append(
            f"({_sql_literal(source)}, {_sql_literal(name)}, "
            f"{_json_array_literal(aliases)}, {idx * 10})"
        )
    return (
        "INSERT INTO agents (source, display_name, mention_aliases, sort_order) VALUES\n  "
        + ",\n  ".join(rows)
        + "\nON CONFLICT (source) DO NOTHING;"
    )


class AgentRegistry:
    """비서 슬롯 목록과 @지목 파싱."""

    def __init__(self, entries: list[dict]):
        self.entries = entries
        self._sources = tuple(e["source"] for e in entries)
        self._names = {e["source"]: e["name"] for e in entries}
        self._patterns = {}
        for entry in entries:
            aliases = [a for a in (entry.get("aliases") or []) if a]
            if not aliases:
                aliases = [entry["source"]]
            joined = "|".join(re.escape(a) for a in sorted(aliases, key=len, reverse=True))
            self._patterns[entry["source"]] = re.compile(
                r"@(?:" + joined + r")\b", re.IGNORECASE
            )

    # ------------------------------------------------------------ 생성
    @classmethod
    def default(cls) -> "AgentRegistry":
        return cls([
            {"source": source, "name": name, "aliases": list(aliases)}
            for source, name, aliases in DEFAULT_AGENTS
        ])

    @classmethod
    def from_rows(cls, rows: Iterable[tuple]) -> Optional["AgentRegistry"]:
        entries = []
        for source, display_name, aliases in rows:
            if isinstance(aliases, str):
                import json

                try:
                    aliases = json.loads(aliases)
                except ValueError:
                    aliases = [aliases]
            entries.append({"source": source, "name": display_name,
                            "aliases": list(aliases or [])})
        return cls(entries) if entries else None

    @classmethod
    def load(cls, conn) -> Optional["AgentRegistry"]:
        """conn(PgConn)이 있을 때 agents 테이블에서 레지스트리를 읽는다."""
        cur = conn.execute(
            "SELECT source, display_name, mention_aliases FROM agents "
            "WHERE enabled ORDER BY sort_order, source"
        )
        return cls.from_rows(cur.fetchall())

    # ------------------------------------------------------------ 조회
    def sources(self) -> tuple[str, ...]:
        return self._sources

    def names(self) -> dict[str, str]:
        return dict(self._names)

    def name(self, source: str) -> str:
        return self._names.get(source, source)

    def patterns(self) -> dict[str, re.Pattern]:
        return dict(self._patterns)

    def is_known(self, source: str) -> bool:
        return source in self._names

    def find_mentions(self, text: str) -> list[str]:
        return [s for s in self._sources if self._patterns[s].search(text or "")]

    def as_list(self) -> list[dict]:
        """웹 화면용 목록."""
        return [{"source": e["source"], "name": e["name"]} for e in self.entries]
