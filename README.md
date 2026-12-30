# 게임 일정 MCP

레이드 약속, 이벤트 마감, 점검, 출시일 같은 게임 일정을 AI에게 말로 맡기는 MCP 서버와 웹사이트, 챗봇입니다.

| 폴더 | 하는 일 |
|---|---|
| `mcp_server/` | **도구를 가진 쪽.** 게임 일정을 저장하고 찾는 도구 7개 |
| `mcp_client/` | **도구를 쓰는 쪽.** 서버에 연결해서 AI가 도구를 쓰게 하는 웹사이트와 챗봇 |

```
나 → mcp_client/web.py (또는 chat.py) ⇄ AI (어떤 도구를 쓸지 고름)
            ⇅ MCP
     mcp_server/server.py (도구를 실행함) → schedule.db
```

## 도구

| 도구 | 하는 일 | 이렇게 말하면 |
|---|---|---|
| `add_schedule` | 일정 추가 (하루만, 매일, 매주) | "매주 토요일 밤 9시에 로스트아크 레이드 있어. 추가해 줘" |
| `update_schedule` | 일정 변경 (그날만, 그날부터 전부) | "레이드 이번 주만 10시로 바꿔 줘" |
| `delete_schedule` | 일정 삭제 (그날만, 그날부터 전부) | "이번 주 레이드는 취소됐어. 빼 줘" |
| `complete_schedule` | 날짜별 일정 완료, 완료 취소 | "오늘 숙제 끝냈어" |
| `search_schedule` | 낱말이나 기간으로 검색 | "다음 주 메이플 일정 찾아 줘" |
| `today_schedule` | 오늘 일정 보기 | "오늘 게임 일정 뭐 있어?" |
| `week_schedule` | 이번 주(월~일) 일정 보기 | "이번 주 게임 일정 알려 줘" |

일정 하나에는 게임 이름, 제목, 날짜, 시각(선택), 메모(선택), 반복 방식이 들어갑니다.
일정은 `mcp_server/schedule.db`에 저장됩니다. 이 파일은 `.gitignore`에 있어 GitHub에 올라가지 않습니다.

### 추가할 때 확인하는 것

게임 이름을 말하지 않으면 짐작하지 않고 어느 게임인지 물어봅니다.
날짜를 말하지 않거나 "이번 주", "주말"처럼 불분명하면 며칠인지 물어봅니다. "금요일"은 가장 가까운 금요일로 봅니다.
AI가 고른 날짜가 말한 요일과 다르면 서버가 거절해서, 엉뚱한 날에 등록되지 않습니다.
레이드는 표에서 구분되도록 어떤 레이드인지도 물어봅니다. "그냥 레이드로 해 줘"라고 하면 그대로 등록합니다.
난이도, 파티원, 준비물 같은 세부 정보는 메모에 넣고, 웹사이트 표에서는 할 일 아래에 보여 줍니다.

일정을 추가할 때 게임과 제목이 같은 일정이 있는지 서버가 확인합니다.

- 날짜, 시각, 반복까지 같으면 추가하지 않고, 이미 있다고 알려 줍니다.
- 날짜, 시각, 반복이 다르면 기존 일정을 변경할지, 하나 더 추가할지 물어봅니다. 이미 지났거나 완료한 하루짜리 일정은 묻지 않습니다.

### 비슷한 일정이 여러 개일 때

게임과 할 일이 같거나 같은 게임의 레이드가 여러 개인데 어느 것인지 말하지 않으면, 변경, 완료, 삭제하지 않고 물어봅니다.
"낮 12시", "카제로스", "둘 다"처럼 말하면 묻지 않습니다.

### 반복 일정

| 반복 | `repeat` | 예 |
|---|---|---|
| 하루만 | `none` (기본값) | "1월 5일에 메이플 점검 있어" |
| 매일 | `daily` | "매일 메이플 일일 퀘스트 해야 해" |
| 매주 같은 요일 | `weekly` | "매주 수요일에 로아 주간 숙제 추가해 줘" |

