"""Claude Code Routines(/fire) 웹훅 테스트.

검증 범위:
- 환경변수 미설정/부분 설정/off → 완전 비활성(외부 호출 0, 기존 동작 그대로)
- mention 모드: 자유 토론 무지목 브로드캐스트 미발송, @클로드/@claude 지목·1:1·순서제 발송
- all 모드: 모든 claude pending 발송
- 같은 item id 1회만, 쿨다운(초단기 폭주) 방지, 클로드 자신의 발언으로는 미발송(자기 루프 방지)
- 네트워크 오류·429·5xx에도 메인 API는 200, 로그에 토큰·비밀값 미노출
- /healthz claude_webhook 필드(enabled|disabled)와 기존 필드 호환
"""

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

import claude_webhook  # noqa: E402
import httpx  # noqa: E402
import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
API = {"X-API-Key": "test-shared-key"}

FIRE_URL = "https://api.example.test/v1/routines/rtn_test/fire"
FIRE_TOKEN = "sk-ant-oat01-test-token-not-a-real-secret"
ENV_KEYS = ("CLAUDE_ROUTINE_FIRE_URL", "CLAUDE_ROUTINE_FIRE_TOKEN",
            "CLAUDE_WEBHOOK_MODE", "CLAUDE_WEBHOOK_COOLDOWN_SEC")


