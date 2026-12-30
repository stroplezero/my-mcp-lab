"""'오늘의 게임' 웹사이트. 질문을 AI에게 전하고, 답변과 관련된 일정을 표로 보여 준다."""

import json
import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from mcp import Client, StdioServerParameters
from openai import AsyncOpenAI, OpenAIError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from chat import BASE_URL, MODEL, SERVER, ask, get_tools, read_key, rules, run_tool

PAGE = Path(__file__).resolve().parent / "index.html"
HISTORY = 10  # AI에게 다시 보여 줄 지난 대화 수
WEB_RULES = (
    "\n일정에 대한 말을 들으면 지난 대화에 답이 있어도 도구로 다시 확인한다. "
    "일정 표는 화면에 따로 나오므로 표, 마크다운, 일정 번호(id) 없이 한두 문장으로 답한다. "
    "delete_schedule은 바로 지우지 않고 화면에 확인 버튼을 띄운다. 이때는 지웠다고 말하지 말고, 버튼을 눌러야 지워진다고 말한다. "
    "delete_schedule을 부르지 않고 버튼을 누르라고 말하지 않는다. "
    "repeat가 none인 하루짜리 일정은 범위를 묻지 말고 바로 delete_schedule을 부른다. "
    "repeat가 daily나 weekly인 반복 일정이면 지워 달라는 말에 범위가 있는지 먼저 본다. "
    "'레이드 지워줘', '출석 삭제해줘'처럼 범위가 없으면 delete_schedule을 부르지 말고 하루만인지 앞으로 전부인지 한 번 묻는다. "
    "'전부', '다', '모두', '이번 주만'처럼 범위가 있으면 다시 묻지 말고 바로 delete_schedule을 부른다. "
    "'이번 주만', '다음 주는 빼줘'는 그날 하루(one)이고, '다음 주부터'는 이후 전부(following)이다. 확인은 버튼이 받는다."
)
NO_BUTTON = (
    "방금 답은 틀렸다. delete_schedule을 부르지 않아서 화면에 확인 버튼이 없다. "
    "사용자가 지워 달라고 한 일정이 분명하면 지금 delete_schedule을 부르고, 아니면 버튼 이야기 없이 다시 답한다."
)
PICK_RULES = (
    "질문과 답변을 읽고, 답변이 말하는 일정의 번호만 골라 JSON 배열로 출력한다. 예: [0, 2]\n"
    "답변에서 있다고 말하거나 묶어서 말한 일정은 모두 고른다. 해당하는 일정이 없으면 []를 출력한다. 다른 말은 쓰지 않는다."
)


class Rows:
    """AI가 도구를 쓰는 동안 나온 일정을 모은다. 이 중에서 답변과 관련된 것을 표로 보여 준다."""

    def __init__(self) -> None:
        self.read: dict[tuple, dict] = {}  # 찾아본 일정
        self.changed: dict[tuple, dict] = {}  # 추가, 변경, 완료했거나 삭제 확인을 기다리는 일정
        self.pending: list[dict] = []  # 확인 버튼을 누르면 지울 것

    async def run(self, mcp: Client, name: str, arguments: str) -> str:
        """AI가 고른 도구를 실행한다. 삭제는 실행하지 않고, 무엇이 지워질지만 알아본 뒤 확인을 기다린다."""
        if name != "delete_schedule":
            text = await run_tool(mcp, name, arguments)
            self.add(name, text)
            return text
        try:
            arguments = json.dumps({**json.loads(arguments), "preview": True}, ensure_ascii=False)
        except (ValueError, TypeError):
            return "오류: 도구 인자가 올바른 JSON이 아닙니다. 다시 부르세요."
        text = await run_tool(mcp, name, arguments)
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            return text  # 범위가 없거나 없는 일정이다. AI가 읽고 사용자에게 묻는다
        if "preview" not in result:  # 비슷한 일정이 여럿이라 AI가 사용자에게 물어야 한다
            self.add(name, text)
            return text
        row = {**result["preview"], "pending": True}
        target = {"id": row["id"], "on_date": row["date"], "scope": result["scope"]}
        if target not in self.pending:
            self.pending.append(target)
        self.read.clear()
        self.changed[row["id"], row["date"]] = row
        waiting = (
            "이 일정 하나만 확인 버튼에 올렸고, 아직 지우지 않았다. 사용자가 버튼을 눌러야 지워진다. "
            "'둘 다', '전부'처럼 다른 일정도 지워 달라고 했으면 나머지 일정도 id마다 delete_schedule을 부른다. "
            "버튼에 올리지 않은 일정을 올렸다고 말하지 않는다. 같은 id는 다시 부르지 않는다."
        )
        return json.dumps({"status": waiting, **result}, ensure_ascii=False)

    def add(self, tool: str, text: str) -> None:
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            return  # 도구가 오류를 돌려주었다
        if "schedules" in result:
            for row in result["schedules"]:
                key = (row["id"], row["date"])
                if key in self.changed:
                    self.changed[key] = row
                else:
                    self.read[key] = row
            return
        self.read.clear()  # 바꿀 일정을 찾느라 본 것은 답변과 관계없다
        if tool == "update_schedule":
            self.changed = {
                key: old for key, old in self.changed.items() if key[0] != result["id"] or old.get("pending")
            }
        for row in [result, *result.pop("also_changed", [])]:
            self.changed[row["id"], row["date"]] = row


def in_order(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda row: (row["date"], row["time"] == "", row["time"], row["id"]))


