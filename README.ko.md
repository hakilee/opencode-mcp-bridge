# opencode-mcp-bridge

[English](README.md) | [한국어](README.ko.md)

[opencode](https://opencode.ai) HTTP 서버로 LLM 에이전트의 도구 호출을
프록시하는 **MCP stdio 서버**입니다. MCP를 지원하는 호스트(Claude
Desktop, Claude Code, Hermes Agent, Cursor 등)에서 opencode에게
코딩 작업을 위임할 수 있습니다.

- **단일 파일**, Python 표준 라이브러리만 사용 — `pip install`도, virtualenv도
  필요 없습니다
- HTTP로 접근 가능한 모든 opencode 서버와 동작
- 세 가지 도구: `opencode_run`, `opencode_list_agents`, `opencode_list_providers`
- opencode SSE 이벤트를 MCP `notifications/progress`로 포워딩, `notifications/cancelled` 처리

## 왜 필요한가요

opencode는 코딩 에이전트 HTTP API(`POST /session`, `POST /session/{id}/message`,
`GET /agent`, `GET /provider`, SSE `GET /event`)를 노출하지만, 대부분의 MCP
지원 에이전트에는 이를 위한 내장 클라이언트가 없습니다. 이 브리지가 양쪽을
연결합니다.

```
MCP 호스트 (Hermes Agent / Claude Desktop / …)
        │  stdio 위의 JSON-RPC (MCP)
        │  ▲ notifications/progress, notifications/cancelled
        ▼
opencode_mcp_bridge.py
        │  HTTP (POST /session, POST /session/{id}/message)
        │  SSE  (GET /event)
        ▼
opencode 서버 (예: `opencode serve` on :4096)
```

## 설치

MCP 호스트가 실행되는 호스트의 적당한 위치에 스크립트를 다운로드합니다.

```bash
curl -fsSLO https://raw.githubusercontent.com/happy-haki/opencode-mcp-bridge/main/opencode_mcp_bridge.py
chmod +x opencode_mcp_bridge.py
```

요구 사항:

- Python 3.9+
- 접근 가능한 opencode HTTP 서버 (`opencode serve --port 4096`로 띄워 보세요)

## 설정

`OPENCODE_API_URL`에 opencode 서버의 베이스 URL을 지정합니다. 값이 없으면
브리지는 `OPENCODE_BASE_URL`, 그다음 `http://localhost:4096` 순으로
폴백합니다.

```bash
export OPENCODE_API_URL=http://localhost:4096
```

## MCP 호스트에 등록하기

### Hermes Agent

`~/.hermes/config.yaml`에 다음과 같이 추가합니다.

```yaml
mcp_servers:
  opencode_bridge:
    command: python3
    args:
      - /absolute/path/to/opencode_mcp_bridge.py
    env:
      OPENCODE_API_URL: ${OPENCODE_API_URL}
    enabled: true
    connect_timeout: 15
    timeout: 600
```

[`examples/hermes-agent.config.yaml`](examples/hermes-agent.config.yaml) 참고.

### Claude Desktop

macOS에서는 `~/Library/Application Support/Claude/claude_desktop_config.json`,
Windows에서는 `%APPDATA%\Claude\claude_desktop_config.json`에 설정합니다.

```json
{
  "mcpServers": {
    "opencode": {
      "command": "python3",
      "args": ["/absolute/path/to/opencode_mcp_bridge.py"],
      "env": {
        "OPENCODE_API_URL": "http://localhost:4096"
      }
    }
  }
}
```

[`examples/claude_desktop_config.json`](examples/claude_desktop_config.json) 참고.

### Claude Code

```bash
claude mcp add opencode \
  --env OPENCODE_API_URL=http://localhost:4096 \
  -- python3 /absolute/path/to/opencode_mcp_bridge.py
```

## 도구

### `opencode_run`

코딩 작업을 opencode에 위임합니다. 세션을 새로 만들거나 기존 세션을
재사용해서 작업을 메시지로 보내고 어시스턴트의 응답을 반환합니다. MCP
진행 알림과 클라이언트 취소를 지원합니다.

| 필드              | 타입   | 필수 | 설명                                                  |
|-------------------|--------|------|-------------------------------------------------------|
| `task`            | string | 예   | 코딩 작업 지시문.                                     |
| `session_id`      | string | 아니오 | 기존 opencode 세션을 재사용합니다.                   |
| `cwd`             | string | 아니오 | 새 세션의 작업 디렉터리 (opencode 측 경로).          |
| `agent`           | string | 아니오 | opencode 에이전트 이름 (예: `build`, `plan`).        |
| `providerID`      | string | 아니오 | LLM 프로바이더 id (예: `openai`, `minimax-coding-plan`). |
| `modelID`         | string | 아니오 | 모델 id.                                              |
| `timeout_seconds` | number | 아니오 | 메시지당 타임아웃 (기본값 600초).                    |

어시스턴트의 텍스트와 함께 작은 헤더(세션 id, 에이전트, 모델)를 반환합니다.
opencode 측 오류(인증 실패, 레이트 리밋 등)가 발생하면 `isError: true`로
표시하고 오류 메시지를 포함합니다.

### `opencode_list_agents`

`GET /agent` — opencode가 노출하는 에이전트(이름 + 권한)를 반환합니다.

### `opencode_list_providers`

`GET /provider` — 프로바이더와 모델 목록을 반환합니다.

## 진행 알림과 취소

MCP 호스트가 `opencode_run`의 `tools/call`에 `params._meta.progressToken`을
함께 보내면, 브리지는 해당 세션의 SSE `/event` 스트림을 구독해 필터링된
이벤트를 `notifications/progress`로 포워딩합니다. 호스트가 과부하되지 않도록
의미 있는 이벤트(`session.status`, `session.error`, `session.idle`,
`session.diff`, 그리고 도구 호출 같은 비 텍스트 `message.part.updated`)만
노출하고, 토큰 단위 텍스트 스트림과 반복되는 `session.updated`는 버립니다.

원래 `requestId`를 담아 `notifications/cancelled`를 보내면 진행 중인 호출의
취소 플래그가 켜지고, SSE 리스너가 멈추며, opencode에 best-effort로
`POST /session/{id}/abort`가 전달됩니다. 취소된 `tools/call`은 `isError: true`로
응답합니다.

## 주의사항

- **이 브리지는 단순한 전송 계층입니다.** LLM 자격 증명은 opencode 쪽에서
  (`opencode auth login`, 환경 변수, 자체 설정 등으로) 직접 준비해야
  합니다. opencode가 401/403을 반환하면 그대로 MCP `isError`로 노출됩니다.
- **응답은 블로킹입니다.** `tools/call`은 opencode의
  `POST /session/{id}/message`가 끝날 때까지 응답을 돌려주지 않습니다. 실시간
  진행 상황은 `notifications/progress`로 전달되며, 어시스턴트의 전체 텍스트는
  마지막 `tools/call` 응답에만 담깁니다(MCP 결과를 스트림으로 흘리지 않음).
- **신뢰 경계.** opencode 측 에이전트는 자신의 `cwd` 안에서 셸 명령을
  실행하고 파일을 수정할 수 있습니다. 위임할 권한 범위에 맞게 opencode
  서버의 권한과 에이전트 설정을 확인하세요.

## 라이선스

MIT — [LICENSE](LICENSE) 참고.
