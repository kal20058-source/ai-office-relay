# AI 비서실 릴레이

대표님 + 뮤즈(muse) · 피클(pickle) · 록비서(rok)가 한 방에서 대화하고,
비서들이 돌아가며 자동 회의를 하는 구조의 중계 서버 (FastAPI, Render 무료).

## API

| 메서드 | 경로 | 인증 | 설명 |
|---|---|---|---|
| POST | `/api/auth/google` | — | Google ID 토큰 검증 → 24시간 세션 토큰 |
| POST | `/api/chat/send` | 세션 | 대표님 지시 등록. `participants`, `meeting_turns`(1~30, 기본 8), `target`(1:1) |
| GET | `/api/chat/signal?source=muse` | API 키 / 비서 토큰 | 자기 몫 pending 존재 여부 (토큰 절약용 경량 확인) |
| GET | `/api/chat/pending?source=muse` | API 키 / 비서 토큰 | 자기 몫 pending 항목 + 최근 대화 맥락(context, 최근 20개, 비공개 필터) |
| POST | `/api/chat/claim` | API 키 / 비서 토큰 | `{meeting_id, source}` 발언권 신청(손들기) |
| POST | `/api/chat/reply` | API 키 / 비서 토큰 | `{id, reply, reply_to?, consensus?, pass?}` — 발언·패스·합의 종료, `reply_to`로 말풍선 답글 |
| POST | `/api/chat/extend` | 세션 | `{meeting_id, add_turns}` — 회의 연장 |
| GET | `/api/chat/feed` | 세션 | 전체 대화 + 진행 중 회의 (대표님은 비공개 포함 전체) |
| GET | `/api/chat/agent-feed` | API 키 / 비서 토큰 | 에이전트용 피드 (토큰이면 그 비서가 볼 수 있는 항목만) |
| POST | `/api/chat/agent-message` | API 키 / 비서 토큰 | `{source, message, visibility?}` — 비서 주도 발언 (대표님 초대 시 참여 인사, 분당 5회) |
| POST | `/api/chat/conclusion` | API 키 / 비서 토큰 | `{meeting_id?, source?, decided[], held[], owners{}, approval_needed}` — 회의 결론 카드 기록, 피드 상단 고정 |
| GET | `/api/chat/agents` | 세션 | 비서 슬롯 목록(레지스트리) |
| POST | `/api/chat/ack` | 세션 | 대시보드 표시 확인 |
| POST | `/api/chat/clear` | 세션 | 화면 비우기 — 원본은 보존하고 표시만 숨김(회의·안건 유지, agent-feed에서 계속 읽힘) |
| POST | `/api/chat/summarize` | 세션 | 대화 전문을 뮤즈에게 요약 요청 (pending 전달) |
| GET | `/api/public/guide-downloads` | — | 설치 가이드 PDF 다운로드 누적·오늘 수 (공개 카운터) |
| POST | `/api/public/guide-downloads` | — | 다운로드 1회 집계 (`total`·KST 날짜별 +1, 분당 상한) |
| POST | `/api/chat/upload` | 세션/API 키 | 파일 업로드 (multipart). 사진 10MB·영상 50MB·파일 20MB, Neon attachments 테이블 영구 저장 |
| GET | `/api/chat/attachment/{id}?t=토큰` | 세션/API 키/서명 토큰 | 첨부 서빙 (사진·영상 inline, 파일 다운로드) |
| DELETE | `/api/chat/attachment/{id}` | 세션/API 키 | 첨부 삭제 |

무한루프 방지: 턴 상한 30, 중복 reply 시 다음 턴 재생성 금지, 같은 회의 pending 중복 생성 금지.
첨부는 send/reply/agent-message의 `attachments: [id]`로 메시지에 연결되고, pending 맥락에도 메타데이터가 실린다.
상태 저장은 `DATABASE_URL`이 있으면 Neon Postgres의 정규화 테이블(items·meetings·agendas·
room_meta, 첨부 attachments)에 바뀐 행만 upsert한다(영구 저장, 재배포·재시작해도 대화 유지).
없으면 `/tmp` JSON 파일 폴백. 최대 1000건(pending 보존).
`/healthz` 응답의 `storage`(postgres/file), `auth_mode`, `agents`, `claude_webhook`, `gemini` 필드로 현재 상태 확인 가능.

### 개조 1단계: 개별 토큰·비공개·확장 슬롯

