"""기존 JSON 파일 저장 → Postgres(정규화 테이블) 이관 스크립트.

사용 예:
  # 1) 먼저 무엇이 옮겨지는지만 확인(DB 연결 없음)
  python3 migrate_file_to_pg.py --state /tmp/ai-office-state.json --dry-run

  # 2) 실제 이관(기본: merge — 같은 id는 파일 쪽 우선)
  DATABASE_URL=... python3 migrate_file_to_pg.py \\
      --state /tmp/ai-office-state.json --attachments /tmp/attachments.json

  # 3) DB 내용을 파일 상태로 완전히 교체(기존 DB 내용은 --backup 에 먼저 저장)
  DATABASE_URL=... python3 migrate_file_to_pg.py --state state.json --mode replace \\
      --backup backup-before-replace.json

  # 4) 이전 코드의 state(id=1, data jsonb) 한 행에서 옮길 때
  DATABASE_URL=... python3 migrate_file_to_pg.py --from-legacy-jsonb

비밀값(DATABASE_URL)은 출력하지 않는다. 첨부 원본은 attachments 테이블로 옮기며
같은 id가 이미 있으면 건드리지 않는다.
"""

import argparse
import base64
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from storage_pg import PgStore, empty_state, ensure_state


def _dt(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def load_state_file(path: str) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "items" not in data:
        raise ValueError("상태 JSON 형식이 아닙니다(items 없음)")
    state = empty_state()
    state.update(data)
    ensure_state(state)
    return state


def load_legacy_jsonb_state(database_url: str) -> dict:
    from storage_pg import PgConn

    conn = PgConn(database_url)
    row = conn.execute("SELECT data FROM state WHERE id = 1").fetchone()
    if not row or not isinstance(row[0], dict):
        raise ValueError("이전 state(id=1) 행을 찾을 수 없습니다")
    state = empty_state()
    state.update(row[0])
    ensure_state(state)
    return state


def summarize(state: dict, attachments: Optional[dict] = None) -> str:
    items = state.get("items") or []
    kinds = {}
    for item in items:
        kinds[item.get("kind", "chat")] = kinds.get(item.get("kind", "chat"), 0) + 1
    private = sum(1 for i in items if i.get("visibility") == "private")
    att_bytes = 0
    att_count = 0
    for row in (attachments or {}).values():
        att_count += 1
        att_bytes += int(row.get("size") or 0)
    lines = [
        f"items: {len(items)}건 (종류별 {kinds}, 비공개 {private})",
        f"meetings: {len(state.get('meetings') or {})}건",
        f"agendas: {len(state.get('agendas') or [])}건",
        f"next_seq: {state.get('next_seq')}  cleared_before_seq: {state.get('cleared_before_seq')}",
        f"guide_downloads.total: {(state.get('guide_downloads') or {}).get('total', 0)}",
        f"attachments.json: {att_count}건 / {att_bytes}바이트",
    ]
    return "\n".join("  " + line for line in lines)


def import_attachments(store: PgStore, attachments: dict, dry_run: bool = False) -> int:
    inserted = 0
    for attachment_id, row in attachments.items():
        try:
            data = base64.b64decode(row.get("data") or "")
        except (ValueError, TypeError):
            print(f"  [건너뜀] 첨부 {attachment_id}: base64 해석 실패")
            continue
        if dry_run:
            inserted += 1
            continue
        cur = store.conn.execute(
            "INSERT INTO attachments (id, filename, content_type, size, data, "
            "uploaded_by, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (id) DO NOTHING",
            (attachment_id, row.get("filename") or "첨부파일",
             row.get("content_type") or "application/octet-stream",
             int(row.get("size") or len(data)), data,
             row.get("uploaded_by") or "", _dt(row.get("created_at"))),
        )
        inserted += cur.rowcount or 0
    return inserted


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="파일 저장 상태를 Postgres로 이관")
    parser.add_argument("--state", help="기존 STATE_PATH JSON 파일 경로")
    parser.add_argument("--attachments", help="기존 attachments.json 경로(없으면 자동 탐색)")
    parser.add_argument("--from-legacy-jsonb", action="store_true",
                        help="이전 코드의 state(id=1, data jsonb) 행에서 읽기")
    parser.add_argument("--database-url", default=None,
                        help="대상 Postgres URL(없으면 DATABASE_URL 환경변수)")
    parser.add_argument("--mode", choices=("merge", "replace"), default="merge")
    parser.add_argument("--backup", help="replace 전 현재 DB 상태를 이 JSON 파일로 백업")
    parser.add_argument("--dry-run", action="store_true",
                        help="원본만 읽어 요약 출력. DB에 접속·기록하지 않음")
    args = parser.parse_args(argv)

    database_url = args.database_url or os.environ.get("DATABASE_URL", "").strip()

    if args.from_legacy_jsonb:
        if not database_url:
            print("오류: --from-legacy-jsonb 는 DATABASE_URL 또는 --database-url 이 필요합니다",
                  file=sys.stderr)
            return 1
        state = load_legacy_jsonb_state(database_url)
        attachments_path = None
    else:
        if not args.state:
            print("오류: --state 파일 경로가 필요합니다", file=sys.stderr)
            return 1
        state = load_state_file(args.state)
        attachments_path = args.attachments
        if attachments_path is None:
            sibling = Path(args.state).with_name("attachments.json")
            attachments_path = str(sibling) if sibling.exists() else None

    attachments: dict = {}
    if attachments_path and Path(attachments_path).exists():
        try:
            attachments = json.loads(Path(attachments_path).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"  [경고] 첨부 파일을 읽지 못함({exc}); 첨부는 건너뜁니다")
            attachments = {}

    print("이관할 원본 요약:")
    print(summarize(state, attachments))
    if args.dry_run:
        print("(dry-run: DB에 아무것도 쓰지 않았습니다)")
        return 0
    if not database_url:
        print("오류: DATABASE_URL 또는 --database-url 이 필요합니다", file=sys.stderr)
        return 1

    store = PgStore(database_url)
    print("대상 DB 현재 상태:")
    print(summarize(store.state))

    if args.mode == "replace":
        if args.backup:
            Path(args.backup).write_text(
                json.dumps(store.state, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"현재 DB 상태 백업 저장: {args.backup}")
        store.replace_all(state)
    else:
        store.merge_state(state)

    inserted = import_attachments(store, attachments) if attachments else 0
    reloaded = PgStore(database_url)
    print("이관 후 DB 상태(새 연결로 다시 읽음):")
    print(summarize(reloaded.state))
    print(f"첨부 새로 저장: {inserted}건")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
