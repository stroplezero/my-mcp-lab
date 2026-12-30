"""게임 일정 MCP 서버. 하루만 있는 일정과 매일, 매주 반복되는 게임 일정을 저장하고 찾아 준다."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, time, timedelta
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

DB = Path(__file__).resolve().parent / "schedule.db"
WEEKDAYS = "월화수목금토일"
STEP = {"daily": 1, "weekly": 7}  # 며칠마다 반복하는지
MAX_EXPAND_DAYS = 366  # 이보다 긴 기간을 찾을 때는 반복 일정을 날짜별로 펼치지 않는다
MAX_RESULTS = 100
# 게임 이름이 아닌 말. AI가 이름을 모를 때 대신 넣는 일이 있어 막는다
NOT_GAMES = {"게임", "레이드", "미정", "모름", "알수없음", "없음", "기타", "unknown", "game", "none", "n/a"}
MIN_DAY, MAX_DAY = date.min, date.max

Repeat = Literal["none", "daily", "weekly"]
Scope = Literal["one", "following"]

server = MCPServer("game-schedule", log_level="WARNING")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """일정 파일을 연다. 문제없이 끝나면 저장하고, 오류가 나면 되돌린 뒤 닫는다."""
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            # AUTOINCREMENT: 지운 일정의 번호를 새 일정이 다시 쓰지 않게 한다
            conn.execute(
                """CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game TEXT NOT NULL,
                    title TEXT NOT NULL,
                    date TEXT NOT NULL,
                    time TEXT NOT NULL DEFAULT '',
                    memo TEXT NOT NULL DEFAULT '',
                    repeat TEXT NOT NULL DEFAULT 'none',
                    repeat_end TEXT NOT NULL DEFAULT '',
                    family INTEGER,      -- 하나의 반복에서 나뉘어 나온 일정끼리 같은 번호를 가진다
                    series_id INTEGER,   -- 반복에서 하루만 따로 바꾼 일정이면, 원래 반복의 번호
                    series_date TEXT     -- 그 반복에서 원래 있던 날짜
                )"""
            )
            # 반복 일정에서 빠진 날. 하루만 지웠거나 하루만 따로 바꾼 날이다
            conn.execute(
                """CREATE TABLE IF NOT EXISTS skips (
                    schedule_id INTEGER NOT NULL,
                    date TEXT NOT NULL,
                    PRIMARY KEY (schedule_id, date)
                )"""
            )
            # 완료는 일정이 아니라 날짜마다 기록한다. 오늘 완료해도 내일은 그대로 남는다
            conn.execute(
                """CREATE TABLE IF NOT EXISTS completions (
                    schedule_id INTEGER NOT NULL,
                    date TEXT NOT NULL,
                    PRIMARY KEY (schedule_id, date)
                )"""
            )
            yield conn
    finally:
        conn.close()


def today() -> date:
    return date.today()


def to_date(value: str) -> date:
    return date.fromisoformat(value)


def check_text(name: str, value: str) -> str:
    if not value.strip():
        raise ToolError(f"{name}은(는) 비워 둘 수 없습니다.")
    return value.strip()


def check_game(value: str, title: str) -> str:
    game = check_text("game", value)
    plain = "".join(game.split()).casefold()
    if plain in NOT_GAMES or plain == "".join(title.split()).casefold():
        raise ToolError(f"'{game}'은(는) 게임 이름이 아닙니다. 추가하지 않았습니다. 어느 게임인지 사용자에게 물어보세요.")
    return game


def is_plain_raid(title: str, *games: str) -> bool:
    """제목에 어떤 레이드인지가 없고 '레이드'나 '로아 레이드'뿐인지 본다."""
    plain = "".join(title.split()).casefold()
    for game in games:
        plain = plain.replace("".join(game.split()).casefold(), "")
    return plain in ("레이드", "raid")


def check_date(value: str) -> str:
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise ToolError(f"날짜 '{value}'을(를) 읽을 수 없습니다. 2026-12-31처럼 실제 있는 날짜를 넣으세요.") from None


def check_said_date(words: str, day: date, repeat: str = "none", moving: bool = False) -> None:
    """AI가 고른 날짜가 사용자의 말과 맞는지 달력으로 확인한다. 말이 불분명하면 사용자에게 묻게 한다.

    moving은 있던 일정을 옮길 때다. "하루 미뤄 줘"처럼 원래 날짜에 기대어 말하므로, 분명히 틀린 것만 막는다.
    """
    ask = "저장하지 않았습니다. 짐작하지 말고 정확히 며칠(무슨 요일)인지 사용자에게 물어보세요."
    text = " ".join(words.split())
    if not text:
        raise ToolError(f"사용자가 날짜를 말하지 않았습니다. {ask}")

    def wrong(right: date) -> ToolError:
        return ToolError(
            f"저장하지 않았습니다. date가 틀렸습니다. 사용자가 말한 '{text}'은(는) {label(right)}인데 "
            f"{label(day)}을(를) 넣었습니다. {right.isoformat()}로 다시 부르세요."
        )

    # 1. 며칠인지 바로 알 수 있는 말
    now, exact = today(), True
    if found := re.search(r"(\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?", text):
        if (day.year, day.month, day.day) != tuple(int(part) for part in found.groups()):
            raise ToolError(f"저장하지 않았습니다. 사용자가 말한 날짜 '{found[0]}'와 date가 다릅니다. 고쳐서 다시 부르세요.")
    elif found := re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일|(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)", text):
        if (day.month, day.day) != tuple(int(part) for part in found.groups() if part):
            raise ToolError(f"저장하지 않았습니다. 사용자가 말한 날짜 '{found[0]}'와 date가 다릅니다. 고쳐서 다시 부르세요.")
    elif found := re.search(r"(\d{1,3})\s*(일|주)\s*(뒤|후)", text):
        right = now + timedelta(days=int(found[1]) * (7 if found[2] == "주" else 1))
        if day != right and not moving:
            raise wrong(right)
    elif found := re.search(r"(?<!\d)(\d{1,2})\s*일", text):
        if day.day != int(found[1]):
            raise ToolError(f"저장하지 않았습니다. 사용자가 말한 날짜 '{found[0]}'와 date가 다릅니다. 고쳐서 다시 부르세요.")
    elif found := re.search("오늘|내일|모레|글피", text):
        right = now + timedelta(days=("오늘", "내일", "모레", "글피").index(found[0]))
        if day != right and not moving:
            raise wrong(right)
    else:
        exact = False
    rest = re.sub("오늘|내일|모레|글피|매일", " ", text.replace(found[0], " ") if found else text)

    # 2. 요일과 주
    names = re.findall(r"((?:[월화수목금토일]\s*[,·/]?\s*)+)(?:요일|욜)", rest) + re.findall(r"매주\s*([월화수목금토일,·/\s]+)", rest)
    weekdays = sorted({WEEKDAYS.index(letter) for letter in "".join(names) if letter in WEEKDAYS})
    week = next((n for n, name in ((2, r"다다음\s*주"), (1, r"다음\s*주|담주"), (0, r"이번\s*주")) if re.search(name, rest)), None)
    monday = now - timedelta(days=now.weekday())
    if weekdays and day.weekday() not in weekdays:
        first = weekdays[0]
        if exact:
            raise ToolError(f"사용자가 말한 날짜와 요일이 서로 다릅니다. {label(day)}입니다. {ask}")
        coming = now + timedelta(days=(first - now.weekday()) % 7)
        raise wrong(coming if week is None else monday + timedelta(days=7 * week + first))
    if exact or repeat == "daily":
        return
    if week is not None and day - timedelta(days=day.weekday()) != monday + timedelta(days=7 * week) and not moving:
        if weekdays:
            raise wrong(monday + timedelta(days=7 * week + day.weekday()))
    if moving:
        return
    if not weekdays:
        raise ToolError(f"'{text}'만으로는 며칠인지 알 수 없습니다. {ask}")
    if week is None and repeat == "none":
        coming = now + timedelta(days=(day.weekday() - now.weekday()) % 7)
        if "다음" in rest:
            after = coming + timedelta(days=7)
            raise ToolError(f"'{text}'이(가) {label(coming)}인지 {label(after)}인지 알 수 없습니다. {ask}")
        if day != coming:
            raise wrong(coming)


def date_from_words(words: str, repeat: str) -> str:
    """AI가 date를 비웠을 때, 사용자의 말에 맞는 오늘 이후 첫 날을 찾는다. 불분명하면 사용자에게 묻게 한다."""
    problem = None
    for n in range(MAX_EXPAND_DAYS):
        day = today() + timedelta(days=n)
        try:
            check_said_date(words, day, repeat)
            return day.isoformat()
        except ToolError as error:
            problem = error if "물어보세요" in str(error) else problem
    raise problem or ToolError(f"'{words}'에 맞는 날이 오늘 이후에 없습니다. 며칠인지 사용자에게 물어보세요.")


def check_time(value: str) -> str:
    """시각을 HH:MM으로 맞춘다. 빈 글자는 '시각 없음'이다."""
    if not value.strip():
        return ""
    try:
        return time.fromisoformat(value.strip()).strftime("%H:%M")
    except ValueError:
        raise ToolError(f"시각 '{value}'을(를) 읽을 수 없습니다. 21:00처럼 24시간제로 넣으세요.") from None


def check_repeat(item: dict) -> None:
    """반복이 끝나는 날이 반복 방식, 시작일과 맞는지 본다."""
    if not item["repeat_end"]:
        return
    if item["repeat"] == "none":
        raise ToolError("repeat_end는 repeat가 daily나 weekly일 때만 넣을 수 있습니다.")
    if item["repeat_end"] < item["date"]:
        raise ToolError(f"반복이 끝나는 날({item['repeat_end']})이 시작일({item['date']})보다 빠릅니다.")


def load(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """일정 한 줄에 빠진 날(skips)을 붙인다."""
    skips = conn.execute("SELECT date FROM skips WHERE schedule_id = ?", (row["id"],))
    return {**dict(row), "skips": {to_date(skip["date"]) for skip in skips}}


def get(conn: sqlite3.Connection, id: int) -> dict:
    row = conn.execute("SELECT * FROM schedules WHERE id = ?", (id,)).fetchone()
    if row is None:
        raise ToolError(f"{id}번 일정이 없습니다. search_schedule로 번호를 다시 확인하세요.")
    return load(conn, row)


def get_all(conn: sqlite3.Connection) -> list[dict]:
    return [load(conn, row) for row in conn.execute("SELECT * FROM schedules").fetchall()]


def in_pattern(item: dict, day: date) -> bool:
    """빠진 날을 따지지 않고, 반복 규칙으로만 보아 그날이 들어가는지 본다."""
    first = to_date(item["date"])
    if item["repeat"] == "none":
        return day == first
    if day < first or (item["repeat_end"] and day > to_date(item["repeat_end"])):
        return False
    return (day - first).days % STEP[item["repeat"]] == 0


def days_between(item: dict, start: date, end: date) -> list[date]:
    """start부터 end까지(두 날 포함) 이 일정이 있는 날을 모두 준다."""
    first = to_date(item["date"])
    if item["repeat"] == "none":
        return [first] if start <= first <= end else []
    if item["repeat_end"]:
        end = min(end, to_date(item["repeat_end"]))
    step = STEP[item["repeat"]]
    # 시작일이 start보다 앞이면, start 이후로 처음 돌아오는 날부터 센다
    gap = (first - start).days
    offset = gap if gap >= 0 else gap % step
    days = [start + timedelta(days=n) for n in range(offset, (end - start).days + 1, step)]
    return [day for day in days if day not in item["skips"]]


def nearest_day(item: dict, start: date, end: date) -> date | None:
    """기간 안에서 오늘이나 그 뒤로 가장 가까운 날을 준다. 앞으로 없으면 가장 최근에 지난 날을 준다."""
    first = to_date(item["date"])
    if item["repeat"] == "none":
        return first if start <= first <= end else None
    if item["repeat_end"]:
        end = min(end, to_date(item["repeat_end"]))
    step = STEP[item["repeat"]]
    skips = {day.toordinal() for day in item["skips"]}
    base, low, high = first.toordinal(), max(start, first).toordinal(), end.toordinal()
    after = max(low, today().toordinal())
    for n in range(after + (base - after) % step, high + 1, step):
        if n not in skips:
            return date.fromordinal(n)
    before = min(high, today().toordinal() - 1)
    for n in range(before - (before - base) % step, low - 1, -step):
        if n not in skips:
            return date.fromordinal(n)
    return None


def on_day(conn: sqlite3.Connection, item: dict, day: date) -> dict:
    """일정의 하루치를 AI가 읽을 모양으로 만든다. 요일은 AI가 자주 틀리므로 여기서 계산해 준다."""
    done = conn.execute(
        "SELECT 1 FROM completions WHERE schedule_id = ? AND date = ?", (item["id"], day.isoformat())
    ).fetchone()
    result = {
        "id": item["id"],
        "game": item["game"],
        "title": item["title"],
        "date": day.isoformat(),
        "weekday": WEEKDAYS[day.weekday()],
        "time": item["time"],
        "memo": item["memo"],
        "done": done is not None,
        "repeat": item["repeat"],
    }
    if item["repeat"] != "none":
        result["repeat_start"] = item["date"]
        result["repeat_end"] = item["repeat_end"]
    if item["series_id"]:
        result["changed_from"] = {"id": item["series_id"], "date": item["series_date"]}
    return result


def order(pair: tuple[dict, date]) -> tuple:
    """빠른 순서. 시각이 없는 일정은 그날의 맨 뒤에 둔다."""
    item, day = pair
    return day, item["time"] == "", item["time"], item["id"]


def between(conn: sqlite3.Connection, start: date, end: date) -> list[dict]:
    """start부터 end까지(두 날 포함)의 일정을 날짜별로 펼쳐서 준다."""
    pairs = [(item, day) for item in get_all(conn) for day in days_between(item, start, end)]
    return [on_day(conn, item, day) for item, day in sorted(pairs, key=order)]


def describe(conn: sqlite3.Connection, id: int) -> dict:
    """일정 하나를 보여 준다. 반복 일정은 오늘 이후 가장 가까운 날짜로 보여 준다."""
    item = get(conn, id)
    return on_day(conn, item, nearest_day(item, MIN_DAY, MAX_DAY))


def label(day: date) -> str:
    return f"{day.isoformat()}({WEEKDAYS[day.weekday()]})"


def insert(conn: sqlite3.Connection, item: dict) -> int:
    row = {"family": None, "series_id": None, "series_date": None, **item}
    cursor = conn.execute(
        """INSERT INTO schedules (game, title, date, time, memo, repeat, repeat_end, family, series_id, series_date)
           VALUES (:game, :title, :date, :time, :memo, :repeat, :repeat_end, :family, :series_id, :series_date)""",
        row,
    )
    return cursor.lastrowid


def save(conn: sqlite3.Connection, item: dict) -> None:
    conn.execute(
        """UPDATE schedules SET game = :game, title = :title, date = :date, time = :time, memo = :memo,
           repeat = :repeat, repeat_end = :repeat_end, series_id = :series_id, series_date = :series_date
           WHERE id = :id""",
        item,
    )


def remove(conn: sqlite3.Connection, id: int) -> None:
    conn.execute("DELETE FROM schedules WHERE id = ?", (id,))
    conn.execute("DELETE FROM completions WHERE schedule_id = ?", (id,))
    conn.execute("DELETE FROM skips WHERE schedule_id = ?", (id,))


def remove_if_empty(conn: sqlite3.Connection, id: int) -> bool:
    """반복 일정에 남은 날이 하나도 없으면 지운다."""
    if nearest_day(get(conn, id), MIN_DAY, MAX_DAY):
        return False
    remove(conn, id)
    return True


def singles_of(conn: sqlite3.Connection, id: int, start: date = MIN_DAY) -> list[dict]:
    """이 반복에서 하루만 따로 바꾼 일정 중, 원래 날짜가 start 이후인 것을 준다."""
    rows = conn.execute(
        "SELECT * FROM schedules WHERE series_id = ? AND series_date >= ? ORDER BY series_date",
        (id, start.isoformat()),
    )
    return [load(conn, row) for row in rows.fetchall()]


def later_parts(conn: sqlite3.Connection, item: dict, day: date) -> list[dict]:
    """전에 나누어 둔 같은 반복의 뒷부분. '이후 전부'를 해도 여기까지는 바뀌지 않으므로 AI에게 알려 준다."""
    rows = conn.execute(
        "SELECT id FROM schedules WHERE COALESCE(family, id) = ? AND id != ? AND date > ? AND repeat != 'none'",
        (item["family"] or item["id"], item["id"], day.isoformat()),
    )
    return [describe(conn, row["id"]) for row in rows.fetchall()]


def require_day(conn: sqlite3.Connection, item: dict, day: date) -> None:
    """그날 이 일정이 없으면, AI가 맞는 일정을 고를 수 있게 알려 준다."""
    if days_between(item, day, day):
        return
    for single in singles_of(conn, item["id"], day):
        if single["series_date"] == day.isoformat():
            raise ToolError(
                f"{label(day)} 일정은 하루만 따로 바꾼 {single['id']}번 일정입니다"
                f"(지금 날짜 {single['date']}). id에 {single['id']}을(를) 넣으세요."
            )
    near = nearest_day(item, MIN_DAY, MAX_DAY)
    raise ToolError(f"{item['id']}번 일정은 {label(day)}에 없습니다. 가까운 날짜는 {label(near)}입니다. 날짜를 확인하세요.")


def first_left(conn: sqlite3.Connection, item: dict, start: date) -> date:
    """이 반복에서 start 이후 처음 남은 날을 준다. 하루만 따로 바꾼 날도 친다."""
    days = [to_date(single["series_date"]) for single in singles_of(conn, item["id"], start)]
    step = timedelta(days=STEP[item["repeat"]])
    first = to_date(item["date"])
    day = first if first >= start else start + (first - start) % step
    while day in item["skips"]:
        day += step
    if in_pattern(item, day):
        days.append(day)
    if not days:
        raise ToolError(f"{item['id']}번 반복 일정은 {label(start)} 이후에 남은 날이 없습니다.")
    return min(days)


def find_target(
    conn: sqlite3.Connection, id: int, on_date: str, scope: Scope, deleting: bool = False
) -> tuple[dict, date]:
    """바꾸거나 지울 일정과 기준 날짜를 정한다.

    날짜는 느슨하게 받는다. '이후 전부'에서 날짜를 비우면 오늘부터, 일정이 없는 날이면 그 뒤 첫 일정부터로 본다.
    매주 일정의 '그날만'은 그 주의 다른 요일을 넣어도 그 주 일정으로 본다.
    """
    item = get(conn, id)
    if deleting and item["series_id"] and on_date.strip() and check_date(on_date) != item["date"]:
        # 따로 바꾼 일정의 번호로 다른 날을 말하면, 원래 반복에서 그날을 찾는다
        series = conn.execute("SELECT id FROM schedules WHERE id = ?", (item["series_id"],)).fetchone()
        item = get(conn, series["id"]) if series else item
    if item["repeat"] == "none":
        if on_date.strip() and check_date(on_date) != item["date"]:
            raise ToolError(f"{id}번 일정의 날짜는 {item['date']}입니다. on_date에는 바꾸기 전 날짜를 넣으세요.")
        series = conn.execute("SELECT id FROM schedules WHERE id = ?", (item["series_id"],)).fetchone()
        if scope == "following" and series:
            # 하루만 따로 바꾼 일정에서 '이후 전부'라고 하면, 원래 반복의 그날부터를 뜻한다
            whole = get(conn, series["id"])
            if not on_date.strip():
                return whole, first_left(conn, whole, today())
            return whole, to_date(item["series_date"])
        return item, to_date(item["date"])
    if scope == "following":
        return item, first_left(conn, item, to_date(check_date(on_date)) if on_date.strip() else today())
    if not on_date.strip():
        near = nearest_day(item, MIN_DAY, MAX_DAY)
        raise ToolError(f"반복 일정이라 on_date가 필요합니다. 가까운 날짜는 {label(near)}입니다. 사용자가 말한 날을 넣으세요.")
    day = to_date(check_date(on_date))
    if item["repeat"] == "weekly" and not days_between(item, day, day):
        monday = day - timedelta(days=day.weekday())
        sunday = monday + timedelta(days=6)
        for single in singles_of(conn, item["id"]):
            if monday <= to_date(single["date"]) <= sunday:
                return single, to_date(single["date"])
        if days := days_between(item, monday, sunday):
            return item, days[0]
    require_day(conn, item, day)
    return item, day


def change_plain(conn: sqlite3.Connection, item: dict, changes: dict) -> dict:
    """하루짜리 일정을 바꾼다. 날짜를 옮기면 완료 표시도 따라간다."""
    new = {**item, **changes}
    check_repeat(new)
    if new["repeat"] != "none":
        new["series_id"] = new["series_date"] = None
    save(conn, new)
    conn.execute("UPDATE completions SET date = ? WHERE schedule_id = ?", (new["date"], item["id"]))
    return describe(conn, item["id"])


def change_one(conn: sqlite3.Connection, item: dict, day: date, changes: dict) -> dict:
    """반복에서 하루를 빼고, 그 자리에 바뀐 내용의 하루짜리 일정을 넣는다."""
    if changes.pop("repeat", item["repeat"]) != item["repeat"] or changes.pop("repeat_end", ""):
        raise ToolError("반복 방식은 하루만 바꿀 수 없습니다. scope를 following으로 하세요.")
    if not changes:
        raise ToolError("바꿀 항목을 하나 이상 넣으세요.")
    single = {**item, "date": day.isoformat(), **changes}
    single.update(repeat="none", repeat_end="", family=item["family"] or item["id"], series_id=item["id"], series_date=day.isoformat())
    new_id = insert(conn, single)
    conn.execute("INSERT INTO skips VALUES (?, ?)", (item["id"], day.isoformat()))
    conn.execute(
        "UPDATE completions SET schedule_id = ?, date = ? WHERE schedule_id = ? AND date = ?",
        (new_id, single["date"], item["id"], day.isoformat()),
    )
    remove_if_empty(conn, item["id"])
    return describe(conn, new_id)


def change_following(conn: sqlite3.Connection, item: dict, day: date, changes: dict) -> dict:
    """day부터를 새 반복으로 나누어 바꾼다. 그보다 앞선 날은 원래 반복에 그대로 남는다."""
    later = later_parts(conn, item, day)
    new = {**item, **changes}
    shift = timedelta(0)  # 요일이 바뀌면 빠진 날과 완료 기록도 같이 옮긴다
    if set(changes) != {"repeat_end"}:
        new_day = to_date(changes.get("date", day.isoformat()))
        new["date"] = new_day.isoformat()
        is_first = day == to_date(item["date"])
        if not is_first and (day - new_day).days >= STEP[item["repeat"]]:
            raise ToolError("앞선 일정과 겹칩니다. date에는 on_date의 일정을 옮길 날짜를 넣으세요.")
        if item["repeat"] == new["repeat"] == "weekly":
            days = (new_day - day).days
            shift = timedelta(days=days if abs(days) < 7 else days % 7)
        if new["repeat"] == "none":
            new["repeat_end"] = ""
        elif new["repeat_end"] and "repeat_end" not in changes:
            new["repeat_end"] = (to_date(new["repeat_end"]) + shift).isoformat()
        check_repeat(new)
        if is_first:
            save(conn, new)
        else:
            new["family"] = item["family"] or item["id"]
            new["id"] = insert(conn, new)
            save(conn, {**item, "repeat_end": (day - timedelta(days=1)).isoformat()})
        move_following(conn, item["id"], day, new["id"], shift)
    else:
        check_repeat(new)
        save(conn, new)
    tidy(conn, new)

    # 전에 하루만 따로 바꾼 일정도 '이후 전부'에 들어간다. 날짜는 기준일의 것만 옮긴다
    shared = {name: value for name, value in changes.items() if name in ("game", "title", "time", "memo")}
    singles = singles_of(conn, new["id"], day + shift)
    for single in singles:
        moved = {"date": new["date"]} if "date" in changes and to_date(single["series_date"]) == day + shift else {}
        change_plain(conn, single, {**shared, **moved})
    if new["id"] != item["id"]:
        remove_if_empty(conn, item["id"])
    empty = remove_if_empty(conn, new["id"])
    result = describe(conn, singles[0]["id"] if empty and singles else new["id"])
    also = [describe(conn, single["id"]) for single in singles if single["id"] != result["id"]]
    if also:
        result["also_changed"] = also
    if later:
        result["later_schedules"] = later
    return result


def move_following(conn: sqlite3.Connection, old_id: int, day: date, new_id: int, shift: timedelta) -> None:
    """day 이후의 완료 기록, 빠진 날, 따로 바꾼 일정을 새 반복으로 옮긴다."""
    for table in ("completions", "skips"):
        where = f"FROM {table} WHERE schedule_id = ? AND date >= ?"
        rows = conn.execute(f"SELECT date {where}", (old_id, day.isoformat())).fetchall()
        conn.execute(f"DELETE {where}", (old_id, day.isoformat()))
        moved = [(new_id, (to_date(row["date"]) + shift).isoformat()) for row in rows]
        conn.executemany(f"INSERT INTO {table} VALUES (?, ?)", moved)
    for single in singles_of(conn, old_id, day):
        original = (to_date(single["series_date"]) + shift).isoformat()
        save(conn, {**single, "series_id": new_id, "series_date": original})


def tidy(conn: sqlite3.Connection, item: dict) -> None:
    """반복 규칙이 바뀌어 더는 없는 날의 기록과, 그날을 따로 바꾼 일정을 지운다."""
    for table in ("completions", "skips"):
        rows = conn.execute(f"SELECT date FROM {table} WHERE schedule_id = ?", (item["id"],)).fetchall()
        stale = [(item["id"], row["date"]) for row in rows if not in_pattern(item, to_date(row["date"]))]
        conn.executemany(f"DELETE FROM {table} WHERE schedule_id = ? AND date = ?", stale)
    for single in singles_of(conn, item["id"]):
        if not in_pattern(item, to_date(single["series_date"])):
            remove(conn, single["id"])


def same_name(old: dict, new: dict) -> bool:
    """게임과 제목이 같은지 본다. 띄어쓰기와 대소문자는 무시하고, 게임은 줄인 이름도 같게 본다(메이플, 메이플스토리)."""
    old_game, new_game, old_title, new_title = (
        "".join(text.split()).casefold() for text in (old["game"], new["game"], old["title"], new["title"])
    )
    # "카제로스"와 "카제로스 레이드"는 같은 일로 본다
    old_title, new_title = (title.removesuffix("레이드") or title for title in (old_title, new_title))
    return old_title == new_title and (old_game in new_game or new_game in old_game)


def covers(old: dict, new: dict) -> bool:
    """새 일정의 모든 날이 이미 있는 일정에 같은 시각으로 들어 있는지 본다."""
    first = to_date(new["date"])
    if old["time"] != new["time"]:
        return False
    if new["repeat"] == "none":
        return bool(days_between(old, first, first))
    if old["repeat"] == "none" or STEP[new["repeat"]] % STEP[old["repeat"]] or not in_pattern(old, first):
        return False
    return not old["repeat_end"] or bool(new["repeat_end"] and new["repeat_end"] <= old["repeat_end"])


def find_overlap(conn: sqlite3.Connection, new: dict) -> dict | None:
    """새 일정과 게임, 제목이 같은 일정이 있으면, 추가하지 않은 까닭과 그 일정을 준다."""
    named = [item for item in get_all(conn) if same_name(item, new)]
    same = [item for item in named if covers(item, new)]
    if same:
        first = to_date(new["date"])
        shown = [
            on_day(conn, item, first if days_between(item, first, first) else nearest_day(item, MIN_DAY, MAX_DAY))
            for item in same
        ]
        message = "추가하지 않았다. 똑같은 일정이 이미 있다고 사용자에게 알린다."
        if new["memo"] and all(item["memo"] != new["memo"] for item in same):
            message += " 메모만 다르니, 기존 일정의 메모를 새 내용으로 바꿀지도 묻는다."
        return {
            "status": "already_exists",
            "message": message,
            "schedules": shown,
        }
    # 이미 지났거나 끝낸 일정은 새 일정과 헷갈릴 일이 없으니 묻지 않는다
    left = [on_day(conn, item, day) for item in named if (day := nearest_day(item, today(), MAX_DAY))]
    left = [row for row in left if not (row["done"] and row["repeat"] == "none")]
    if not left:
        return None
    return {
        "status": "similar_exists",
        "message": "아직 추가하지 않았다. 게임과 내용이 같고 날짜, 시각, 반복이 다른 일정이 있다. 기존 일정이 언제인지 알려 주고, "
        "그 일정을 변경할지 새로 하나 더 추가할지 사용자에게 묻는다. 답을 듣기 전에는 아무 도구도 부르지 않는다.",
        "schedules": left,
    }


def squeeze(text: str) -> str:
    return "".join(text.split()).casefold()


def look_alikes(conn: sqlite3.Connection, item: dict, day: date | None = None) -> list[dict]:
    """사용자가 item과 헷갈려 말할 수 있는 일정을 item까지 함께 준다. 게임이 같고 할 일이 같거나 둘 다 레이드인 것이다.

    day를 넣으면 그날 아직 끝내지 않은 일정만 본다. 하나의 반복에서 나뉜 일정은 같은 일정이라 넣지 않는다.
    """

    def root(one: dict) -> int:
        return one["family"] or one["id"]

    def is_raid(one: dict) -> bool:
        return squeeze(one["title"]).endswith("레이드")

    mine = root(item)
    found = []
    for other in get_all(conn):
        old, new = squeeze(other["game"]), squeeze(item["game"])
        alike = same_name(other, item) or ((old in new or new in old) and is_raid(other) and is_raid(item))
        if not alike or root(other) == mine:
            continue
        near = nearest_day(other, day or today(), day or MAX_DAY)
        if near is None:
            continue
        row = on_day(conn, other, near)
        if not row["done"] or (day is None and other["repeat"] != "none"):
            found.append(row)
    if not found:
        return []
    near = day or nearest_day(item, today(), MAX_DAY) or nearest_day(item, MIN_DAY, MAX_DAY)
    return [on_day(conn, item, near), *found]


def is_short_for(word: str, game: str) -> bool:
    """줄여 부른 게임 이름인지 본다. 로아 → 로스트아크, 던파 → 던전앤파이터"""
    letters = iter(squeeze(game))
    return squeeze(game)[:1] == word[:1] and all(letter in letters for letter in word)


def tells_apart(words: str, rows: list[dict]) -> bool:
    """사용자의 말에서 모든 후보에 똑같이 맞는 부분을 빼고도, 하나를 가리키는 말이 남는지 본다."""
    left = words.casefold()
    names = [set(f"{row['game']} {row['title']}".casefold().split()) for row in rows]
    shared = set.intersection(*names) | {"게임", "레이드", "일정", "할 일", "할일", "제목", "이름", "메모"}
    for word in sorted(shared, key=len, reverse=True):
        left = left.replace(word, " ")
    # 줄여 부른 게임 이름도 구분에 도움이 되지 않는다
    games = [row["game"] for row in rows]
    left = " ".join(w for w in left.split() if len(w) < 2 or not all(is_short_for(w, game) for game in games))
    if len({row["date"] for row in rows}) == 1:  # 날짜가 모두 같으면 날짜를 말해도 구분되지 않는다
        dates = (
            r"\d{4}-\d\d-\d\d|\d+\s*월\s*\d+\s*일|\d+\s*일|오늘|내일|모레|(이번|다음|다다음)\s*주|[월화수목금토일]요일"
        )
        left = re.sub(dates, " ", left)
    rest = re.sub(r"[^0-9a-z가-힣]", " ", left).split()
    return any(not re.fullmatch(r"[은는이가을를의만도에로과와거것건]+", word) for word in rest)


def ask_which(conn: sqlite3.Connection, item: dict, words: str, day: date | None = None) -> dict | None:
    """비슷한 일정이 여럿인데 사용자가 어느 것인지 말하지 않았으면, 아무것도 바꾸지 않고 후보를 준다."""
    rows = look_alikes(conn, item, day)
    if not rows or tells_apart(words, rows):
        return None
    return {
        "status": "ambiguous",
        "message": "아무것도 바꾸지 않았다. 비슷한 일정이 여러 개다. 날짜와 시각을 알려 주고 어느 것인지 사용자에게 묻는다. "
        "사용자가 이미 말했을 때만 그 말을 which_said에 그대로 넣어 다시 부른다.",
        "schedules": sorted(rows, key=lambda row: (row["date"], row["time"] == "", row["time"], row["id"])),
    }


@server.tool()
def add_schedule(
    game: str,
    title: str,
    date: str,
    time: str = "",
    memo: str = "",
    repeat: Repeat = "none",
    repeat_end: str = "",
    add_anyway: bool = False,
    *,
    game_said: str,
    date_said: str,
    plain_title_ok: bool = False,
) -> dict:
    """새 게임 일정을 추가한다. 레이드 약속, 이벤트 마감, 점검, 출시일, 매일 숙제 등을 기억해 달라고 할 때 쓴다.

    game은 게임 이름, title은 할 일이다. 예: game="로스트아크", title="카제로스 레이드"
    date_said에는 사용자가 날짜를 가리켜 말한 낱말을 그대로 옮긴다. 예: "금요일", "이번 주 토요일", "내일", "매일"
    사용자가 날짜를 말하지 않았으면 빈 글자를 넣는다. "이번 주", "주말", "다음 달"처럼 며칠인지 불분명하면 먼저 묻는다.
    요일만 말하면(예: "금요일") 오늘 이후 가장 가까운 그 요일이다. 서버가 date와 맞는지 확인한다.
    date를 계산하기 어려우면 비워도 된다. 그러면 서버가 date_said로 계산한다.
    레이드는 title에 어떤 레이드인지까지 넣는다. 사용자가 "레이드"라고만 했으면 추가하기 전에 어떤 레이드인지 묻는다.
    게임, 레이드 이름, 날짜 중 모르는 것은 나누어 묻지 말고 한 번에 묻는다. 레이드 이름을 지어내지 않는다.
    사용자가 이름을 모르거나 "그냥 레이드로 해줘"라고 답했을 때만 title="레이드", plain_title_ok=true로 한다.
    난이도, 파티원, 준비물, 장소 같은 세부 정보는 title이 아니라 memo에 짧게 넣는다. 예: memo="하드, 길드 파티"
    세부 정보를 말하지 않았으면 memo를 비우고, 따로 묻지 않는다.
    date는 YYYY-MM-DD, time은 24시간제 HH:MM이다. 시각을 모르면 time을 비운다.
    repeat는 하루만 있는 일정이면 "none", 매일이면 "daily", 매주면 "weekly"이다.
    반복 일정의 date는 시작일이다. weekly는 date와 같은 요일마다 반복한다. 예: 매주 토요일이면 date에 토요일을 넣는다.
    매주 여러 요일이면 요일마다 하나씩 추가한다. repeat_end는 반복의 마지막 날이고, 끝이 없으면 비운다.

    사용자가 게임 이름을 말하지 않았으면 이 도구를 부르지 말고 어느 게임인지 먼저 물어본다. 예: "레이드 추가해줘"
    game_said에는 사용자가 게임을 가리켜 말한 낱말을 그대로 옮긴다. 예: 사용자가 "로아 레이드"라고 했으면
    game="로스트아크", game_said="로아". 사용자가 말하지 않았으면 지어내지 말고 빈 글자를 넣는다. 그러면 추가되지 않는다.
    전에 등록한 일정이나 제목을 보고 게임을 짐작하지 않는다. 날짜도 모르면 게임과 함께 한 번에 묻는다. 반복 시작일을 말하지 않으면 오늘 이후 첫 날로 한다.

    추가하기 전에 search_schedule로 그 게임의 일정을 찾는다. 뜻이 같은 일정이 있으면 그 game과 title을 그대로 쓴다.
    겹치는 일정이 있으면 추가하지 않고 status로 알려 준다.
    - already_exists: 똑같은 일정이 이미 있다. 사용자에게 그렇게 안내한다.
    - similar_exists: 날짜나 시각만 다른 일정이 있다. 기존 일정을 변경할지, 하나 더 추가할지 사용자에게 묻는다.
      변경한다고 하면 update_schedule을, 하나 더 추가한다고 하면 add_anyway=true로 이 도구를 다시 쓴다.
    add_anyway는 사용자가 하나 더 추가하겠다고 답했을 때, 또는 "월, 수, 금"처럼 여러 날을 한 번에 말했을 때만 true로 한다.
    add_anyway가 true여도 똑같은 일정은 추가되지 않는다.
    """
    if not game_said.strip():
        raise ToolError("사용자가 게임 이름을 말하지 않았습니다. 추가하지 않았습니다. 어느 게임인지 사용자에게 물어보세요.")
    check_game(game_said, title)
    if is_plain_raid(title, game, game_said) and not plain_title_ok:
        raise ToolError(
            "추가하지 않았습니다. 어떤 레이드인지 사용자에게 물어보세요. 예: 카제로스 레이드. "
            "사용자가 이미 이름 없이 등록해 달라고 답했을 때만 plain_title_ok를 true로 하세요."
        )
    item = {
        "game": check_game(game, title),
        "title": check_text("title", title),
        "date": check_date(date if date.strip() else date_from_words(date_said, repeat)),
        "time": check_time(time),
        "memo": memo.strip(),
        "repeat": repeat,
        "repeat_end": check_date(repeat_end) if repeat_end.strip() else "",
    }
    check_repeat(item)
    check_said_date(date_said, to_date(item["date"]), repeat)
    with connect() as conn:
        overlap = find_overlap(conn, item)
        if overlap and not (add_anyway and overlap["status"] == "similar_exists"):
            return overlap
        return describe(conn, insert(conn, item))


@server.tool()
def update_schedule(
    id: int,
    on_date: str = "",
    scope: Scope = "one",
    game: str | None = None,
    title: str | None = None,
    date: str | None = None,
    time: str | None = None,
    memo: str | None = None,
    repeat: Repeat | None = None,
    repeat_end: str | None = None,
    which_said: str = "",
    date_said: str = "",
) -> dict:
    """이미 있는 게임 일정의 이름, 날짜, 시각, 메모, 반복을 바꾼다. 일정을 미루거나 당길 때도 쓴다.

    which_said에는 사용자가 어느 일정인지 가리켜 말한 낱말을 그대로 옮긴다. 예: "낮 12시", "카제로스", "둘 다"
    말하지 않았으면 지어내지 말고 비운다. 비슷한 일정이 여럿이면 status가 ambiguous로 오니, 그때 사용자에게 묻는다.
    id를 모르면 먼저 search_schedule로 찾는다. 바꿀 항목만 넣고, 넣지 않은 항목은 그대로 둔다.
    할 일만 바꾸려면 title만, 난이도나 파티원 같은 세부 정보만 바꾸려면 memo만 넣는다.
    memo는 통째로 바뀐다. 있던 메모에 덧붙이려면 있던 내용과 새 내용을 함께 넣는다.
    time, memo, repeat_end를 지우려면 빈 글자 ""를 넣는다. 완료 표시는 complete_schedule로 바꾼다.
    repeat는 "none"(하루만), "daily"(매일), "weekly"(매주)이다.

    반복 일정은 on_date에 바꿀 일정의 지금 날짜(바꾸기 전 날짜, YYYY-MM-DD)를 넣고 scope를 고른다.
    - scope="one": 그날만 바꾼다. "이번 주만 10시로 바꿔줘"처럼 말하거나 범위를 말하지 않으면 이것을 쓴다.
    - scope="following": 그날과 그 이후를 모두 바꾼다. "이번 주부터 계속", "앞으로 전부"라고 할 때만 쓴다.
    following에서 on_date를 비우면 오늘부터 바꾼다. "이번 주부터", "다음 주부터"면 그 주 월요일을 넣어도 된다.
    어느 쪽이든 on_date보다 앞선 일정은 바뀌지 않는다. 처음부터 전부 바꾸려면 on_date에 repeat_start를 넣는다.
    date는 on_date의 일정을 옮길 새 날짜다. 날짜를 옮기지 않으면 넣지 않는다.
    date를 넣을 때는 date_said에 사용자가 새 날짜를 가리켜 말한 낱말을 그대로 옮긴다. 예: "토요일로", "하루 미뤄"
    repeat와 repeat_end는 following일 때만 바꿀 수 있다.
    결과의 also_changed는 전에 하루만 따로 바꿨던 일정이며, 이번에 함께 바뀐 것이다.
    결과에 later_schedules가 있으면 전에 나누어 둔 뒷부분이라 아직 안 바뀐 것이다. 그것도 바꿀지 사용자에게 묻는다.
    """
    changes = {}
    if game is not None:
        changes["game"] = check_text("game", game)
    if title is not None:
        changes["title"] = check_text("title", title)
    if date is not None:
        changes["date"] = check_date(date)
        check_said_date(date_said, to_date(changes["date"]), moving=True)
    if time is not None:
        changes["time"] = check_time(time)
    if memo is not None:
        changes["memo"] = memo.strip()
    if repeat is not None:
        changes["repeat"] = repeat
    if repeat_end is not None:
        changes["repeat_end"] = check_date(repeat_end) if repeat_end.strip() else ""
    if not changes:
        raise ToolError("바꿀 항목을 하나 이상 넣으세요.")
    with connect() as conn:
        if unclear := ask_which(conn, get(conn, id), which_said):
            return unclear
        item, day = find_target(conn, id, on_date, scope)
        if changes.get("repeat") == "none":
            changes.setdefault("repeat_end", "")
        if item["repeat"] == "none":
            return change_plain(conn, item, changes)
        if scope == "one":
            return change_one(conn, item, day, changes)
        return change_following(conn, item, day, changes)



@server.tool()
def delete_schedule(
    id: int, on_date: str = "", scope: Scope | None = None, which_said: str = "", preview: bool = False
) -> dict:
    """게임 일정을 완전히 지운다. 되돌릴 수 없다. 취소되었거나 잘못 넣은 일정에만 쓴다.

    일정을 끝냈다는 말이면 지우지 말고 complete_schedule을 쓴다.
    id를 모르면 먼저 search_schedule로 찾는다. 여러 일정을 지워 달라고 했으면 일정마다 한 번씩 부른다.
    which_said에는 사용자가 어느 일정인지 가리켜 말한 낱말을 그대로 옮긴다. 예: "낮 12시", "카제로스", "둘 다"
    말하지 않았으면 지어내지 말고 비운다. 비슷한 일정이 여럿이면 status가 ambiguous로 오니, 그때 사용자에게 묻는다.

    반복 일정과 changed_from이 있는 일정은 scope를 꼭 넣는다. scope가 없으면 지우지 않고 거절한다.
    - "전부", "다", "모두", "앞으로 전부", "이제 안 해": 범위를 이미 말한 것이니 다시 묻지 않는다.
      scope="following"으로 하고 on_date를 비운다. 그러면 오늘 이후가 모두 지워진다.
    - "다음 주부터 안 해"처럼 시작하는 날을 말하면: scope="following", on_date에 그날(YYYY-MM-DD)을 넣는다.
      그날 일정이 없으면 그 뒤 첫 일정부터 지워진다. 다음 주부터면 다음 주 월요일을 넣는다.
    - "이번 주는 빼 줘", "다음 주만 지워줘", "오늘 것만"처럼 하루를 말하면: scope="one", on_date에 그 일정의 날짜를 넣는다.
      "부터"나 "앞으로"가 없고 "만"이나 "빼 줘"가 있으면 언제나 one이다. following으로 하면 안 된다.
    - "레이드 지워줘"처럼 범위를 전혀 말하지 않으면: scope를 스스로 고르지 말고 사용자에게 한 번만 물어본다.
    changed_from이 있는 일정과 원래 반복은 사용자에게 하나의 일정이다. 둘 중 어느 것인지 묻지 않는다.
    following은 하루만 따로 바꾼 일정까지 함께 지우므로, 둘 중 하나의 id로 한 번만 부르면 된다.
    on_date보다 앞선 일정과 완료 기록은 남는다. 지난 기록까지 지우려면 on_date에 repeat_start를 넣는다.
    결과에 later_schedules가 있으면 전에 나누어 둔 뒷부분이라 아직 남아 있는 것이다. "전부"라고 했으면 그 id로도 부르고, 아니면 그것도 지울지 묻는다.
    preview를 true로 하면 지우지 않고, 무엇이 지워질지만 보여 준다.
    """
    with connect() as conn:
        # 반복에서 하루만 따로 바꾼 일정도, 그날만인지 이후 전부인지 알 수 없으므로 함께 거절한다
        target = get(conn, id)
        if unclear := ask_which(conn, target, which_said):
            return unclear
        in_series = conn.execute("SELECT 1 FROM schedules WHERE id = ?", (target["series_id"],)).fetchone()
        if scope is None and (target["repeat"] != "none" or in_series):
            raise ToolError(
                "반복 일정이라 지울 범위가 필요합니다. 아직 지우지 않았습니다. "
                "사용자가 범위를 말하지 않았으면 다시 부르지 말고, 하루만 지울지 앞으로 전부 지울지 물어보세요."
            )
        item, day = find_target(conn, id, on_date, scope or "one", deleting=True)
        deleted = on_day(conn, item, day)
        for single in singles_of(conn, item["id"], day):
            if single["series_date"] == day.isoformat():  # 따로 바꾼 날이면 바뀐 내용으로 보여 준다
                deleted.update({name: single[name] for name in ("game", "title", "time", "memo")})
        if preview:
            result = {"preview": deleted, "scope": "one" if item["repeat"] == "none" else scope}
            later = later_parts(conn, item, day) if result["scope"] == "following" else []
            return {**result, "later_schedules": later} if later else result
        if item["repeat"] == "none":
            remove(conn, item["id"])
            return {"deleted": deleted}
        if scope == "one":
            conn.execute("INSERT INTO skips VALUES (?, ?)", (item["id"], day.isoformat()))
            conn.execute("DELETE FROM completions WHERE schedule_id = ? AND date = ?", (item["id"], day.isoformat()))
            remove_if_empty(conn, item["id"])
            return {"deleted": deleted, "scope": scope}
        later = later_parts(conn, item, day)
        if day == to_date(item["date"]):
            for single in singles_of(conn, item["id"]):
                remove(conn, single["id"])
            remove(conn, item["id"])
        else:
            shorter = {**item, "repeat_end": (day - timedelta(days=1)).isoformat()}
            save(conn, shorter)
            tidy(conn, shorter)
            remove_if_empty(conn, item["id"])
        result = {"deleted": deleted, "scope": scope}
        return {**result, "later_schedules": later} if later else result


@server.tool()
def complete_schedule(id: int, date: str = "", done: bool = True, which_said: str = "") -> dict:
    """게임 일정을 완료로 표시한다. "레이드 끝냈어", "오늘 숙제 다 했어" 같은 말을 들으면 쓴다.

    id를 모르면 먼저 search_schedule로 찾는다. 완료를 취소하려면 done에 false를 넣는다.
    반복 일정은 date(YYYY-MM-DD) 하루만 완료되고 다른 날짜는 그대로 남는다.
    date를 비우면 반복 일정은 오늘, 하루짜리 일정은 그 일정의 날짜로 한다.
    which_said에는 사용자가 어느 일정인지 가리켜 말한 낱말을 그대로 옮긴다. 예: "낮 12시", "카제로스", "둘 다"
    말하지 않았으면 지어내지 말고 비운다. 비슷한 일정이 여럿이면 status가 ambiguous로 오니, 그때 사용자에게 묻는다.
    """
    with connect() as conn:
        item = get(conn, id)
        if date.strip():
            day = to_date(check_date(date))
        elif item["repeat"] == "none":
            day = to_date(item["date"])
        else:
            day = today()
        require_day(conn, item, day)
        # 오늘이나 지난 날의 일을 끝냈다고 하면, 다른 날의 일정과는 헷갈리지 않는다
        if done and (unclear := ask_which(conn, item, which_said, day if day <= today() else None)):
            return unclear
        if done:
            conn.execute("INSERT OR IGNORE INTO completions VALUES (?, ?)", (id, day.isoformat()))
        else:
            conn.execute("DELETE FROM completions WHERE schedule_id = ? AND date = ?", (id, day.isoformat()))
        return on_day(conn, item, day)


@server.tool()
def search_schedule(words: list[str] | None = None, start: str = "", end: str = "") -> dict:
    """게임 일정을 낱말이나 기간으로 찾는다. 변경, 삭제, 완료할 일정의 id를 알아낼 때도 쓴다.

    words는 게임 이름, 제목, 메모에서 찾으며 하나라도 들어 있으면 나온다.
    뜻이 비슷한 낱말을 함께 넣는다. 예: ["로스트아크", "로아"]
    start와 end는 YYYY-MM-DD이고 두 날을 모두 포함한다. 다음 주나 지난달 일정은 이 둘만 넣어 찾는다.
    start와 end를 모두 넣으면(1년까지) 반복 일정이 날짜마다 하나씩 나온다.
    그렇지 않으면 반복 일정은 오늘 이후 가장 가까운 날짜로 한 번만 나온다. id만 필요하면 기간을 비운다.
    하루만 따로 바꾼 일정은 별도 id로 나오고 changed_from에 원래 반복의 id와 날짜가 있다.
    아무것도 넣지 않으면 모든 일정이 나온다. 결과는 100개까지이고 total은 찾은 전체 개수다.
    """
    first = to_date(check_date(start)) if start.strip() else MIN_DAY
    last = to_date(check_date(end)) if end.strip() else MAX_DAY
    if first > last:
        raise ToolError("start가 end보다 늦습니다.")
    keys = [word.strip().casefold() for word in words or [] if word.strip()]
    pairs = []
    with connect() as conn:
        for item in get_all(conn):
            text = f"{item['game']}\n{item['title']}\n{item['memo']}".casefold()
            if keys and not any(key in text for key in keys):
                continue
            if (last - first).days < MAX_EXPAND_DAYS:
                pairs += [(item, day) for day in days_between(item, first, last)]
            elif day := nearest_day(item, first, last):
                pairs.append((item, day))
        found = [on_day(conn, item, day) for item, day in sorted(pairs, key=order)[:MAX_RESULTS]]
    return {"total": len(pairs), "schedules": found}


@server.tool()
def today_schedule() -> dict:
    """오늘의 게임 일정을 모두 본다. "오늘 뭐 해야 해?", "오늘 레이드 있어?" 같은 질문에 쓴다.

    오늘 돌아온 매일, 매주 반복 일정도 나온다. 완료한 일정도 함께 나오며 done으로 구분한다.
    """
    day = today()
    with connect() as conn:
        found = between(conn, day, day)
    return {"today": day.isoformat(), "weekday": WEEKDAYS[day.weekday()], "schedules": found}


@server.tool()
def week_schedule() -> dict:
    """이번 주(월요일부터 일요일까지)의 게임 일정을 모두 본다. "이번 주 일정 알려 줘" 같은 질문에 쓴다.

    반복 일정은 날짜마다 하나씩 나오고, done은 그 날짜의 완료 여부다.
    이미 지난 요일과 완료한 일정도 함께 나온다. 다른 주의 일정은 search_schedule에 기간을 넣어 찾는다.
    """
    day = today()
    monday = day - timedelta(days=day.weekday())
    sunday = monday + timedelta(days=6)
    with connect() as conn:
        found = between(conn, monday, sunday)
    return {"today": day.isoformat(), "start": monday.isoformat(), "end": sunday.isoformat(), "schedules": found}


if __name__ == "__main__":
    server.run()
