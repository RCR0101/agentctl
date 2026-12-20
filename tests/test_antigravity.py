import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agentctl import tmux
from agentctl.adapters import antigravity as ag
from agentctl.adapters.base import ControlError
from agentctl.daemon.bus import Bus
from agentctl.daemon.registry import Registry

NOW = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
MAIN, SUB = "aaaa1111-0000", "bbbb2222-0000"
MENU = """
 Run this command?
   touch probe.txt
 {0} 1. Yes, allow once
 {1} 2. Yes, and always allow 'touch' in this conversation
 {2} 3. No, and tell Antigravity what to do differently
"""


def menu(at: int) -> str:
    return MENU.format(*(">" if i == at else " " for i in range(3)))


def line(n: int, typ: str, **kw: Any) -> str:
    base = {"step_index": n, "type": typ, "status": "DONE", "created_at": NOW}
    return json.dumps(base | kw) + "\n"


def write_log(root: Path, cid: str, lines: list[str]) -> None:
    logs = root / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text("".join(lines))


def set_steps(root: Path, *steps: tuple[int, int]) -> None:
    (root / "conversations").mkdir(exist_ok=True)
    db = sqlite3.connect(root / "conversations" / f"{MAIN}.db")
    db.executescript(
        "DROP TABLE IF EXISTS steps;"
        "CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER);"
    )
    db.executemany("INSERT INTO steps VALUES (?,?,?)", [(i, *s) for i, s in enumerate(steps)])
    db.commit()
    db.close()


@pytest.fixture
def setup(tmp_path: Path) -> tuple[ag.AntigravityAdapter, Registry, Path]:
    """Shaped like agy 1.6.1's files (docs/formats.md), trimmed to what agentctl reads."""
    db = sqlite3.connect(tmp_path / "conversation_summaries.db")
    db.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, "
        "workspace_uris TEXT, parent_conversation_id TEXT, step_count INTEGER)"
    )
    uri = json.dumps(["file:///w/my%20proj"])
    rows = [(MAIN, "", uri, "", 6), (SUB, "", uri, MAIN, 2), ("never-used", "", uri, "", 0)]
    db.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", rows)
    db.commit()
    db.close()
    request = "<USER_REQUEST>\nfix the bug\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n"
    calls = [
        {"name": "edit_file", "args": {"Path": "/w/a.py", "Target": "x"}},
        {"name": "run_command", "args": {"CommandLine": "pytest", "toolSummary": "t"}},
    ]
    stamp = f"Created At: {NOW}\nCompleted At: {NOW}\n"
    write_log(tmp_path, MAIN, [
        line(0, "USER_INPUT", content=request),
        line(1, "PLANNER_RESPONSE", tool_calls=calls, input_tokens=100, cache_read_tokens=900),
        line(2, "GENERIC", content=stamp + "OK"),
        line(3, "GENERIC", status="ERROR", error="exit 1", content=stamp),
        "not json\n",
        line(4, "SYSTEM_MESSAGE", content="reminder"),
        line(5, "PLANNER_RESPONSE", content="Fixed."),
    ])  # fmt: skip
    write_log(tmp_path, SUB, [
        line(0, "USER_INPUT", content="look around"),
        line(1, "PLANNER_RESPONSE", content="Looked."),
    ])  # fmt: skip
    reg = Registry(Bus())
    a = ag.AntigravityAdapter(reg, root=tmp_path)
    a.read_summaries(startup=True)
    return a, reg, tmp_path


def test_transcript(setup: tuple[ag.AntigravityAdapter, Registry, Path]) -> None:
    _, reg, _ = setup
    assert set(reg.sessions) == {MAIN}  # subagents fold into their parent; unused ones are skipped
    s = reg.sessions[MAIN]
    assert s.title == "fix the bug" and s.cwd == "/w/my proj"
    assert s.context_tokens == 1000  # cached tokens count
    evs = [(e.kind, e.payload.get("text") or e.payload.get("summary")) for e in reg.events[MAIN]]
    assert evs == [
        ("message", "fix the bug"), ("tool_call", "/w/a.py"), ("tool_call", "pytest"),
        ("tool_result", "OK"), ("tool_result", "exit 1"), ("message", "Fixed."),
        ("message", "Looked."),
    ]  # fmt: skip
    ids = [e.payload.get("id") or e.payload.get("tool_use_id") for e in reg.events[MAIN]]
    assert ids[1:5] == ["1.0", "1.1", "1.0", "1.1"]  # results matched to calls in order
    assert reg.events[MAIN][4].payload["is_error"]
    assert reg.events[MAIN][6].payload["agent_id"] == SUB


