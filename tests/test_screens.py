"""Whole screens as text, compared with tests/screens/*.txt, so a layout change shows up as a
readable diff. After an intended one: UPDATE_SCREENS=1 uv run pytest tests/test_screens.py"""

import asyncio
import os
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_teams_tui import TeamFake
from test_tui import Fake, row, settled

from agentctl.team_models import Assignment
from agentctl.tui.diff import Diff, coloured

SCREENS = Path(__file__).parent / "screens"
SIZES = {"wide": (140, 34), "phone": (46, 34)}
DIFF = '''diff --git a/parser.py b/parser.py
--- a/parser.py
+++ b/parser.py
@@ -8,4 +8,5 @@ class Parser:
     """Turns a [line] into tokens."""
 
     def parse(self, line: str) -> list[str]:
-        return line.split(" ")
+        # quoted words stay whole
+        return shlex.split(line)
@@ -120,2 +121,2 @@ def main() -> None:
-    print(1)
+    print(2)
     return None
\\ No newline at end of file
'''


def check(app: Any, name: str) -> None:
    strips = app.screen._compositor.render_strips()
    text = "\n".join(s.text.rstrip() for s in strips).rstrip() + "\n"
    text = re.sub(r"\b\d\d:\d\d\b", "HH:MM", text)  # the local time zone's
    text = re.sub(r"\b(member|assignment|team)-[0-9a-f]{12}\b", r"\1-xxxxxxxxxxxx", text)
    file = SCREENS / f"{name}.txt"
    if os.environ.get("UPDATE_SCREENS"):
        SCREENS.mkdir(exist_ok=True)
        file.write_text(text)
    assert text == file.read_text(), f"{name} changed; see this file's docstring if intended"


def session(i: int, status: str, title: str, project: str, minutes: int, **more: Any) -> Any:
    at = datetime.now(UTC) - timedelta(minutes=minutes, seconds=30)
    source = ("claude_code", "codex", "opencode", "antigravity")[i % 4]
    r = row(f"{i:04d}aaaa", status, source, title)
    return r | {"last_activity": at.isoformat(), "project": project, "cwd": f"/w/{project}"} | more


class Desk(Fake):
    def __init__(self) -> None:
        super().__init__()
        said = {"kind": "assistant", "text": "All tests pass; the API is **unchanged**."}
        self.rows = [
            session(0, "awaiting_approval", "Refactor the parser", "api", 2),
            session(1, "working", "Upgrade Textual", "api", 3,
                    preview={"kind": "tool", "text": "Bash pytest -q"}),
            session(2, "awaiting_input", "Fix the flaky login test", "web", 12, preview=said,
                    unread=3, context_tokens=170_000, context_window=200_000,
                    context_window_exact=True),
            session(3, "idle", "A title that is much too long to fit beside the list's details",
                    "web", 130, queued=["then commit"]),
            session(4, "ended", "Old thing", "web", 600),
        ]  # fmt: skip

    async def rpc(self, method: str, **params: Any) -> Any:
        return self.rows if method == "ls" else await super().rpc(method, **params)

    async def follow(self, sid: str) -> AsyncIterator[dict[str, Any]]:
        def ev(kind: str, **payload: Any) -> dict[str, Any]:
            ts = "2026-10-15T12:00:00+00:00"
            return {"session_id": sid, "kind": kind, "ts": ts, "payload": payload}

        reply = "## Plan\n\nI **kept** the API.\n\n- one\n- two\n\n```python\nx = 1\n```\n\nDone."
        yield {
            "session": next(r for r in self.rows if r["id"] == sid),
            "events": [
                ev("message", role="user", text="Please split the lexer out"),
                ev("tool_call", id="a", name="Bash", summary="pytest -q"),
                ev("tool_result", tool_use_id="a", text="2 failed", is_error=True),
                ev("tool_call", id="b", name="Edit", summary="parser.py"),
                ev("message", role="assistant", text=reply),
            ],
        }
        await asyncio.Event().wait()


@pytest.mark.parametrize("size", SIZES)
def test_dashboard(size: str) -> None:
    async def run() -> None:
        app = Desk().watch(theme="agentctl")
        app.by_project = True
        async with app.run_test(size=SIZES[size]) as pilot:
            log = app.query_one("#log")
            await settled(pilot, lambda: len(log.children) == 4)
            check(app, f"{size}-list")
            await pilot.press("space")
            await settled(pilot, lambda: log.virtual_size.height > 5)
            check(app, f"{size}-transcript")
            await pilot.press("s", *"hello")
            await pilot.pause()
            check(app, f"{size}-reply")
            app.push_screen(Diff("~/w/api/parser.py", DIFF, coloured("parser.py", DIFF)))
            await pilot.pause()
            check(app, f"{size}-diff")

    asyncio.run(run())


@pytest.mark.parametrize("size", SIZES)
def test_teams(size: str, tmp_path: Path) -> None:
    fake = TeamFake(tmp_path)
    team = fake.teams.create({"name": "Release", "goal": "Ship it", "coordinator": "aaaa1111"})
    fake.teams.edit_member(
        team, {"session_id": "bbbb2222", "role": "Builder", "brief": "Build the parser"}
    )
    work = {"team_id": team.id, "run_id": "r", "member_id": team.workers[0].id,
            "session_id": "bbbb2222"}  # fmt: skip
    first = Assignment.model_validate(work | {"text": "Write the API", "status": "accepted"})
    later = Assignment.model_validate(
        work | {"text": "Build the UI", "status": "blocked", "after": [first.id]}
    )
    fake.teams.assignments = {a.id: a for a in (first, later)}

    async def run() -> None:
        app = fake.watch(start_teams=True, theme="agentctl")
        async with app.run_test(size=SIZES[size]) as pilot:
            await pilot.pause()
            check(app, f"{size}-teams")
            app.screen.query_one("#team-graph").focus()
            await pilot.press("down", "down")
            await pilot.pause()
            assert app.screen.worker()
            check(app, f"{size}-teams-worker")

    asyncio.run(run())


def test_diff_numbers_and_text_survive_highlighting() -> None:
    plain = [(ln.sign, ln.number, ln.text.plain) for ln in coloured("parser.py", DIFF)]
    assert plain[4:7] == [
        ("-", 11, '        return line.split(" ")'),
        ("+", 11, "        # quoted words stay whole"),
        ("+", 12, "        return shlex.split(line)"),
    ]
    assert plain[7:] == [
        ("@", 0, "def main() -> None:"),
        ("-", 120, "    print(1)"),
        ("+", 121, "    print(2)"),
        (" ", 122, "    return None"),
    ]
    assert coloured("x.unknown", DIFF)[4].text.plain == '        return line.split(" ")'
    assert coloured("a.py", "no changes since the last commit") == []
