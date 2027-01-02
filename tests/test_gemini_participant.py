"""제미나이(Google AI Studio 무료 API) 참여자 어댑터 테스트.

검증 범위:
- 키 미설정 시 완전 비활성(외부 호출 0, 기존 동작·healthz 호환)
- 대표님(source=web)의 @제미나이/@gemini 직접 지목에만 1회 응답
- 비서 발언·무지목 자유 토론·일반 메시지에서는 호출하지 않음(무한 루프 방지)
- 질문 + 직전 공개 발언 3~5개만 전달(비공개·오래된 발언 제외), 시스템 프롬프트 확인
- 429·5xx·네트워크 오류 시 재시도 없이 짧은 안내만 남김, 키·비밀값 로그/응답 미노출
- /healthz에 gemini: enabled|disabled와 기존 필드 유지
"""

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

import gemini_adapter  # noqa: E402
import httpx  # noqa: E402
import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
API = {"X-API-Key": "test-shared-key"}
GEMINI_KEY = "AIza-test-key-not-a-real-secret"
ENV_KEYS = ("GEMINI_API_KEY", "GEMINI_MODEL", "GEMINI_CONTEXT_ITEMS",
            "GEMINI_TIMEOUT_SEC",
            "CLAUDE_ROUTINE_FIRE_URL", "CLAUDE_ROUTINE_FIRE_TOKEN")


def ok_body(text="제미나이 답변입니다."):
    return json.dumps({
        "candidates": [{
            "content": {
                "parts": [
                    {"thought": True, "text": "내부 생각(응답에 넣으면 안 됨)"},
                    {"text": text},
                ]
            }
        }]
    }, ensure_ascii=False)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    main.store.state = {"items": [], "meetings": {}}
    main.store.save()
    main._agent_message_rate.clear()
    gemini_adapter.reset_state()
    for name in ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    yield
    gemini_adapter.wait_for_pending_tasks(3.0)