async def pick_related(ai: AsyncOpenAI, question: str, answer: str, rows: list[dict]) -> list[dict]:
    """찾아본 일정 중 답변에 맞는 것만 AI가 고르게 한다. 고르지 못하면 찾아본 일정을 모두 보여 준다."""
    if not rows:
        return []
    fields = ("date", "weekday", "time", "game", "title", "done")
    listed = "\n".join(
        f"{n}: {json.dumps({name: row[name] for name in fields}, ensure_ascii=False)}" for n, row in enumerate(rows)
    )
    try:
        response = await ai.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": PICK_RULES},
                {"role": "user", "content": f"질문: {question}\n답변: {answer}\n일정:\n{listed}"},
            ],
            reasoning_effort="none",
        )
    except OpenAIError:
        return rows
    found = re.search(r"\[[\d,\s]*\]", response.choices[0].message.content or "")
    if not found:
        return rows
    numbers = {int(number) for number in re.findall(r"\d+", found.group())}
    return [row for n, row in enumerate(rows) if n in numbers]


async def page(request: Request) -> FileResponse:
    return FileResponse(PAGE)


async def today(request: Request) -> JSONResponse:
    result = await request.app.state.mcp.call_tool("today_schedule", {})
    if result.is_error:
        return JSONResponse({"error": "오늘 일정을 불러오지 못했습니다."}, status_code=500)
    data = json.loads(result.content[0].text)
    data["schedules"].sort(key=lambda row: row["done"])  # 아직 안 한 일을 위에 둔다
    return JSONResponse(data)


async def chat(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        question = body["question"].strip()
        history = [
            {"role": turn["role"], "content": str(turn["content"])}
            for turn in body.get("history", [])[-HISTORY:]
            if turn["role"] in ("user", "assistant")
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        return JSONResponse({"error": "질문을 읽을 수 없습니다."}, status_code=400)
    if not question or len(question) > 1000:
        return JSONResponse({"error": "질문은 1자부터 1000자까지 쓸 수 있습니다."}, status_code=400)

    state = request.app.state
    rows = Rows()
    messages = [{"role": "system", "content": rules() + WEB_RULES}, *history, {"role": "user", "content": question}]
    try:
        answer = await ask(state.ai, state.mcp, state.tools, messages, rows.run)
        if "버튼" in answer and not rows.pending:
            # AI가 삭제 도구를 부르지 않고 버튼을 띄웠다고 할 때가 있다. 한 번 더 시킨다
            print("  [다시] 확인 버튼이 없는데 있다고 답함")
            messages.append({"role": "system", "content": NO_BUTTON})
            answer = await ask(state.ai, state.mcp, state.tools, messages, rows.run)
    except OpenAIError as error:
        print(f"AI 호출 실패: {type(error).__name__}: {error}", file=sys.stderr)
        # 답변은 못 받았어도 일정은 이미 바뀌었을 수 있으니 표로 보여 준다
        changed = [row for row in rows.changed.values() if not row.get("pending")]
        done = " 다만 아래 일정은 이미 바뀌었습니다." if changed else " 잠시 뒤 다시 물어보세요."
        return JSONResponse(
            {"error": "AI와 연결하지 못했습니다." + done, "schedules": in_order(changed)},
            status_code=502,
        )
    related = await pick_related(state.ai, question, answer, list(rows.read.values()))
    schedules = in_order([*rows.changed.values(), *related])
    return JSONResponse({"answer": answer, "schedules": schedules, "pending": rows.pending})


async def delete(request: Request) -> JSONResponse:
    """사용자가 확인 버튼을 누른 일정을 지운다. AI를 거치지 않는다."""
    try:
        targets = [{name: target[name] for name in ("id", "on_date", "scope")} for target in (await request.json())["targets"]]
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"error": "지울 일정을 읽을 수 없습니다."}, status_code=400)
    deleted, failed = [], 0
    for target in targets:
        # 화면에서 어느 일정인지 보고 눌렀으므로 다시 묻지 않는다
        target["which_said"] = "확인 버튼을 누름"
        result = await request.app.state.mcp.call_tool("delete_schedule", target)
        if result.is_error:
            failed += 1
        else:
            deleted.append({**json.loads(result.content[0].text)["deleted"], "deleted": True})
    return JSONResponse({"schedules": in_order(deleted), "failed": failed})


class JsonOnly:
    """POST는 JSON만 받는다. 그러면 브라우저가 다른 사이트에서 몰래 보내는 요청을 막아 준다."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST":
            kind = Request(scope).headers.get("content-type", "").split(";")[0].strip().lower()
            if kind != "application/json":
                await JSONResponse({"error": "JSON만 받습니다."}, status_code=415)(scope, receive, send)
                return
        await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[None]:
    """사이트가 켜져 있는 동안 MCP 서버를 함께 켜 둔다."""
    async with Client(StdioServerParameters(command=sys.executable, args=[str(SERVER)])) as mcp:
        app.state.mcp = mcp
        app.state.tools = await get_tools(mcp)
        for tool in app.state.tools:  # preview는 사이트가 직접 넣으므로 AI에게 보이지 않는다
            tool["function"]["parameters"]["properties"].pop("preview", None)
        yield


app = Starlette(
    routes=[
        Route("/", page),
        Route("/api/today", today),
        Route("/api/chat", chat, methods=["POST"]),
        Route("/api/delete", delete, methods=["POST"]),
    ],
    # 로그인이 없으므로, 다른 사이트가 주소를 속여 이 서버에 접근하지 못하게 한다
    middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"]), Middleware(JsonOnly)],
    lifespan=lifespan,
)

if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace", line_buffering=True)  # 터미널이 못 쓰는 글자가 와도 멈추지 않게 한다
    app.state.ai = AsyncOpenAI(base_url=BASE_URL, api_key=read_key(), timeout=60)
    port = int(os.getenv("PORT", "8000"))
    print(f"오늘의 게임: http://127.0.0.1:{port} (끝내려면 Ctrl+C)", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
