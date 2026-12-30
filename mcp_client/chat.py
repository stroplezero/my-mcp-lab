"""게임 일정 챗봇. MCP 서버에 연결해 도구 목록을 받고, AI가 고른 도구를 서버에서 실행한다."""

import asyncio
import getpass
import json
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from pathlib import Path

from mcp import Client, StdioServerParameters
from openai import AsyncOpenAI, OpenAIError

SERVER = Path(__file__).resolve().parent.parent / "mcp_server" / "server.py"
BASE_URL = os.getenv("AI_BASE_URL", "https://hackathon.jitda.io/llm/v1")
MODEL = os.getenv("AI_MODEL", "jitda-chat")
MAX_ROUNDS = 8
WEEKDAYS = "월화수목금토일"


def read_key() -> str:
    """AI 키를 환경 변수에서 읽고, 없으면 물어본다. 키는 파일에 저장하지 않는다."""
    key = os.getenv("LLM_API_KEY") or os.getenv("AI_API_KEY") or getpass.getpass("AI 키 (화면에 안 보임): ")
    if not key.strip():
        sys.exit("AI 키가 필요합니다.")
    return key.strip()


async def get_tools(mcp: Client) -> list[dict]:
    """서버에 어떤 도구가 있는지 물어보고, AI가 읽는 모양으로 바꾼다."""
    listed = await mcp.list_tools()
    return [
        {
            "type": "function",
            "function": {"name": tool.name, "description": tool.description, "parameters": tool.input_schema},
        }
        for tool in listed.tools
    ]


def rules() -> str:
    """AI에게 줄 규칙. AI는 오늘이 며칠인지 모르고 주를 자주 틀리므로, 주별 달력을 함께 알려 준다."""
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    weeks = []
    for n, name in enumerate(("지난주", "이번 주", "다음 주", "다다음 주")):
        days = [monday + timedelta(days=7 * (n - 1) + d) for d in range(7)]
        weeks.append(f"{name}: " + ", ".join(f"{day.isoformat()}({WEEKDAYS[day.weekday()]})" for day in days))
    calendar = "\n".join(weeks)
    return (
        "너는 게임 일정 관리를 돕는 비서다. 일정은 반드시 도구로 확인하고, 없으면 없다고 답한다. "
        "도구가 성공했을 때만 추가, 변경, 삭제, 완료했다고 말한다. "
        "일정을 추가해 달라는 말에 게임 이름이 없으면(예: '레이드 추가해줘') 등록된 일정을 보고 짐작하지 말고 "
        "어느 게임인지 먼저 묻는다. 날짜도 없으면 함께 묻는다. "
        "'이번 주', '주말'처럼 며칠인지 불분명하면 짐작하지 말고 무슨 요일인지 묻는다. "
        "일정을 추가하거나 옮기면 도구 결과의 날짜와 요일을 그대로 말한다. "
        "레이드인데 어떤 레이드인지 말하지 않았으면(예: '로아 레이드 추가해줘') 그것도 함께 한 번에 묻는다. "
        "도구가 ambiguous를 주면 아무것도 바뀌지 않은 것이니, 각 일정의 날짜와 시각을 말하며 어느 것인지 묻는다. "
        "add_schedule이 already_exists나 similar_exists를 주면 추가되지 않은 것이다. "
        "변경, 삭제, 완료할 일정을 찾았으면 스스로 묻지 말고 바로 도구를 부른다. 비슷한 일정이 여럿인지는 도구가 확인한다. "
        "'둘 다', '전부'라고 했으면 묻지 말고 해당하는 일정마다 도구를 부른다. "
        "반복 일정과 거기서 하루만 따로 바꾼 일정(changed_from)은 하나의 일정으로 보고 어느 것인지 묻지 않는다. "
        "반복 일정을 바꾸거나 지웠으면 그날만인지 그날부터 이후 전부인지 함께 알린다. 한국어로 짧게 답한다.\n"
        f"오늘은 {today.isoformat()}({WEEKDAYS[today.weekday()]})이다. 한 주는 월요일에 시작한다.\n{calendar}"
    )


def spoken_by_user(messages: list[dict], words: str) -> bool:
    """AI가 '사용자가 한 말'이라고 옮긴 것이 정말 대화에 있는지 본다. "이번 주"와 "금요일"처럼 나눠 말한 것도 된다."""
    spoken = "".join("".join(message["content"].split()) for message in messages if message["role"] == "user")
    return all(word in spoken.casefold() for word in words.casefold().split())