@pytest.mark.parametrize(
    "steps,age,want",
    [
        ([(132, 9), (15, 3)], 0, "awaiting_approval"),
        ([(15, 8)], 0, "working"),  # generating
        ([(132, 3), (15, 3)], 5, "working"),  # tool done, model thinking about it
        ([(132, 3), (15, 3)], ag.THINKING + 1, "awaiting_input"),
        ([(15, 3)], 0, "awaiting_input"),
        ([(17, 3), (14, 3)], 0, "awaiting_input"),  # died on a quota error
        ([(132, 6)], 0, "awaiting_input"),  # canceled
        ([], 0, "awaiting_input"),
    ],
)
def test_step_status(steps: list[tuple[int, int]], age: float, want: str) -> None:
    assert ag.step_status(steps, age) == want


def test_status_follows_the_process(setup: tuple[ag.AntigravityAdapter, Registry, Path]) -> None:
    a, reg, root = setup
    s = reg.sessions[MAIN]
    set_steps(root, (14, 3), (15, 3), (132, 9))
    a.sync_all()
    assert s.status == "idle" and not s.controllable  # nothing has it open
    a.holders, a.panes = {MAIN: 7}, {7: ("/s", "%3")}
    a.sync_all()
    assert s.status == "awaiting_approval" and s.controllable and s.pending_approval
    a.holders = {MAIN: 7, "other": 7}  # one agy with two conversations open: which is on screen?
    a.sync_all()
    assert not s.controllable


def control(monkeypatch: pytest.MonkeyPatch, a: ag.AntigravityAdapter, screen: Any) -> list[str]:
    pressed: list[str] = []

    async def verified(sid: str) -> tuple[str, str]:
        return "/s", "%3"

    async def keys(sock: str, pane: str, *k: str) -> None:
        pressed.extend(k)

    async def capture(sock: str, pane: str) -> str:
        return str(screen(pressed))

    monkeypatch.setattr(a, "verified", verified)
    monkeypatch.setattr(tmux, "keys", keys)
    monkeypatch.setattr(tmux, "capture", capture)
    return pressed


def test_approve_confirms_only_what_is_highlighted(
    setup: tuple[ag.AntigravityAdapter, Registry, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, _, root = setup
    set_steps(root, (132, 9))
    pressed = control(monkeypatch, a, lambda keys: menu(keys.count("Down")))
    assert asyncio.run(a.approve(MAIN, None, True)) == "1. Yes, allow once"
    assert pressed == ["Enter"]
    pressed.clear()
    assert asyncio.run(a.approve(MAIN, None, False)).startswith("3. No, and tell")
    assert pressed == ["Down", "Down", "Enter"]


@pytest.mark.parametrize("screen", ["no menu here", menu(0), menu(9)])
def test_approve_never_presses_enter_blind(
    setup: tuple[ag.AntigravityAdapter, Registry, Path],
    monkeypatch: pytest.MonkeyPatch,
    screen: str,
) -> None:
    """No menu, a highlight that doesn't move, or no visible highlight: refuse."""
    a, _, root = setup
    set_steps(root, (132, 9))
    pressed = control(monkeypatch, a, lambda keys: screen)
    with pytest.raises(ControlError):
        asyncio.run(a.approve(MAIN, 2, True))
    assert "Enter" not in pressed


def test_send_refuses_at_a_prompt(
    setup: tuple[ag.AntigravityAdapter, Registry, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, _, root = setup
    set_steps(root, (132, 9))
    pressed = control(monkeypatch, a, lambda keys: menu(0))
    with pytest.raises(ControlError, match="waiting for approval"):
        asyncio.run(a.send(MAIN, "1"))
    assert pressed == []


def test_usage() -> None:
    bucket = {"window": "weekly", "remaining_fraction": 0.124, "reset_time": NOW}
    got = ag.parse_usage({"groups": [{"buckets": [bucket, {"window": "5h"}]}]})
    assert got and [(w["name"], w["used_percent"]) for w in got["windows"]] == [("week", 87.6)]
    assert ag.parse_usage({}) is None


def test_menu_is_seen_through_its_colours(
    setup: tuple[ag.AntigravityAdapter, Registry, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """agy colours the keys and the words of its quota menu separately; Enter there would pick
    "Upgrade your plan"."""
    from agentctl.daemon import server

    a, reg, _ = setup
    styled = (
        "> Upgrade your plan\n\x1b[2mKeyboard: \x1b[0m\x1b[38;5;12m↑/↓\x1b[0;2m Navigate\x1b[0m"
    )
    control(monkeypatch, a, lambda keys: styled)

    async def screen(sock: str, pane: str) -> str:
        return styled

    monkeypatch.setattr(server, "screen", screen)
    srv = server.Server(reg, None, None, None, None, a)  # type: ignore[arg-type]
    with pytest.raises(server.RpcError, match="menu open"):
        asyncio.run(srv.refuse_if_menu(a, MAIN))


def test_agent_titles_do_not_pile_up() -> None:
    from agentctl.models import agent_title

    assert agent_title("Agent: Agent: x") == agent_title("x") == "Agent: x"