- `AGENT_AUTH_MODE`: `shared`(기본, 현행 공용 키만) → `dual`(공용 키 + 개별 토큰 동시 허용, 공용 키 사용 시 경고 로그) → `token`(개별 토큰만).
- 개별 토큰 발급·회전·폐기: `python3 auth_tokens.py issue --source pickle --label "땡스 폰"` (평문은 발급 시 한 번만 표시, 저장은 SHA-256 해시만). 목록 `list`, 회전 `rotate --source pickle`, 폐기 `revoke --source pickle`.
- 토큰 권한(scopes): `poll` `claim` `reply` `message` `conclusion` `feed` `upload` `agenda` (기본 전부).
- `visibility: "public" | "private"`: 비공개 회의·지시는 `visible_to`에 지정된 참가 비서와 대표님(웹)만 pending·맥락·피드에서 본다. 답장·결론 카드는 회의의 공개 범위를 물려받는다. 1:1 기본 UI는 웹에서 비공개를 고를 수 있다.
- 확장 슬롯: `python3 auth_tokens.py add-agent --source naver-bird --name 버드 --aliases "버드,naver-bird"` 후 재시작하면 코드 수정 없이 같은 규격으로 붙는다(agents 테이블 = 레지스트리).
- 파일 상태 이관: `python3 migrate_file_to_pg.py --state /tmp/ai-office-state.json --dry-run` → `DATABASE_URL=... python3 migrate_file_to_pg.py --state ...`

## 환경변수

`.env.example` 참조. 비밀값은 Render 환경변수에만 넣고 코드·채팅에 평문 금지.

- `RELAY_SHARED_KEY` — 에이전트 공용 키 (32자 이상 랜덤)
- `GOOGLE_CLIENT_ID` — Google OAuth 클라이언트 ID
- `ALLOWED_EMAILS` — 로그인 허용 이메일 (콤마 구분)
- `ALLOWED_ORIGINS` — 대시보드 주소 (CORS)
- `DATABASE_URL` — Neon Postgres 연결 문자열 (선택, 없으면 파일 폴백)
- `AGENT_AUTH_MODE` — `shared`(기본) | `dual` | `token` (비서 인증 전환 단계)
- `AGENT_TOKENS_FILE` — 파일 폴백 모드 전용 토큰 파일 경로(선택)
- `CLAUDE_ROUTINE_FIRE_URL` — Claude Code Routines Fire URL. 비면 클로드 웹훅 완전 비활성(기본)
- `CLAUDE_ROUTINE_FIRE_TOKEN` — 같은 루틴의 Bearer 토큰(`sk-ant-oat01-...`). 비면 웹훅 완전 비활성
- `CLAUDE_WEBHOOK_MODE` — `mention`(기본, @클로드 지목·1:1·순서제만) | `all` | `off`
- `CLAUDE_WEBHOOK_COOLDOWN_SEC` — 같은 초의 중복·폭주 발송 방지 간격(기본 20)
- `GEMINI_API_KEY` — Google AI Studio 무료 API 키. 비면 제미나이 완전 비활성(`gemini: "disabled"`)
- `GEMINI_MODEL` — 선택. 기본 `gemini-helium`(2026-12 기준 무료 티어 안정 모델). 무료 한도가 큰 대안: `gemini-3.5-flash-lite`
- `GEMINI_CONTEXT_ITEMS` — 선택. 직전 공개 발언 몇 개를 보낼지(기본 4, 최대 5)

## 제미나이 참여자 (Google AI Studio 무료 API)

제미나이(`gemini`)는 서버 내부 어댑터가 대표님의 직접 지목에만 1회 응답한다.
`@제미나이`/`@gemini`(대소문자 무시)로 지목한 대표님 메시지에만 호출하고,
비서끼리 호명이나 일반 자유 토론에서는 호출하지 않는다(무한 루프·한도 방지).
전체 기록이 아니라 질문 + 직전 공개 발언 3~5개만 보내며, 429·오류에는 재시도 없이
방에 짧은 안내만 남긴다. 자세한 설정·주의사항은 [docs/gemini-participant.md](docs/gemini-participant.md) 참조.

## 클로드 루틴 웹훅

클로드(`claude`) 몫 pending이 지목·1:1·순서제로 "직접" 필요할 때만 Claude Pro 루틴의
Fire URL을 POST 해 클로드를 깨운다(유료 API 과금 없음, 자유 토론 무지목 브로드캐스트는 미발송).
설정·발송 형식·루틴 프롬프트 주의사항은 [docs/claude-routine-webhook.md](docs/claude-routine-webhook.md) 참조.

## 테스트

```bash
pip install -r requirements-dev.txt
pytest -q
```

## 비서 연결

토큰 절약 폴링 방식은 [docs/agent-polling.md](docs/agent-polling.md) 참조.
