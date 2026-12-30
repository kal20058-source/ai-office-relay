"""개조 1단계 테스트: 개별 토큰 인증 · 공개 범위(visibility) · 확장 슬롯 · 정규화 Postgres 저장."""

import base64
import json
import os
import sys
import tempfile

os.environ.setdefault("RELAY_SHARED_KEY", "test-shared-key")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ["STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from auth_tokens import FileTokenStore, PgTokenStore, hash_token  # noqa: E402
from fake_pg import FakeDatabase, fake_connector  # noqa: E402
from storage_pg import PgConn, PgStore, SCHEMA_SQL, empty_state, ensure_state, iter_statements  # noqa: E402

client = TestClient(main.app)
SHARED = {"X-API-Key": "test-shared-key"}


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    main.store.state = {"items": [], "meetings": {}}
    main.store.save()
    main._agent_message_rate.clear()
    main._legacy_warn_seen.clear()
    monkeypatch.delenv("AGENT_AUTH_MODE", raising=False)
    monkeypatch.setattr(main, "token_store",
                        FileTokenStore(str(tmp_path / "agent_tokens.json")))
    yield


@pytest.fixture()
def session_headers(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {"aud": "test-client-id", "email": "boss@example.com",
                "email_verified": "true"}

    monkeypatch.setattr(main, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['session_token']}"}


def issue(source: str, scopes=None) -> str:
    _, token = main.token_store.issue(source, label="test", scopes=scopes)
    return token


def h(token: str) -> dict:
    return {"X-API-Key": token}


def send(session_headers, **kwargs):
    payload = {"message": "테스트 주제"}
    payload.update(kwargs)
    resp = client.post("/api/chat/send", json=payload, headers=session_headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _item(item_id, message, seq):
    return {"id": item_id, "seq": seq, "display_seq": seq, "source": "web",
            "kind": "chat", "status": "done", "message": message, "reply": None,
            "passed": False, "mentioned": [], "mode": "free",
            "created_at": "2026-12-30T00:00:00+00:00", "replied_at": None,
            "acked": True, "meeting_id": None, "topic": None, "turn_index": None,
            "meeting_turns": None, "participants": [], "target": None,
            "conclusion": None, "reply_to": None, "reply_quote": None,
            "agenda_id": None, "attachments": [], "visibility": "public",
            "visible_to": []}


# ---------------------------------------------------------------- 토큰 인증 전환

def test_shared_mode_is_default_and_rejects_agent_tokens(session_headers):
    token = issue("pickle")
    # 기본값(shared)에서는 예전처럼 공용 키만 허용된다(배포 직후 동작 변화 없음)
    assert client.get("/api/chat/signal?source=pickle", headers=SHARED).status_code == 200
    assert client.get("/api/chat/signal?source=pickle", headers=h(token)).status_code == 401


def test_dual_mode_accepts_both_and_logs_legacy_warning(session_headers, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_AUTH_MODE", "dual")
    token = issue("pickle")
    assert client.get("/api/chat/signal?source=pickle", headers=h(token)).status_code == 200
    assert client.get("/api/chat/signal?source=muse", headers=SHARED).status_code == 200
    assert "[경고] 공용 RELAY_SHARED_KEY" in capsys.readouterr().out
    assert client.get("/api/chat/signal?source=pickle",
                      headers={"X-API-Key": "aio_wrong"}).status_code == 401


def test_token_mode_rejects_shared_key(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    token = issue("pickle")
    assert client.get("/api/chat/signal?source=pickle", headers=SHARED).status_code == 401
    assert client.get("/api/chat/signal?source=pickle", headers=h(token)).status_code == 200


def test_token_cannot_act_for_another_source(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    pickle_tok = issue("pickle")
    muse_tok = issue("muse")
    assert client.get("/api/chat/signal?source=muse", headers=h(pickle_tok)).status_code == 403
    assert client.get("/api/chat/pending?source=muse", headers=h(pickle_tok)).status_code == 403
    resp = client.post("/api/chat/agent-message", headers=h(pickle_tok),
                       json={"source": "muse", "message": "내가 뮤즈인 척"})
    assert resp.status_code == 403
    assert client.get("/api/chat/signal?source=muse", headers=h(muse_tok)).status_code == 200


def test_token_can_only_reply_to_own_pending_and_needs_scope(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    pickle_tok = issue("pickle")
    muse_tok = issue("muse")
    poll_only = issue("pickle", scopes="poll")
    send(session_headers, participants=["pickle", "muse"])
    pickle_item = client.get("/api/chat/pending?source=pickle",
                             headers=h(pickle_tok)).json()["items"][0]
    muse_item = client.get("/api/chat/pending?source=muse",
                           headers=h(muse_tok)).json()["items"][0]

    # 남의 몫 항목에 답하려 하면 403
    resp = client.post("/api/chat/reply", headers=h(pickle_tok),
                       json={"id": muse_item["id"], "reply": "가로채기"})
    assert resp.status_code == 403
    # reply 권한이 없는 토큰은 403
    resp = client.post("/api/chat/reply", headers=h(poll_only),
                       json={"id": pickle_item["id"], "reply": "권한 없음"})
    assert resp.status_code == 403
    # 자기 몫 + 권한 있으면 통과(자유 토론: 먼저 손들기)
    claim = client.post("/api/chat/claim", headers=h(pickle_tok),
                        json={"meeting_id": pickle_item["meeting_id"],
                              "source": "pickle"})
    assert claim.status_code == 200, claim.text
    resp = client.post("/api/chat/reply", headers=h(pickle_tok),
                       json={"id": pickle_item["id"], "reply": "피클 의견", "consensus": True})
    assert resp.status_code == 200, resp.text


def test_token_for_conclusion_defaults_to_own_source(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    muse_tok = issue("muse")
    response = send(session_headers, participants=["muse"])
    resp = client.post("/api/chat/conclusion", headers=h(muse_tok),
                       json={"meeting_id": response["meeting_id"], "decided": ["결정"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["latest_conclusion"]["source"] == "muse"


def test_file_token_store_hashes_only_and_rotate_revoke():
    store = main.token_store
    record, token = store.issue("pickle", label="땡스 폰")
    assert token.startswith("aio_") and len(token) == 47
    raw = (store.path).read_text(encoding="utf-8")
    assert token not in raw, "평문 토큰이 파일에 남으면 안 된다"
    assert hash_token(token) in raw
    assert store.verify(token).source == "pickle"
    assert store.verify(token + "x") is None

    new_record, new_token = store.rotate(source="pickle")
    assert new_record["rotated_from"] == record["id"]
    assert store.verify(token) is None
    assert store.verify(new_token).source == "pickle"

    assert store.revoke(source="pickle") == 1
    assert store.verify(new_token) is None
    listed = store.list(include_revoked=True)
    assert len(listed) == 2 and all("token_hash" not in r for r in listed)


def test_pg_token_store_issue_verify_rotate_revoke():
    db = FakeDatabase()
    conn = PgConn("postgresql://fake/db", connector=fake_connector(db))
    for stmt in iter_statements(SCHEMA_SQL):
        conn.execute(stmt)
    conn.execute(
        "INSERT INTO agents (source, display_name, mention_aliases, sort_order) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (source) DO NOTHING",
        ("pickle", "피클", ["피클", "pickle"], 20),
    )
    # 가짜 연결은 파이썬 값을 그대로 받으므로 jsonb 래퍼를 쓰지 않는다(PgStore와 같은 규칙).
    store = PgTokenStore(conn, jsonb=lambda value: value)
    record, token = store.issue("pickle", label="폰", scopes="poll,reply")
    identity = store.verify(token)
    assert identity.source == "pickle" and identity.token_id == record["id"]
    assert identity.has_scope("reply") and not identity.has_scope("upload")
    assert store.verify("aio_wrong") is None

    rotated, token2 = store.rotate(source="pickle")
    assert rotated["rotated_from"] == record["id"]
    assert store.verify(token) is None
    assert store.verify(token2).source == "pickle"

    assert store.revoke(source="pickle") == 1
    assert store.verify(token2) is None
    listed = store.list(include_inactive=True) if False else store.list(include_revoked=True)
    assert len(listed) == 2 and all("token_hash" not in r for r in listed)


def test_healthz_reports_auth_mode(monkeypatch):
    body = client.get("/healthz").json()
    assert body["auth_mode"] == "shared" and body["agents"] == 9
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    assert client.get("/healthz").json()["auth_mode"] == "token"


# ---------------------------------------------------------------- 공개 범위(visibility)

def test_private_meeting_only_for_targets(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    pickle_tok = issue("pickle")
    muse_tok = issue("muse")
    send(session_headers, message="비밀 지시입니다", participants=["pickle"],
         visibility="private")

    p = client.get("/api/chat/pending?source=pickle", headers=h(pickle_tok)).json()
    assert len(p["items"]) == 1
    assert any("비밀 지시" in m["text"] for m in p["context"])
    assert p["items"][0]["visibility"] == "private"
    assert p["items"][0]["visible_to"] == ["pickle"]

    m = client.get("/api/chat/pending?source=muse", headers=h(muse_tok)).json()
    assert m["items"] == []
    assert all("비밀 지시" not in x["text"] for x in m["context"])

    pickle_feed = client.get("/api/chat/agent-feed", headers=h(pickle_tok)).json()
    assert any("비밀 지시" in (i.get("message") or "") for i in pickle_feed["items"])
    muse_feed = client.get("/api/chat/agent-feed", headers=h(muse_tok)).json()
    assert all("비밀 지시" not in (i.get("message") or "") for i in muse_feed["items"])
    assert muse_feed["active_meetings"] == []

    # 대표님(웹 세션)은 전부 보고 visibility 표시가 실린다
    web_feed = client.get("/api/chat/feed", headers=session_headers).json()
    private_items = [i for i in web_feed["items"] if i.get("message") == "비밀 지시입니다"]
    assert private_items and private_items[0]["visibility"] == "private"
    assert web_feed["active_meetings"][0]["visibility"] == "private"


def test_public_meeting_visible_to_all_tokens(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    pickle_tok = issue("pickle")
    muse_tok = issue("muse")
    send(session_headers, message="공개 안건", participants=["pickle", "muse"])
    m = client.get("/api/chat/pending?source=muse", headers=h(muse_tok)).json()
    assert any("공개 안건" in x["text"] for x in m["context"])
    p = client.get("/api/chat/pending?source=pickle", headers=h(pickle_tok)).json()
    assert any("공개 안건" in x["text"] for x in p["context"])


def test_private_reply_inherits_visibility(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    pickle_tok = issue("pickle")
    send(session_headers, message="비밀 지시", participants=["pickle"],
         visibility="private")
    item = client.get("/api/chat/pending?source=pickle",
                      headers=h(pickle_tok)).json()["items"][0]
    resp = client.post("/api/chat/reply", headers=h(pickle_tok),
                       json={"id": item["id"], "reply": "비밀 답변", "consensus": True})
    assert resp.status_code == 200, resp.text
    web_feed = client.get("/api/chat/feed", headers=session_headers).json()
    replies = [i for i in web_feed["items"] if i.get("reply") == "비밀 답변"]
    assert replies and replies[0]["visibility"] == "private"
    assert replies[0]["visible_to"] == ["pickle"]


def test_agent_cannot_quote_private_item_it_cannot_see(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    pickle_tok = issue("pickle")
    send(session_headers, message="뮤즈만 볼 비밀", participants=["muse"],
         visibility="private")
    web_feed = client.get("/api/chat/feed", headers=session_headers).json()
    private_id = [i for i in web_feed["items"]
                  if i.get("message") == "뮤즈만 볼 비밀"][0]["id"]
    resp = client.post("/api/chat/agent-message", headers=h(pickle_tok),
                       json={"source": "pickle", "message": "인용 시도",
                             "reply_to": private_id})
    assert resp.status_code == 404


def test_legacy_shared_key_keeps_admin_view_in_shared_mode(session_headers):
    send(session_headers, message="비밀 지시", participants=["pickle"],
         visibility="private")
    feed = client.get("/api/chat/agent-feed", headers=SHARED).json()
    assert any("비밀 지시" in (i.get("message") or "") for i in feed["items"])


def test_one_on_one_private_excludes_other_agent(session_headers, monkeypatch):
    monkeypatch.setenv("AGENT_AUTH_MODE", "token")
    claude_tok = issue("claude")
    gemini_tok = issue("gemini")
    send(session_headers, message="클로드 1:1 비밀", participants=["claude"],
         target="claude", meeting_turns=1, visibility="private")
    assert len(client.get("/api/chat/pending?source=claude",
                          headers=h(claude_tok)).json()["items"]) == 1
    g = client.get("/api/chat/pending?source=gemini", headers=h(gemini_tok)).json()
    assert g["items"] == [] and all("클로드 1:1 비밀" not in x["text"] for x in g["context"])


# ---------------------------------------------------------------- 확장 슬롯(레지스트리)

def test_default_registry_mentions_keep_order():
    assert main.find_mentions("@클릭 @챗지피티 @뮤즈") == ["muse", "click", "gpt"]
    assert main.find_mentions("@chatgpt") == ["gpt"]


def test_new_agent_slot_without_code_change(session_headers, monkeypatch):
    base = main.AgentRegistry.default()
    entries = [dict(e) for e in base.entries]
    entries.append({"source": "naver-bird", "name": "네이버버드",
                    "aliases": ["네이버버드", "naver-bird"]})
    registry = main.AgentRegistry(entries)
    monkeypatch.setattr(main, "registry", registry)
    monkeypatch.setattr(main, "AGENTS", registry.sources())
    monkeypatch.setattr(main, "NAMES", {"web": "대표님", **registry.names()})

    assert main.find_mentions("@naver-bird 의견 주세요") == ["naver-bird"]
    resp = client.post("/api/chat/send", headers=session_headers,
                       json={"message": "@naver-bird 인사해 주세요",
                             "participants": ["naver-bird"]})
    assert resp.status_code == 200, resp.text
    signal = client.get("/api/chat/signal?source=naver-bird", headers=SHARED)
    assert signal.status_code == 200 and signal.json()["has_pending"] is True
    pending = client.get("/api/chat/pending?source=naver-bird", headers=SHARED).json()
    assert len(pending["items"]) == 1
    assert pending["items"][0]["mentioned"] == ["naver-bird"]

    bad = client.post("/api/chat/send", headers=session_headers,
                      json={"message": "x", "participants": ["no-such-agent"]})
    assert bad.status_code == 422
    agents = client.get("/api/chat/agents", headers=session_headers).json()["agents"]
    assert any(a == {"source": "naver-bird", "name": "네이버버드"} for a in agents)


def test_agent_registry_load_from_pg_rows():
    db = FakeDatabase()
    conn = PgConn("postgresql://fake/db", connector=fake_connector(db))
    for stmt in iter_statements(SCHEMA_SQL):
        conn.execute(stmt)
    assert main.AgentRegistry.load(conn) is None
    conn.execute(
        "INSERT INTO agents (source, display_name, mention_aliases, sort_order) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (source) DO NOTHING",
        ("muse", "뮤즈", ["뮤즈", "muse"], 10),
    )
    conn.execute(
        "INSERT INTO agents (source, display_name, mention_aliases, sort_order) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (source) DO NOTHING",
        ("naver-bird", "버드", ["버드", "naver-bird"], 100),
    )
    loaded = main.AgentRegistry.load(conn)
    assert set(loaded.sources()) == {"muse", "naver-bird"}
    assert loaded.sources()[0] == "muse"
    assert loaded.find_mentions("@naver-bird @뮤즈") == ["muse", "naver-bird"]
    assert loaded.name("naver-bird") == "버드"


# ---------------------------------------------------------------- 정규화 Postgres 저장

def _new_pg(db):
    return PgStore("postgresql://fake/db", connector=fake_connector(db))


def test_pgstore_merge_and_replace():
    db = FakeDatabase()
    store = _new_pg(db)
    first = empty_state()
    first["items"] = [_item("a", "A", 1)]
    first["next_seq"] = 2
    ensure_state(first)
    store.merge_state(first)

    incoming = empty_state()
    incoming["items"] = [_item("b", "B", 5)]
    incoming["next_seq"] = 6
    ensure_state(incoming)
    store2 = _new_pg(db)
    store2.merge_state(incoming)

    reloaded = _new_pg(db)
    assert sorted(i["message"] for i in reloaded.state["items"]) == ["A", "B"]
    assert reloaded.state["next_seq"] == 6

    replacement = empty_state()
    replacement["items"] = [_item("c", "C", 1)]
    replacement["next_seq"] = 2
    ensure_state(replacement)
    store3 = _new_pg(db)
    store3.replace_all(replacement)
    final = _new_pg(db)
    assert [i["message"] for i in final.state["items"]] == ["C"]
    assert final.state["next_seq"] == 2


def test_pgstore_views_and_schema_objects_exist_in_ddl():
    assert "CREATE OR REPLACE VIEW v_meeting_claims" in SCHEMA_SQL
    assert "CREATE OR REPLACE VIEW v_conclusions" in SCHEMA_SQL
    for table in ("items", "meetings", "agendas", "room_meta", "agents",
                  "agent_tokens", "attachments", "schema_migrations"):
        assert f"CREATE TABLE IF NOT EXISTS {table} (" in SCHEMA_SQL


# ---------------------------------------------------------------- 이관 스크립트

def test_migrate_dry_run_and_merge(tmp_path, monkeypatch, capsys):
    import migrate_file_to_pg as mig

    state = {"items": [_item("i1", "A", 1)], "meetings": {}, "agendas": [],
             "next_seq": 2, "cleared_before_seq": 0, "cleared_at": None,
             "guide_downloads": {"total": 1, "days": {"2026-12-30": 1}}}
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    attachments = {"att1": {"id": "att1", "filename": "a.png",
                            "content_type": "image/png", "size": 4,
                            "data": base64.b64encode(b"\x89PNG").decode(),
                            "uploaded_by": "web",
                            "created_at": "2026-12-30T00:00:00+00:00"}}
    (tmp_path / "attachments.json").write_text(json.dumps(attachments),
                                               encoding="utf-8")

    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert mig.main(["--state", str(state_path), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "items: 1건" in out and "dry-run" in out

    loaded = mig.load_state_file(str(state_path))
    assert loaded["items"][0]["message"] == "A"
    db = FakeDatabase()
    store = _new_pg(db)
    store.merge_state(loaded)
    assert mig.import_attachments(store, attachments) == 1
    assert db.table("attachments")["att1"]["filename"] == "a.png"
    assert db.table("attachments")["att1"]["data"] == b"\x89PNG"
    reloaded = _new_pg(db)
    assert reloaded.state["items"][0]["id"] == "i1"
    assert reloaded.state["guide_downloads"]["total"] == 1