def drop_made_up_words(messages: list[dict], arguments: str) -> str:
    """사용자가 하지 않은 말을 which_said나 date_said에 넣었으면 비운다. 그러면 서버가 되묻게 한다."""
    try:
        values = json.loads(arguments)
        made_up = [
            name for name in ("which_said", "date_said") if not spoken_by_user(messages, str(values.get(name, "")))
        ]
    except (json.JSONDecodeError, AttributeError):
        return arguments
    return json.dumps({**values, **dict.fromkeys(made_up, "")}, ensure_ascii=False) if made_up else arguments


def guessed_game(messages: list[dict], arguments: str) -> bool:
    """AI가 추가하려는 일정의 게임 이름을 사용자가 정말 말했는지 본다. 말하지 않았으면 AI가 짐작한 것이다."""
    try:
        said = json.loads(arguments).get("game_said", "")
    except (json.JSONDecodeError, AttributeError):
        return False  # 인자가 잘못된 것은 도구를 실행할 때 걸러진다
    return not spoken_by_user(messages, str(said))


def drop_repeat(text: str) -> str:
    """AI가 같은 질문을 말만 조금 바꿔 두 줄로 보낼 때가 있다. 그러면 뒤의 것만 남긴다."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) == 2 and ("?" in text or "알려" in text) and lines[0][:5] == lines[1][:5]:
        return lines[1]
    return text


async def run_tool(mcp: Client, name: str, arguments: str) -> str:
    """AI가 고른 도구를 MCP 서버에서 실행하고 결과를 글자로 돌려준다."""
    print(f"  [도구] {name} {arguments}")
    try:
        values = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return "오류: 도구 인자가 올바른 JSON이 아닙니다. 다시 부르세요."
    result = await mcp.call_tool(name, values)
    return "\n".join(part.text for part in result.content if part.type == "text") or "결과 없음"


async def ask(
    ai: AsyncOpenAI,
    mcp: Client,
    tools: list[dict],
    messages: list[dict],
    run: Callable[[Client, str, str], Awaitable[str]] = run_tool,
) -> str:
    """AI에게 대화와 도구 목록을 보낸다. AI가 도구를 고르면 MCP 서버에서 실행하고 다시 묻는다.

    run은 도구를 실행하는 함수다. 웹사이트는 삭제 전에 확인을 받으려고 자기 함수를 넣는다.
    """
    for _ in range(MAX_ROUNDS):
        response = await ai.chat.completions.create(
            model=MODEL, messages=messages, tools=tools, reasoning_effort="none"
        )
        message = response.choices[0].message
        messages.append(message.model_dump(exclude_none=True))
        if not message.tool_calls:
            return drop_repeat(message.content or "")
        for call in message.tool_calls:
            if call.function.name == "add_schedule" and guessed_game(messages, call.function.arguments):
                text = "추가하지 않았다. 사용자가 게임 이름을 말하지 않았다. 짐작하지 말고 어느 게임인지 물어본다."
            else:
                arguments = drop_made_up_words(messages, call.function.arguments)
                text = await run(mcp, call.function.name, arguments)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": text})
    return "도구를 너무 여러 번 불러서 멈췄습니다."


async def main() -> None:
    ai = AsyncOpenAI(base_url=BASE_URL, api_key=read_key())

    # 1. MCP 서버를 켜고 연결한다
    async with Client(StdioServerParameters(command=sys.executable, args=[str(SERVER)])) as mcp:
        # 2. 서버에 어떤 도구가 있는지 물어본다
        tools = await get_tools(mcp)
        print("연결된 도구:", ", ".join(tool["function"]["name"] for tool in tools))
        print("질문을 입력하세요. 그냥 Enter를 누르면 끝납니다.\n")

        # 3. 질문을 받아 AI에게 묻는다
        messages: list[dict] = [{"role": "system", "content": ""}]
        while question := input("나: ").strip():
            messages[0]["content"] = rules()  # 켜 둔 채 자정을 넘겨도 오늘 날짜가 맞게 한다
            before = len(messages)
            messages.append({"role": "user", "content": question})
            try:
                print(f"AI: {await ask(ai, mcp, tools, messages)}\n")
            except OpenAIError as error:
                del messages[before:]  # 실패한 질문은 대화에서 빼고 이어 간다
                print(f"AI 호출 실패: {error}\n")


if __name__ == "__main__":
    asyncio.run(main())