class FakeResponse:
    def __init__(self, status_code=200, text='{"ok": true}'):
        self.status_code = status_code
        self.text = text


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    main.store.state = {"items": [], "meetings": {}}
    main.store.save()
    main._agent_message_rate.clear()
    claude_webhook.reset_state()
    for name in ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    yield
    claude_webhook.wait_for_pending_sends(2.0)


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
def fire_calls(monkeypatch):
    """httpx.post를 가짜로 바꿔 발송 요청을 기록한다. 기본 응답 200."""
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
        calls.append({"url": url, "headers": dict(headers or {}),
                      "json": json, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setattr(claude_webhook.httpx, "post", fake_post)
    return calls


def enable(monkeypatch, cooldown="0"):
    monkeypatch.setenv("CLAUDE_ROUTINE_FIRE_URL", FIRE_URL)
    monkeypatch.setenv("CLAUDE_ROUTINE_FIRE_TOKEN", FIRE_TOKEN)
    monkeypatch.setenv("CLAUDE_WEBHOOK_COOLDOWN_SEC", cooldown)


def send(headers, **kwargs):
    payload = {"message": "테스트 주제"}
    payload.update(kwargs)
    resp = client.post("/api/chat/send", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def pending(source="claude"):
    resp = client.get(f"/api/chat/pending?source={source}", headers=API)
    assert resp.status_code == 200
    return resp.json()["items"]


def reply(item_id, text="의견입니다", consensus=False):
    resp = client.post("/api/chat/reply",
                       json={"id": item_id, "reply": text,
                             "consensus": consensus}, headers=API)
    assert resp.status_code == 200, resp.text
    return resp.json()


def claim(meeting_id, source):
    resp = client.post("/api/chat/claim",
                       json={"meeting_id": meeting_id, "source": source},
                       headers=API)
    assert resp.status_code == 200, resp.text
    return resp.json()


def calls_after_wait(calls):
    claude_webhook.wait_for_pending_sends(2.0)
    return calls


# ---------------------------------------------------------------- 비활성(하위 호환)

def test_disabled_when_env_missing(session_headers, fire_calls):
    send(session_headers, participants=["muse", "claude"], message="@클로드 의견 주세요")
    assert calls_after_wait(fire_calls) == []
    assert pending("claude"), "pending은 평소처럼 만들어져야 한다"
    assert client.get("/healthz").json()["claude_webhook"] == "disabled"


def test_disabled_when_url_or_token_missing(session_headers, fire_calls, monkeypatch):
    monkeypatch.setenv("CLAUDE_ROUTINE_FIRE_URL", FIRE_URL)  # 토큰 없음
    send(session_headers, target="claude", message="@클로드 확인")
    assert calls_after_wait(fire_calls) == []
    assert client.get("/healthz").json()["claude_webhook"] == "disabled"

    monkeypatch.delenv("CLAUDE_ROUTINE_FIRE_URL")
    monkeypatch.setenv("CLAUDE_ROUTINE_FIRE_TOKEN", FIRE_TOKEN)  # URL 없음
    send(session_headers, target="claude", message="@클로드 확인")
    assert calls_after_wait(fire_calls) == []
    assert client.get("/healthz").json()["claude_webhook"] == "disabled"


def test_off_mode_disables_even_when_configured(session_headers, fire_calls, monkeypatch):
    enable(monkeypatch)
    monkeypatch.setenv("CLAUDE_WEBHOOK_MODE", "off")
    send(session_headers, target="claude", message="@클로드 확인")
    assert calls_after_wait(fire_calls) == []
    assert client.get("/healthz").json()["claude_webhook"] == "disabled"


# ---------------------------------------------------------------- mention 모드(기본)

def test_mention_mode_fires_on_direct_mention_korean(session_headers, fire_calls,
                                                     monkeypatch):
    # 자유 토론 + @클로드 지목 → 발송 1회, 형식 검증
    enable(monkeypatch)
    send(session_headers, participants=["muse", "claude"],
         message="@클로드 이 안건 검토해 주세요")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    call = fire_calls[0]
    assert call["url"] == FIRE_URL
    assert call["headers"]["Authorization"] == f"Bearer {FIRE_TOKEN}"
    assert call["headers"]["anthropic-version"] == "2026-10-21"
    assert call["headers"]["anthropic-beta"] == "experimental-cc-routine-2026-04-01"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["timeout"] == claude_webhook.FIRE_TIMEOUT_SEC
    assert set(call["json"].keys()) == {"text"}

    text = call["json"]["text"]
    item_id = pending("claude")[0]["id"]
    assert item_id in text
    assert "/api/chat/pending?source=claude" in text
    assert "mode: free" in text
    assert "trigger: mention" in text
    assert len(text) <= 65536
    # 비밀값·키는 본문에 절대 싣지 않는다
    assert FIRE_TOKEN not in text
    assert "test-shared-key" not in text
    assert client.get("/healthz").json()["claude_webhook"] == "enabled"


def test_mention_mode_fires_on_direct_mention_english(session_headers, fire_calls,
                                                      monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["muse", "claude"],
         message="@claude please review")
    assert len(calls_after_wait(fire_calls)) == 1


def test_mention_mode_silent_on_free_broadcast_without_mention(session_headers,
                                                               fire_calls,
                                                               monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["muse", "pickle", "claude"],
         message="자유롭게 토론해 주세요")
    assert calls_after_wait(fire_calls) == []
    assert len(pending("claude")) == 1  # 대기는 쌓이지만 웹훅은 깨우지 않는다


def test_mention_mode_fires_for_one_to_one_claude(session_headers, fire_calls,
                                                  monkeypatch):
    enable(monkeypatch)
    send(session_headers, target="claude", message="이 문서 검토해 주세요")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    assert "trigger: direct" in fire_calls[0]["json"]["text"]


def test_mention_mode_ignores_other_agent_only_meeting(session_headers, fire_calls,
                                                       monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["muse", "pickle"],
         message="뮤즈 피클끼리 토론")
    assert calls_after_wait(fire_calls) == []


def test_mention_mode_fires_in_round_mode_next_turn(session_headers, fire_calls,
                                                    monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["muse", "claude"], mode="round",
         meeting_turns=2, message="순서제 회의 주제")
    # 1턴은 뮤즈 차례 → 클로드 몫 pending이 없으니 발송 없음
    assert calls_after_wait(fire_calls) == []
    muse_item = pending("muse")[0]
    reply(muse_item["id"], text="뮤즈 첫 의견입니다")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    text = fire_calls[0]["json"]["text"]
    assert "mode: round" in text
    assert "trigger: round" in text
    assert pending("claude")[0]["id"] in text


def test_mention_mode_fires_in_round_mode_first_turn(session_headers, fire_calls,
                                                     monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["claude", "muse"], mode="round",
         meeting_turns=2, message="순서제 회의 주제")
    assert len(calls_after_wait(fire_calls)) == 1


def test_mention_is_met_again_on_existing_pending_interjection(session_headers,
                                                               fire_calls,
                                                               monkeypatch):
    # 무지목 브로드캐스트로 쌓인 claude pending에 나중에 @클로드 지목이 붙으면 1회 발송
    enable(monkeypatch)
    first = send(session_headers, participants=["muse", "claude"],
                 message="자유 토론 주제")
    assert calls_after_wait(fire_calls) == []
    send(session_headers, meeting_id=first["meeting_id"],
         message="@클로드 아직 안 읽었지? 의견 줘")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    assert pending("claude")[0]["id"] in fire_calls[0]["json"]["text"]


def test_mention_mode_ignores_peer_agent_mention_in_free_talk(session_headers,
                                                              fire_calls,
                                                              monkeypatch):
    # 자유 토론에서 다른 비서가 @클로드로 호명한 것만으로는 깨우지 않는다(한도 절약).
    enable(monkeypatch)
    first = send(session_headers, participants=["muse", "claude"],
                 message="자유 토론 주제")
    assert calls_after_wait(fire_calls) == []
    claim(first["meeting_id"], "muse")
    muse_item = pending("muse")[0]
    reply(muse_item["id"], text="@클로드 네 의견도 보태 줘")
    calls_after_wait(fire_calls)
    assert fire_calls == []
    assert pending("claude")[0]["mentioned"] == ["claude"]
    # 그 뒤 대표님이 직접 @클로드로 지목하면 그때 1회 발송
    send(session_headers, meeting_id=first["meeting_id"],
         message="@클로드 대답해 주세요")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1


# ---------------------------------------------------------------- all 모드

def test_all_mode_fires_on_free_broadcast(session_headers, fire_calls, monkeypatch):
    enable(monkeypatch)
    monkeypatch.setenv("CLAUDE_WEBHOOK_MODE", "all")
    send(session_headers, participants=["muse", "claude"],
         message="무지목 자유 토론")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    assert "trigger: all" in fire_calls[0]["json"]["text"]
    assert client.get("/healthz").json()["claude_webhook"] == "enabled"


# ---------------------------------------------------------------- 중복·쿨다운·자기 루프

def test_same_item_id_is_not_fired_twice(session_headers, fire_calls, monkeypatch):
    enable(monkeypatch)
    first = send(session_headers, participants=["muse", "claude"],
                 message="@클로드 검토해 주세요")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    # 같은 회의에서 같은 pending(같은 item id)에 다시 지목해도 재발송하지 않는다
    send(session_headers, meeting_id=first["meeting_id"], message="@클로드 다시 확인")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    assert len(pending("claude")) == 1


def test_cooldown_suppresses_rapid_second_item(session_headers, fire_calls,
                                               monkeypatch):
    enable(monkeypatch, cooldown="20")
    send(session_headers, target="claude", message="첫 번째 질문")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    send(session_headers, target="claude", message="두 번째 질문(곧바로)")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1, "쿨다운 안의 추가 발송은 접는다"


def test_zero_cooldown_fires_for_new_item_id(session_headers, fire_calls,
                                             monkeypatch):
    enable(monkeypatch, cooldown="0")
    send(session_headers, target="claude", message="첫 번째 질문")
    send(session_headers, target="claude", message="두 번째 질문")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 2
    ids = {c["json"]["text"].split("item_id: ")[1].split("\n")[0]
           for c in fire_calls}
    assert len(ids) == 2


def test_claude_own_reply_never_triggers_itself_free_1to1(session_headers,
                                                          fire_calls,
                                                          monkeypatch):
    enable(monkeypatch)
    send(session_headers, target="claude", message="질문입니다")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1

    first_id = pending("claude")[0]["id"]
    reply(first_id, text="클로드의 답변입니다")
    calls_after_wait(fire_calls)
    # 1:1 자유 토론은 클로드에게 다음 pending이 또 생기지만, 자기 발언으로는 깨우지 않는다
    ids = [i["id"] for i in pending("claude")]
    assert ids and ids != [first_id]
    assert len(fire_calls) == 1


def test_claude_own_reply_never_triggers_itself_round_solo(session_headers,
                                                           fire_calls,
                                                           monkeypatch):
    enable(monkeypatch)
    send(session_headers, participants=["claude"], mode="round",
         meeting_turns=3, message="순서제 단독 주제")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1
    reply(pending("claude")[0]["id"], text="클로드 첫 턴")
    calls_after_wait(fire_calls)
    assert len(fire_calls) == 1, "다음 턴도 클로드지만 자기 루프는 깨우지 않는다"
    assert pending("claude"), "다음 턴 pending 자체는 정상 생성"


# ---------------------------------------------------------------- 장애 격리

def test_network_error_keeps_api_ok_and_logs_no_secret(session_headers,
                                                       monkeypatch, capsys):
    enable(monkeypatch)

    def boom(*args, **kwargs):
        raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(claude_webhook.httpx, "post", boom)
    resp = client.post("/api/chat/send",
                       json={"message": "@클로드 확인", "target": "claude"},
                       headers=session_headers)
    assert resp.status_code == 200, resp.text
    claude_webhook.wait_for_pending_sends(2.0)
    out = capsys.readouterr().out
    assert "[claude-webhook] 발송 오류 ConnectTimeout" in out
    assert FIRE_TOKEN not in out
    assert "test-shared-key" not in out
    assert "api.example.test" not in out


@pytest.mark.parametrize("status", [429, 500, 503])
def test_http_error_status_keeps_api_ok_and_masks_body(session_headers,
                                                       monkeypatch, capsys,
                                                       status):
    enable(monkeypatch)
    secretish_body = '{"error": "rate limited for sk-ant-oat01-leaked"}'

    def fake_post(*args, **kwargs):
        return FakeResponse(status_code=status, text=secretish_body)

    monkeypatch.setattr(claude_webhook.httpx, "post", fake_post)
    resp = client.post("/api/chat/send",
                       json={"message": "@클로드 확인", "target": "claude"},
                       headers=session_headers)
    assert resp.status_code == 200, resp.text
    claude_webhook.wait_for_pending_sends(2.0)
    out = capsys.readouterr().out
    assert f"[claude-webhook] 발송 실패 status={status}" in out
    assert "leaked" not in out
    assert FIRE_TOKEN not in out


# ---------------------------------------------------------------- healthz

def test_healthz_keeps_existing_fields_and_adds_claude_webhook(monkeypatch):
    body = client.get("/healthz").json()
    assert body["ok"] is True
    assert body["storage"] == "file"
    assert body["auth_mode"] == "shared"
    assert "version" in body and "agents" in body
    assert body["claude_webhook"] == "disabled"
    enable(monkeypatch)
    assert client.get("/healthz").json()["claude_webhook"] == "enabled"