@pytest.fixture()
def session_headers(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {"aud": "test-client-id", "email": "boss@example.com",
                "email_verified": "true"}

    monkeypatch.setattr(main, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['session_token']}"}


@pytest.fixture()
def gemini_calls(monkeypatch):
    """_post_generate를 가짜로 바꿔 호출을 기록한다. 기본 200 성공."""
    calls = []

    def fake_post(url, key, payload):
        calls.append({"url": url, "key": key, "payload": payload})
        return 200, ok_body()

    monkeypatch.setattr(gemini_adapter, "_post_generate", fake_post)
    return calls


def enable(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_KEY)


def send(headers, **kwargs):
    payload = {"message": "테스트 주제"}
    payload.update(kwargs)
    resp = client.post("/api/chat/send", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def pending(source="gemini"):
    resp = client.get(f"/api/chat/pending?source={source}", headers=API)
    assert resp.status_code == 200
    return resp.json()["items"]


def feed(headers):
    resp = client.get("/api/chat/feed", headers=headers)
    assert resp.status_code == 200
    return resp.json()


def wait():
    gemini_adapter.wait_for_pending_tasks(3.0)


def prompt_of(call):
    return call["payload"]["contents"][0]["parts"][0]["text"]


# ---------------------------------------------------------------- 비활성

def test_disabled_when_key_missing_no_call_and_existing_flow_kept(
        session_headers, gemini_calls):
    send(session_headers, participants=["muse", "gemini"],
         message="@제미나이 오늘 날씨 어때?")
    wait()
    assert gemini_calls == [], "키가 없으면 외부 호출이 없어야 한다"
    # 기존처럼 gemini 몫 pending은 그대로 만들어져 있다(기존 동작 유지)
    assert len(pending("gemini")) == 1
    items = feed(session_headers)["items"]
    assert not [i for i in items if i["source"] == "gemini" and i.get("reply")]
    assert client.get("/healthz").json()["gemini"] == "disabled"


def test_empty_key_string_is_disabled(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "   ")
    assert gemini_adapter.is_active() is False
    assert client.get("/healthz").json()["gemini"] == "disabled"


# ---------------------------------------------------------------- 직접 지목 1회 응답

def test_web_mention_responds_once_with_minimal_public_context(
        session_headers, gemini_calls, monkeypatch):
    enable(monkeypatch)
    # 이전 공개 발언 6개 + 비공개 1개를 쌓는다.
    for n in range(1, 7):
        send(session_headers, participants=["muse"], message=f"공개 이전 {n}")
    send(session_headers, participants=["muse"], visibility="private",
         message="비밀 이전 발언")
    assert gemini_calls == []

    send(session_headers, participants=["muse", "gemini"],
         message="@제미나이 이 질문에 답해 주세요")
    wait()

    assert len(gemini_calls) == 1, "직접 지목 시 정확히 1회 호출"
    call = gemini_calls[0]
    assert call["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-helium:generateContent"
    )
    assert call["key"] == GEMINI_KEY
    assert set(call["payload"].keys()) == {
        "system_instruction", "contents", "generation_config"}
    system = call["payload"]["system_instruction"]["parts"][0]["text"]
    assert "한국어" in system and "간결" in system and "민감 정보" in system
    prompt = prompt_of(call)
    assert "@제미나이 이 질문에 답해 주세요" in prompt
    # 최소 맥락: 직전 공개 발언 최대 4개만. 오래된 발언·비공개 발언은 빠진다.
    assert "공개 이전 6" in prompt
    assert "공개 이전 3" in prompt
    assert "공개 이전 2" not in prompt
    assert "공개 이전 1" not in prompt
    assert "비밀 이전 발언" not in prompt
    assert "민감" not in prompt

    # 응답 1회: thought 제외한 답만, gemini pending은 답으로 채워져 done
    items = feed(session_headers)["items"]
    gemini_items = [i for i in items if i["source"] == "gemini"]
    assert len(gemini_items) == 1
    assert gemini_items[0]["status"] == "done"
    assert gemini_items[0]["reply"] == "제미나이 답변입니다."
    assert "내부 생각" not in json.dumps(items, ensure_ascii=False)
    assert pending("gemini") == [], "이 질문으로 생긴 pending은 답으로 정리돼야 한다"
    # 키는 피드·응답 어디에도 없다
    assert GEMINI_KEY not in json.dumps(feed(session_headers), ensure_ascii=False)


def test_interjection_mention_also_responds_once(session_headers, gemini_calls,
                                                   monkeypatch):
    enable(monkeypatch)
    first = send(session_headers, participants=["muse"], message="회의 주제")
    send(session_headers, meeting_id=first["meeting_id"],
         message="@제미나이 이어서 의견 줘")
    wait()
    assert len(gemini_calls) == 1
    items = feed(session_headers)["items"]
    replies = [i for i in items if i["source"] == "gemini" and i.get("reply")]
    assert len(replies) == 1
    assert replies[0]["reply"] == "제미나이 답변입니다."
    assert replies[0]["reply_to"] is not None


def test_english_mention_is_case_insensitive(session_headers, gemini_calls,
                                              monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["gemini"], message="@Gemini hello")
    wait()
    assert len(gemini_calls) == 1


def test_mention_with_korean_particle_matches(session_headers, gemini_calls,
                                               monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["gemini"], message="@제미나이야 답해 줘")
    wait()
    assert len(gemini_calls) == 1


def test_context_limit_env_is_honored(session_headers, gemini_calls, monkeypatch):
    enable(monkeypatch)
    monkeypatch.setenv("GEMINI_CONTEXT_ITEMS", "3")
    for n in range(1, 6):
        send(session_headers, participants=["muse"], message=f"공개 {n}")
    send(session_headers, participants=["gemini"], message="@제미나이 답해 줘")
    wait()
    assert len(gemini_calls) == 1
    prompt = prompt_of(gemini_calls[0])
    assert "공개 5" in prompt and "공개 3" in prompt
    assert "공개 2" not in prompt and "공개 1" not in prompt


def test_private_meeting_reply_keeps_private_visibility(session_headers,
                                                         gemini_calls,
                                                         monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["muse", "gemini"], visibility="private",
         message="@제미나이 비공개 질문")
    wait()
    assert len(gemini_calls) == 1
    items = feed(session_headers)["items"]
    reply = next(i for i in items if i["source"] == "gemini" and i.get("reply"))
    assert reply["visibility"] == "private"
    assert "gemini" in reply["visible_to"]


# ---------------------------------------------------------------- 무시 조건

def test_bot_mention_and_unmentioned_free_talk_do_not_call(
        session_headers, gemini_calls, monkeypatch):
    enable(monkeypatch)
    first = send(session_headers, participants=["muse", "gemini"],
                 message="자유롭게 토론해 주세요")
    wait()
    assert gemini_calls == [], "대표님 무지목 메시지는 호출하지 않는다"

    claim = client.post("/api/chat/claim",
                        json={"meeting_id": first["meeting_id"], "source": "muse"},
                        headers=API)
    assert claim.status_code == 200, claim.text
    muse_item = pending("muse")[0]
    resp = client.post("/api/chat/reply",
                       json={"id": muse_item["id"], "reply": "@제미나이 의견 보태 줘"},
                       headers=API)
    assert resp.status_code == 200, resp.text
    wait()
    assert gemini_calls == [], "비서 발언의 @제미나이 호명으로는 호출하지 않는다"


# ---------------------------------------------------------------- 오류·한도

def test_429_no_retry_and_short_notice(session_headers, monkeypatch, capsys):
    enable(monkeypatch)
    calls = []

    def fake_post(url, key, payload):
        calls.append({"url": url, "key": key, "payload": payload})
        return 429, '{"error": {"message": "quota exceeded for ' + GEMINI_KEY + '"}}'

    monkeypatch.setattr(gemini_adapter, "_post_generate", fake_post)
    send(session_headers, participants=["muse", "gemini"],
         message="@제미나이 한도 시험")
    wait()
    assert len(calls) == 1, "429에도 재시도하지 않는다"
    items = feed(session_headers)["items"]
    notices = [i for i in items if i["source"] == "gemini"]
    assert len(notices) == 1
    assert notices[0]["kind"] == "notice"
    assert "한도" in notices[0]["reply"] and "⚠️" in notices[0]["reply"]
    assert pending("gemini") == []
    out = capsys.readouterr().out
    assert "[gemini] 응답 한도 초과 status=429" in out
    assert GEMINI_KEY not in out
    assert GEMINI_KEY not in json.dumps(items, ensure_ascii=False)


@pytest.mark.parametrize("status", [500, 403])
def test_http_error_no_retry_and_generic_notice(session_headers, monkeypatch,
                                                 capsys, status):
    enable(monkeypatch)
    calls = []

    def fake_post(url, key, payload):
        calls.append({"url": url, "key": key, "payload": payload})
        return status, "error body with " + GEMINI_KEY

    monkeypatch.setattr(gemini_adapter, "_post_generate", fake_post)
    send(session_headers, participants=["gemini"], message="@제미나이 오류 시험")
    wait()
    assert len(calls) == 1
    items = feed(session_headers)["items"]
    notices = [i for i in items if i["source"] == "gemini"]
    assert len(notices) == 1
    assert notices[0]["kind"] == "notice"
    assert "응답을 받지 못했어요" in notices[0]["reply"]
    out = capsys.readouterr().out
    assert f"[gemini] 응답 실패 status={status}" in out
    assert GEMINI_KEY not in out
    assert GEMINI_KEY not in json.dumps(items, ensure_ascii=False)


def test_network_error_no_retry_and_no_secret_in_log(session_headers, monkeypatch,
                                                      capsys):
    enable(monkeypatch)
    calls = []

    def boom(url, key, payload):
        calls.append({"url": url, "key": key, "payload": payload})
        raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(gemini_adapter, "_post_generate", boom)
    send(session_headers, participants=["gemini"], message="@제미나이 연결 시험")
    wait()
    assert len(calls) == 1
    items = feed(session_headers)["items"]
    notice = next(i for i in items if i["source"] == "gemini")
    assert "응답을 받지 못했어요" in notice["reply"]
    out = capsys.readouterr().out
    assert "[gemini] 호출 오류 ConnectTimeout" in out
    assert GEMINI_KEY not in out
    assert "generativelanguage" not in out


# ---------------------------------------------------------------- healthz

def test_healthz_keeps_existing_fields_and_reports_gemini(monkeypatch):
    body = client.get("/healthz").json()
    assert body["ok"] is True
    assert body["storage"] == "file"
    assert body["auth_mode"] == "shared"
    assert "version" in body and "agents" in body
    assert body["claude_webhook"] == "disabled"
    assert body["gemini"] == "disabled"
    enable(monkeypatch)
    resp = client.get("/healthz")
    assert resp.json()["gemini"] == "enabled"
    assert GEMINI_KEY not in resp.text