- 반복이 끝나는 날(`repeat_end`)을 정할 수 있습니다. 정하지 않으면 계속 반복합니다.
- 완료는 날짜별로 기록합니다. 오늘 것을 완료해도 다른 날에는 영향이 없습니다.
- 변경과 삭제는 범위(`scope`)를 고릅니다. 어느 쪽이든 앞선 일정은 그대로 남습니다.
  범위를 말하지 않으면 변경은 그날만 하고, 삭제는 서버가 거절해서 AI가 범위를 물어봅니다.
  "전부 삭제해 줘"는 오늘 이후 전부로 보고, 지난 기록은 남깁니다.
  - `one`: 그날만. "이번 주만 10시로 바꿔 줘", "이번 주는 빼 줘"
  - `following`: 그날부터 이후 전부. "이번 주부터 계속 10시로 바꿔 줘", "다음 주부터 안 해"
- 하루만 따로 바꾼 일정도 나중에 "이후 전부"를 바꾸거나 지우면 함께 바뀌거나 지워집니다.
- 매주 여러 요일에 반복하려면 요일마다 하나씩 추가합니다.

## 설치

파이썬 3.11 이상이 필요합니다. 이 폴더(`my-mcp-lab`)에서 실행합니다.

Windows (PowerShell)

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

macOS

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## 실행

### 1. 웹사이트 "오늘의 게임"에서 쓰기

```powershell
.venv\Scripts\python mcp_client\web.py
```

```bash
.venv/bin/python mcp_client/web.py
```

AI 키를 붙여넣은 뒤 브라우저에서 <http://127.0.0.1:8000>을 엽니다. 끝낼 때는 터미널에서 `Ctrl+C`를 누릅니다.

- 처음에는 오늘 할 일이 표로 나옵니다.
- 검색창에 말하면 AI가 답하고, 표가 답변과 관련된 일정으로 바뀝니다.
- 삭제는 화면의 확인 버튼을 눌러야 실행됩니다.
- 로그인 기능이 없어서 이 컴퓨터에서만 열립니다. 다른 포트를 쓰려면 환경 변수 `PORT`를 넣습니다.

### 2. 터미널 챗봇에서 쓰기

```powershell
.venv\Scripts\python mcp_client\chat.py
```

```bash
.venv/bin/python mcp_client/chat.py
```

짓다 AI 키를 붙여넣고 물어봅니다. 키는 화면에 보이지 않고, 파일에도 저장하지 않습니다.
그냥 Enter를 누르면 끝납니다.

웹사이트와 챗봇 모두 환경 변수로 설정을 바꿀 수 있습니다.

| 이름 | 뜻 | 기본값 |
|---|---|---|
| `LLM_API_KEY` | AI 키(`AI_API_KEY`도 됨). 있으면 묻지 않음 | 없음 |
| `AI_BASE_URL` | OpenAI 호환 API 주소 | `https://hackathon.jitda.io/llm/v1` |
| `AI_MODEL` | 모델 이름 | `jitda-chat` |

### 3. Claude Code에서 쓰기

```powershell
claude mcp add --scope user game-schedule -- "$PWD\.venv\Scripts\python.exe" "$PWD\mcp_server\server.py"
```

```bash
claude mcp add --scope user game-schedule -- "$PWD/.venv/bin/python" "$PWD/mcp_server/server.py"
```

Claude Code를 껐다 켜고 `/mcp`에서 `game-schedule`을 확인한 뒤 "이번 주 게임 일정 알려 줘"라고 물어봅니다.
웹사이트, 챗봇, Claude Code는 모두 같은 일정을 봅니다.

연결을 끊으려면 `claude mcp remove --scope user game-schedule`을 실행합니다.

## 막혔을 때

- **도구가 안 보임**: 서버 코드를 고친 뒤에는 Claude Code나 챗봇을 껐다 켭니다.
- **서버 연결 실패**: `.venv` 안의 파이썬으로 연결했는지 봅니다. 서버 코드에 `print()`를 넣으면 연결이 끊깁니다.

[pekopekopekopayo/my-mcp-lab](https://github.com/pekopekopekopayo/my-mcp-lab)의 구조를 참고했습니다.
