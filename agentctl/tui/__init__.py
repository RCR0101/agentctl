"""`agentctl watch`: Textual dashboard. A thin client like the CLI: polls `ls` every second and
streams `follow` for the selected session. Below 80 columns it becomes a single pane
(list -> enter -> detail -> esc) with two-line cards, a compact header, tappable approval
buttons and a footer that only shows the keys that apply, for ~45 columns in Termius.

The transcript is one widget per entry, so text can be selected with the mouse (ctrl+c
copies), replies render as Markdown, and each run of tool calls folds into one line.
Desktop Enter opens the agent's terminal (ctrl-] d returns); Space opens a fullscreen
transcript, and Esc returns to the dashboard. Phone Enter opens the fullscreen transcript.
`n` starts a session, `o` adopts, `x` closes. Local review and delivery history use recorded
events and Git, without additional model calls."""

import asyncio
import contextlib
import dataclasses
import json
import os
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.geometry import Size
from textual.notifications import SeverityLevel
from textual.screen import ModalScreen, Screen
from textual.strip import Strip
from textual.suggester import Suggester
from textual.widget import Widget
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    DirectoryTree,
    Footer,
    Input,
    Markdown,
    OptionList,
    RadioButton,
    RadioSet,
    Static,
    TextArea,
)
from textual.widgets.button import ButtonVariant
from textual.widgets.directory_tree import DirEntry
from textual.widgets.option_list import Option
from textual.widgets.tree import TreeNode

from agentctl import HOME, SOCKET_PATH, STATE_DIR
from agentctl.cli import (
    age,
    cache_text,
    ctx_text,
    project_display,
    render,
    session_header,
    short_cwd,
    status_text,
    usage_text,
)
from agentctl.messages import message_key
from agentctl.models import short_id
from agentctl.tui.composer import ControlResult, Prompt
from agentctl.tui.diff import Diff, coloured
from agentctl.tui.presentation import GROUP_STYLE, group_heading, project_heading, row_text
from agentctl.tui.review import Review
from agentctl.tui.theme import AGENTCTL, STATUS_COLOURS, THEMES

THEME_FILE = STATE_DIR / "theme"  # the last theme picked with T or --theme
DEFAULT_THEME = AGENTCTL.name


def saved_theme() -> str:
    with contextlib.suppress(OSError):
        name = THEME_FILE.read_text().strip()
        if name in THEMES:
            return name
    return DEFAULT_THEME


REPLIES_FILE = STATE_DIR / "replies"  # quick replies under the send box, one per line
DEFAULT_REPLIES = [
    "continue",
    "yes, go ahead",
    "run the tests and fix what fails",
    "summarise what you changed",
]
LONG_TURN = 120  # seconds: a turn this long gets a "finished" toast
CACHE_WARN = 120  # seconds of prompt cache left when a waiting Claude session gets a warning
ARRIVAL_GRACE = 30  # seconds a sent message may stay out of a free agent's transcript
STALL = 10  # seconds without a finished poll before the watchdog restarts polling
RPC_TIMEOUT = 30
PASSING = 0.1  # seconds: moving through the list faster than this loads only where you stop


def quick_replies() -> list[str]:
    with contextlib.suppress(OSError):
        lines = [ln.strip() for ln in REPLIES_FILE.read_text().splitlines() if ln.strip()]
        if lines:
            return lines
    return DEFAULT_REPLIES


def nocase(bindings: list[Binding]) -> list[BindingType]:
    """Letter keys also work shifted or with caps lock on, and after a phone keyboard
    capitalises the first letter."""
    out: list[BindingType] = []
    for b in bindings:
        keys = b.key.split(",")
        upper = [k.upper() for k in keys if len(k) == 1 and k.islower() and k.upper() not in keys]
        out.append(dataclasses.replace(b, key=",".join(keys + upper)) if upper else b)
    return out


def name_of(r: dict[str, Any]) -> str:
    return str(r["title"] or short_cwd(r["cwd"]))


def sent_key(text: str) -> str:
    """Match the entire message, allowing terminal whitespace normalization."""
    return message_key(text)


def user_texts(evs: list[dict[str, Any]]) -> set[str]:
    return {
        sent_key(str(e["payload"].get("text", "")))
        for e in evs
        if e["kind"] == "message"
        and e["payload"].get("role") == "user"
        and not e["payload"].get("agent_id")
    }


GROUPS = [
    ("awaiting_approval", "NEEDS APPROVAL"),
    ("awaiting_input", "WAITING FOR INPUT"),
    ("working", "WORKING"),
    ("idle", "IDLE"),
    ("ended", "ENDED, last 24h"),
]
NARROW = 80
# Phone: (label, action) along the bottom of each page, and under its "more" (only what applies)
TAPBAR = {
    "list": [("+ new", "new"), ("search", "search"), ("unread", "digest"), ("more", "menu")],
    "session": [("‹ back", "leave"), ("reply", "send"), ("files", "files"),
                ("stop", "interrupt"), ("more", "menu")],
    "files": [("‹ back", "leave")],
}  # fmt: skip
TAPBAR_VARIANT: dict[str, ButtonVariant] = {
    "new": "primary", "send": "primary", "submit": "primary", "review": "warning",
}  # fmt: skip
MENU = {
    "list": [("teams", "teams"), ("search transcripts", "search"),
             ("commands", "command_palette"),
             ("group by project / by status", "toggle_projects"),
             ("show or hide ended (last 24h)", "toggle_ended"), ("filter", "filter"),
             ("bell + notifications on / off", "toggle_notify"), ("theme", "change_theme"),
             ("keys", "help"), ("quit", "quit")],
    "session": [("open its terminal", "attach"), ("review latest turn", "results"),
                ("commands", "command_palette"), ("queue a message for later", "later"),
                ("what you sent it", "history"), ("copy the last reply", "copy"),
                ("rename", "rename"), ("adopt into agentctl", "adopt"),
                ("hide (keep running)", "hide"), ("quit and hide", "close"),
                ("raw text / Markdown", "toggle_markdown"),
                ("keys", "help")],
    "files": [],
}  # fmt: skip

Rpc = Callable[..., Awaitable[Any]]
Follow = Callable[[str], AsyncIterator[dict[str, Any]]]


async def rpc(method: str, **params: Any) -> Any:
    try:
        async with asyncio.timeout(RPC_TIMEOUT):
            return await _rpc(method, **params)
    except TimeoutError:
        hint = "; check sent history before retrying" if method in ("send", "queue") else ""
        raise RuntimeError(
            f"{method}: daemon did not respond within {RPC_TIMEOUT}s{hint}"
        ) from None


async def _rpc(method: str, **params: Any) -> Any:
    reader, writer = await asyncio.open_unix_connection(str(SOCKET_PATH), limit=16 << 20)
    try:
        msg = {"id": 1, "method": method, "params": params}
        writer.write(json.dumps(msg).encode() + b"\n")
        await writer.drain()
        reply = json.loads(await reader.readline())
    finally:
        writer.close()
    if "error" in reply:
        raise RuntimeError(reply["error"]["message"])
    return reply["result"]


async def follow(sid: str) -> AsyncIterator[dict[str, Any]]:
    """First item: {"session", "events"} backlog; then one event per item."""
    reader, writer = await asyncio.open_unix_connection(str(SOCKET_PATH), limit=16 << 20)
    try:
        msg = {"id": 1, "method": "follow", "params": {"id": sid, "n": 200}}
        writer.write(json.dumps(msg).encode() + b"\n")
        await writer.drain()
        first = json.loads(await reader.readline())
        if "error" in first:
            raise RuntimeError(first["error"]["message"])
        yield first["result"]
        while line := await reader.readline():
            yield json.loads(line)["params"]
    finally:
        writer.close()


TOOL_KINDS = ("tool_call", "tool_result", "status_change")


class Sessions(OptionList):
    """Desktop clicks select a preview; Enter opens the agent. Phone taps open its page."""

    async def _on_click(self, event: events.Click) -> None:
        event.prevent_default()  # this handler explicitly owns the base class's click behavior
        if self.app.size.width < NARROW:
            await super()._on_click(event)
            return
        event.stop()
        index = event.style.meta.get("option")
        if index is not None and not self.get_option_at_index(index).disabled:
            self.highlighted = index

    def on_resize(self) -> None:
        if isinstance(self.app, Watch) and self.app.rows:
            self.app.rebuild()  # rows are laid out to the list's width

    def render_line(self, y: int) -> Strip:
        """ANSI themes can't tint the selected row, and its own colours (yellow, dim) can't be
        read on a solid one: there, the row is one plain colour."""
        strip = super().render_line(y)
        line = self.scroll_offset.y + y
        if not self.app.native_ansi_color or line >= len(self._lines):
            return strip
        if self.highlighted is None or self._lines[line][0] != self.highlighted:
            return strip
        if not strip.text.strip("─ "):  # the rule under a card counts as one of its lines
            return strip
        dark = self.app.current_theme.dark
        ink, paper = ("black", "white") if dark else ("white", "black")
        plain = Style(color=ink, bgcolor=paper, dim=False)
        return Strip(
            [Segment(text, (style or Style()) + plain) for text, style, _ in strip],
            strip.cell_length,
        )


class ToolGroup(Collapsible):
    """A folded run of tool calls. Tap to open; kept out of Tab, so Tab moves between the
    panes (list, files, transcript) and doesn't stop on every `▸ Bash` line. Its lines are
    built when it's first opened: most never are, and they were most of a transcript's cost."""

    def __init__(self) -> None:
        self.body = Vertical()
        super().__init__(self.body, collapsed=True, collapsed_symbol="▸", expanded_symbol="▾")
        self._title.can_focus = False  # not on mount: a burst can drop a group before that
        self.evs: list[dict[str, Any]] = []
        self.built = 0
        self.tools = 0
        self.group_ts, self.latest, self.failed = "", "", 0

    def add(self, ev: dict[str, Any]) -> None:
        kind, p = ev["kind"], ev["payload"]
        self.evs.append(ev)
        if kind == "tool_call":  # the folded line follows the newest call, so it visibly moves
            self.tools += 1
            self.latest = f"{p['name']} {first_line(p['summary'])}"
            self.group_ts = fmt_ts(ev["ts"])
        self.failed += bool(kind == "tool_result" and p.get("is_error"))
        self.title = self.summary()  # type: ignore[assignment]
        if not self.collapsed:
            self.build()

    @on(Collapsible.Expanded)
    def build(self) -> None:
        new, self.built = self.evs[self.built :], len(self.evs)
        self.body.mount_all(Static(render(ev, narrow=True)) for ev in new)

    def summary(self) -> Text:
        t = Text(f"{self.group_ts} ", style="dim")
        name, _, rest = self.latest.partition(" ")
        if self.tools > 1:
            t.append(f"{self.tools} tools · last ", style="yellow")
        t.append(f"{name} ", style="yellow").append(rest[:120], style="dim")
        if self.failed:
            t.append(f" · {self.failed} failed", style="red")
        return t


class Files(DirectoryTree):
    """The project at a glance: no dot-files, caches or dependency folders."""

    ICON_NODE, ICON_NODE_EXPANDED, ICON_FILE = "▸ ", "▾ ", "  "  # not Textual's emoji

    HIDE = {"node_modules", "__pycache__", "venv", "target", "dist", "build", "site-packages"}

    edited: frozenset[str] = frozenset()  # files the selected session edited: marked ●
    edited_dirs: frozenset[str] = frozenset()  # their folders: a dim ●

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        return [p for p in paths if not p.name.startswith(".") and p.name not in self.HIDE]

    def set_edited(self, paths: Iterable[str]) -> None:
        edited = frozenset(paths)
        if edited != self.edited:
            self.edited = edited
            self.edited_dirs = frozenset(str(d) for f in edited for d in Path(f).parents)
            self._invalidate()  # redraw the labels

    def render_label(self, node: TreeNode[DirEntry], base_style: Style, style: Style) -> Text:
        label = super().render_label(node, base_style, style)
        path = str(node.data.path) if node.data else ""
        if path in self.edited:
            label.append(" ●", style="bold yellow")
        elif path in self.edited_dirs:
            label.append(" ●", style="dim yellow")
        return label


class Search(ModalScreen[str | None]):
    """Search what was said in every session (messages and replies, not tool output); pick a
    match to open its session."""

    DEFAULT_CSS = """
    Search { align: center middle; }
    Search > Vertical { width: 95%; max-width: 110; height: auto; max-height: 90%;
                        border: round $accent; padding: 0 1; background: $surface; }
    Search Input { border: none; height: 1; padding: 0; }
    Search OptionList, Search OptionList:focus { height: auto; max-height: 30; border: none; }
    """
    BINDINGS = [Binding("escape", "dismiss(None)", "close")]

    def __init__(self, rpc: "Rpc") -> None:
        super().__init__()
        self.rpc = rpc
        self.hits: list[dict[str, Any]] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Input(placeholder="search every session · enter searches · esc closes")
            yield Static(id="search-status")
            yield OptionList(id="hits")

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        self.run_search(event.value.strip())

    @work(exclusive=True)
    async def run_search(self, q: str) -> None:
        status = self.query_one("#search-status", Static)
        if not q:
            return
        status.update(Text("searching…", style="dim"))
        try:
            self.hits = await self.rpc("search", q=q)
        except Exception as e:
            status.update(Text().append(str(e), style="red"))
            return
        opts = []
        for i, h in enumerate(self.hits):
            t = Text(no_wrap=True, overflow="ellipsis")
            t.append(h["title"] or short_id(h["id"]), style="bold")
            t.append(f"  {short_id(h['id'])} {age(h['ts'])} ago · ", style="dim")
            t.append_text(status_text(h["status"]))
            line = Text("\n" + ("› " if h["role"] == "user" else "  ") + h["snippet"])
            line.highlight_words([q], style="reverse", case_sensitive=False)
            opts.append(Option(t + line, id=str(i)))
        self.query_one("#hits", OptionList).set_options(opts)
        n = len(self.hits)
        status.update(Text(f"{n} match{'es' if n != 1 else ''}, newest first", style="dim"))
        if opts:
            hits = self.query_one("#hits", OptionList)
            hits.highlighted = 0  # enter opens the newest match
            hits.focus()

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.hits[int(event.option.id or 0)]["id"])


class Transcript(VerticalScroll):
    """A session's events as widgets. Consecutive tool calls and results fold into one
    Collapsible ("▸ 12:01 6 tools · last bash pytest"); click or Enter on it to expand.

    Only the newest messages become widgets; scrolling up to the top brings in older ones, and
    a live transcript drops its oldest again while you're at the bottom. Opening a session
    then costs the same however long it is."""

    DEFAULT_CSS = """
    Transcript { padding: 0 1; }
    Transcript Markdown { margin: 0; padding: 0; }
    Transcript MarkdownHeader { margin: 0 0 1 0; content-align: left middle;
                                color: $secondary; text-style: bold; }
    Transcript MarkdownFence { margin: 0 0 1 0; background: $surface; }
    Transcript MarkdownFence > Label { padding: 0 2; }
    Transcript .user { margin: 1 0; padding: 0 1; border-left: outer $secondary;
                       background: $surface; }
    Transcript .reply { margin-top: 1; }
    Transcript Collapsible { border: none; padding: 0; margin: 0; background: transparent; }
    Transcript Collapsible:ansi { border: none; background: transparent; }
    Transcript CollapsibleTitle { padding: 0; }
    Transcript Collapsible Contents { padding: 0 0 0 2; }
    """
    CHUNK = 12  # messages shown at first, and added each time you reach the top
    MAX_WIDGETS = 120  # entries a live transcript grows to before its oldest are dropped

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.markdown = True
        # ponytail: every event since the session was opened; cap it if months-long views matter
        self.evs: list[dict[str, Any]] = []
        self.start = 0  # evs before this have no widgets yet
        self.at: dict[Widget, int] = {}  # entry -> the index of its (first) event
        self.loading = False
        self.laid_out = asyncio.Event()  # the contents' size changed
        self.keep: tuple[Widget, int] | None = None  # scrolled up: an entry to hold still, its y
        self.group: ToolGroup | None = None
        self.last_reply = ""  # for `c`
        self.seen_at: str | None = None
        self.new_at, self.new_since = -1, ""  # the event the "new since" line goes above, when
        self.calls: dict[str, tuple[str, str]] = {}  # tool calls without a result: id -> label, ts
        self.last_ts = ""

    async def show(
        self,
        evs: list[dict[str, Any]],
        markdown: bool,
        seen_at: str | None = None,
    ) -> None:
        """Replace the contents, in one repaint: the old ones stay until the new are ready."""
        self.workers.cancel_group(self, "older")
        with self.app.batch_update():
            # Shielded: moving on to another session cancels this, and cancelling a removal
            # halfway cancels the entries' own tasks, which then breaks the next one too
            await asyncio.shield(asyncio.ensure_future(self._clear()))
            self.markdown = markdown
            self.loading, self.keep = False, None
            self.last_reply, self.seen_at, self.new_at = "", seen_at, -1
            self.calls, self.last_ts, self.at = {}, "", {}
            self.evs = []
            for ev in evs:
                self.track(ev)
            self.start = self.boundary(len(evs))
            widgets, self.group = self.build(self.start, len(evs))
            await self.mount_all(widgets)
            self.anchor()  # stay at the newest entry until the user scrolls up
            # so that the next layout reports its size even if it's the last session's
            self.set_reactive(Widget.virtual_size, Size(0, 0))

    async def _clear(self) -> None:
        await self.remove_children()

    def add(self, ev: dict[str, Any]) -> None:
        i = len(self.evs)
        self.track(ev)
        new, self.group = self.entry(i, self.group)
        if new:
            self.mount_all(new)
            self.prune()

    def track(self, ev: dict[str, Any]) -> None:
        """What the rest of the dashboard asks about, whether or not the event is on screen."""
        kind, p = ev["kind"], ev["payload"]
        self.last_ts = ev["ts"]
        if kind == "tool_call":
            self.calls[p.get("id") or ""] = (f"{p['name']} {first_line(p['summary'])}", ev["ts"])
        elif kind == "tool_result":
            self.calls.pop(p.get("tool_use_id") or "", None)
        elif kind == "message":
            self.calls.clear()
            if p["role"] == "assistant":
                self.last_reply = p["text"]
        if self.seen_at and ev["ts"] > self.seen_at and kind != "status_change":
            if self.evs:  # mark where "new since you last looked" starts
                self.new_at, self.new_since = len(self.evs), fmt_ts(self.seen_at)
            self.seen_at = None
        self.evs.append(ev)

    def boundary(self, end: int) -> int:
        """Where the CHUNK messages before `end` start: never inside a run of tools."""
        left = self.CHUNK
        for i in range(end - 1, -1, -1):
            if self.evs[i]["kind"] not in TOOL_KINDS:
                left -= 1
                if not left:
                    return i
        return 0

    def build(self, start: int, end: int) -> tuple[list[Widget], ToolGroup | None]:
        out: list[Widget] = []
        group: ToolGroup | None = None
        for i in range(start, end):
            new, group = self.entry(i, group)
            out += new
        return out, group

    def entry(self, i: int, group: ToolGroup | None) -> tuple[list[Widget], ToolGroup | None]:
        """The new widgets for one event, and the tool group the next one may join."""
        ev = self.evs[i]
        kind, p = ev["kind"], ev["payload"]
        out: list[Widget] = []
        if i == self.new_at:
            out.append(
                Static(Text().append(f"── new since {self.new_since} ──", style="bold cyan"))
            )
            group = None
        if kind in TOOL_KINDS and (group or kind != "status_change"):
            if group is None:
                group = ToolGroup()
                out.append(group)
            group.add(ev)
        else:
            group = None
            if kind == "message" and p["role"] == "assistant" and self.markdown:
                head = Text().append("◆ ", style="bold green")
                head.append(fmt_ts(ev["ts"]), style="dim")
                out += [Static(head, classes="reply"), Markdown(p["text"])]
            else:
                mine = kind == "message" and p["role"] == "user"
                line = render(ev, narrow=True, markdown=False)
                out.append(Static(line, classes="user" if mine else None))
        self.at.update(dict.fromkeys(out, i))
        return out, group

    def prune(self) -> None:
        if len(self.at) <= self.MAX_WIDGETS or self.loading or not self.at_end:
            return
        start = self.boundary(len(self.evs))
        if start > self.start:
            old = [w for w, i in self.at.items() if i < start]
            self.start = start
            for w in old:
                del self.at[w]
            self.remove_children(old)

    @property
    def at_end(self) -> bool:
        """Not is_vertical_scroll_end: that's also true while a layout is pending."""
        return self.scroll_offset.y >= self.max_scroll_y

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if self.keep and not self.loading and self.at_end:
            self.keep = None  # back at the newest: the anchor holds it there
        if new_value < old_value and new_value <= 3:
            self.older()

    def watch_virtual_size(self) -> None:
        """A layout landed. Older entries push what you were reading down: follow it, in the
        same repaint. On a tall screen with short messages, get more without being asked."""
        self.laid_out.set()
        if self.keep and (region := self.keep[0].virtual_region).height:
            if moved := region.y - self.keep[1]:
                self.keep = self.keep[0], region.y
                self.scroll_to(y=self.scroll_y + moved, animate=False, immediate=True, force=True)
        self.call_later(self.fill)

    def fill(self) -> None:
        if self.container_size.height and self.virtual_size.height and self.max_scroll_y <= 3:
            self.older()

    def older(self) -> None:
        if self.start and not self.loading:
            self.loading = True
            self.load_older()

    @work(group="older")
    async def load_older(self) -> None:
        end, self.start = self.start, self.boundary(self.start)
        height = self.virtual_size.height
        if not self.at_end:  # at the end, the anchor holds it there
            top = self.children[0]
            self.keep = top, top.virtual_region.y
            # Stop there: Textual skips the new size of a widget that's also scrolling
            self.scroll_to(y=self.scroll_y, animate=False, immediate=True, force=True)
        with self.app.batch_update():
            await self.mount_all(self.build(self.start, end)[0], before=0)
        self.refresh(layout=True)
        with contextlib.suppress(TimeoutError):  # no layout comes if it was hidden meanwhile
            async with asyncio.timeout(1):
                while self.virtual_size.height <= height:
                    self.laid_out.clear()
                    await self.laid_out.wait()
        self.loading = False
        self.call_later(self.fill)


def first_line(s: str) -> str:
    return (s.splitlines() or [""])[0]


def since(iso: str) -> str:
    secs = int((datetime.now(UTC) - datetime.fromisoformat(iso)).total_seconds())
    return f"{secs // 60}m {secs % 60:02d}s" if secs >= 60 else f"{max(secs, 0)}s"


def fmt_ts(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%H:%M")


HELP = [
    ("marks", [
        ("!  ?  ●", "needs approval, waiting for you, working (bold title: unread or working)"),
        ("○  ·", "idle, ended"),
    ]),
    ("list", [
        ("enter", "desktop: fullscreen agent terminal; phone: fullscreen transcript"),
        ("space", "fullscreen transcript; Esc returns to the dashboard"),
        ("ctrl+t", "open its terminal at any width (ctrl-] d comes back)"),
        ("g", "go to a session that needs approval"),
        ("a  d  1-4", "approve, deny, pick an option; a also answers an agent's questions"),
        ("n", "new session"),
        ("u", "what's new since you last looked"),
        ("p", "group by project / by status"),
        ("/", "filter by id, title or folder"),
        ("f", "search what was said in every session"),
        ("e", "show or hide ended (last 24h); search older history"),
        ("q", "quit"),
    ]),
    ("session", [
        ("s", "send a message (quick replies: one per line in ~/.agentctl/replies)"),
        ("l", "queue a message for when it's free"),
        ("h", "what you sent from here, and whether it arrived (↑ ↓ in the box)"),
        ("w", "review the latest turn and shared project changes"),
        ("v", "show or hide project files"),
        ("i", "interrupt the running turn"),
        ("c", "copy the last reply"),
        ("r", "rename"),
        ("o", "adopt: move it into agentctl"),
        ("x  z", "remove from the list (nothing is deleted) / bring it back"),
        ("m", "replies as raw text / Markdown"),
        ("enter", "on a file: its diff (● marks what this session edited)"),
        ("home", "older messages: they load as you reach the top"),
        ("esc", "back"),
    ]),
    ("anywhere", [
        ("b", "bell + Mac notification: approvals, long turns done, caches expiring"),
        ("t", "theme (ansi-dark / ansi-light use your terminal's own colors)"),
        ("ctrl-r", "reload everything (it also reconnects by itself)"),
        ("ctrl+g", "teams: a coordinator and its workers"),
        ("ctrl+p", "search all available commands"),
        ("ctrl-] w", "this dashboard, from inside any agent"),
    ]),
]  # fmt: skip


def help_table() -> Table:
    t = Table.grid(padding=(0, 2))
    t.add_column(style="bold", no_wrap=True)
    t.add_column()
    for i, (title, rows) in enumerate(HELP):
        t.add_row(Text(title.upper(), style="dim"))
        for key, what in rows:
            t.add_row(key, what)
        if i < len(HELP) - 1:
            t.add_row("", "")
    return t


class Help(ModalScreen[None]):
    DEFAULT_CSS = """
    Help { align: center middle; }
    Help > VerticalScroll { width: 95%; max-width: 92; height: auto; max-height: 95%;
                            border: round $accent; padding: 0 1; background: $surface; }
    """
    BINDINGS = nocase([Binding("escape,q,question_mark", "dismiss", "close")])

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(help_table())

    def on_click(self) -> None:
        self.dismiss()


class History(ModalScreen[str | None]):
    """What this dashboard sent to one session, newest first, and whether each one shows up in
    its transcript. Pick one to put it back in the send box."""

    DEFAULT_CSS = """
    History { align: center middle; }
    History > Vertical { width: 95%; max-width: 100; height: auto; max-height: 90%;
                         border: round $accent; padding: 0 1; background: $surface; }
    History OptionList, History OptionList:focus { height: auto; max-height: 30; border: none; }
    """
    BINDINGS = nocase([Binding("escape,h", "dismiss(None)", "close")])

    def __init__(self, title: str, sends: list[dict[str, Any]], arrived: set[str]) -> None:
        super().__init__()
        self.head, self.sends, self.arrived = title, sends, arrived

    def compose(self) -> ComposeResult:
        opts = []
        for i, s in enumerate(reversed(self.sends)):
            t = Text(no_wrap=True, overflow="ellipsis")
            t.append(s["at"] + " ", style="dim")
            if s["outcome"] == "failed":
                t.append("failed ", style="bold red")
            elif s.get("settled") == "arrived" or (
                "id" not in s and sent_key(s["text"]) in self.arrived
            ):
                t.append("arrived ", style="green")
            elif s["outcome"] in ("cancelled", "unknown", "sending"):
                t.append(s["outcome"] + " ", style="yellow")
            else:
                t.append(f"{s['outcome']}, not in transcript yet ", style="yellow")
            t.append(first_line(s["text"]))
            if s.get("error"):
                t.append(f"\n  {s['error']}", style="red")
            opts.append(Option(t, id=str(len(self.sends) - 1 - i)))
        with Vertical():
            yield Static(Text(f"Sent to {self.head}", style="bold"))
            if opts:
                yield OptionList(*opts)
            else:
                yield Static(Text("No messages sent through agentctl yet", style="dim"))

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.sends[int(event.option.id or 0)]["text"])


class Digest(ModalScreen[str | None]):
    """What happened since you last looked; pick one to open it."""

    DEFAULT_CSS = """
    Digest { align: center middle; }
    Digest > Vertical { width: 95%; max-width: 90; height: auto; max-height: 90%;
                        border: round $accent; padding: 0 1; background: $surface; }
    Digest OptionList, Digest OptionList:focus { height: auto; max-height: 30; border: none; }
    """
    BINDINGS = nocase([Binding("escape,u", "dismiss(None)", "close")])

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__()
        self.rows = rows

    def compose(self) -> ComposeResult:
        opts = []
        for r in self.rows:
            t = Text()
            t.append(f"{r['new_replies']} new ", style="bold cyan").append_text(
                status_text(r["status"])
            )
            t.append(f" {r['title'] or short_id(r['id'])}", style="bold")
            if r["files"]:
                more = f" +{len(r['files']) - 4}" if len(r["files"]) > 4 else ""
                t.append("\n  touched " + ", ".join(r["files"][:4]) + more, style="blue")
            if r["last_reply"]:
                reply = (
                    r["last_reply"] if len(r["last_reply"]) <= 90 else r["last_reply"][:89] + "…"
                )
                t.append("\n  ◆ " + reply, style="dim")
            opts.append(Option(t, id=r["id"]))
        with Vertical():
            yield Static(Text("Since you last looked", style="bold"))
            yield OptionList(*opts)

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)


class Menu(ModalScreen[str | None]):
    """The phone's "more": the rest of what applies here, as rows to tap; returns the action."""

    DEFAULT_CSS = """
    Menu { align: center bottom; }
    Menu > OptionList { width: 100%; height: auto; max-height: 80%; border: round $accent;
                        background: $surface; }
    """
    BINDINGS = nocase([Binding("escape,q", "dismiss(None)", "close")])

    def __init__(self, items: list[tuple[str, str]]) -> None:
        super().__init__()
        self.items = items

    def compose(self) -> ComposeResult:
        yield OptionList(*[Option(label, id=action) for label, action in self.items])

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:  # a tap outside the rows
            self.dismiss(None)


class Questions(ModalScreen[list[dict[str, Any]] | None]):
    """An agent's AskUserQuestion as a form: each question's options (pick one, or tick
    several) and a box for your own answer, which replaces a single choice."""

    DEFAULT_CSS = """
    Questions { align: center middle; }
    Questions > Vertical { width: 95%; max-width: 90; height: auto; max-height: 95%;
                           border: round $accent; background: $surface; padding: 0 1; }
    Questions VerticalScroll { height: auto; max-height: 1fr; }
    Questions VerticalScroll > Vertical { height: auto; }
    Questions .question { margin-top: 1; }
    Questions RadioSet { border: none; width: 100%; }
    Questions Checkbox { border: none; width: 100%; }
    Questions #q-buttons { height: 3; margin-top: 1; }
    Questions #q-buttons Button { width: 1fr; }
    """
    BINDINGS = [Binding("escape", "dismiss(None)", "cancel")]  # letters go into the boxes

    def __init__(self, questions: list[dict[str, Any]]) -> None:
        super().__init__()
        self.questions = questions

    def compose(self) -> ComposeResult:
        with Vertical():
            with VerticalScroll():
                for i, q in enumerate(self.questions):
                    head = Text(f"{q.get('header') or ''}  ", style="dim")
                    head.append(str(q.get("question") or ""), style="bold")
                    if q.get("multiSelect"):
                        head.append("  (any)", style="dim")
                    yield Static(head, classes="question")
                    labels = [option_label(o) for o in q.get("options") or []]
                    if q.get("multiSelect"):
                        with Vertical(id=f"q{i}"):
                            yield from (Checkbox(label) for label in labels)
                    elif labels:
                        yield RadioSet(*(RadioButton(label) for label in labels), id=f"q{i}")
                    typing = Input(placeholder="or type your own answer", id=f"t{i}")
                    if not labels:
                        typing.placeholder = "your answer"
                    typing.display = q.get("isOther") is not False
                    yield typing
            with Horizontal(id="q-buttons"):
                yield Button("send answers", variant="primary", id="q-send")
                yield Button("cancel", id="q-cancel")

    @on(Button.Pressed, "#q-cancel")
    def cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#q-send")
    def send(self) -> None:
        answers = []
        for i, q in enumerate(self.questions):
            typed = self.query_one(f"#t{i}", Input).value.strip()
            if q.get("multiSelect"):
                boxes = self.query(f"#q{i} Checkbox").results(Checkbox)
                picks = [k + 1 for k, box in enumerate(boxes) if box.value]
            else:
                sets = self.query(f"#q{i}").results(RadioSet)
                pressed = next((rs.pressed_index for rs in sets), -1)
                picks = [] if typed or pressed < 0 else [pressed + 1]
            if not picks and not typed:
                self.notify(f"no answer yet: {q.get('question')}", severity="warning")
                return
            answers.append({"choices": picks, "text": typed})
        self.dismiss(answers)


def option_label(o: dict[str, Any]) -> Text:
    label = Text(str(o.get("label") or ""))
    if o.get("description") and o["description"] != o.get("label"):
        label.append(f"  {o['description']}", style="dim")
    return label


class Confirm(ModalScreen[bool]):
    """Yes/no dialog with big tap targets."""

    DEFAULT_CSS = """
    Confirm { align: center middle; }
    Confirm > Vertical { width: 90%; max-width: 60; height: auto; border: round $warning;
                         padding: 1; background: $surface; }
    Confirm Horizontal { height: auto; margin-top: 1; }
    Confirm Button { width: 1fr; min-width: 0; }
    """
    BINDINGS = nocase(
        [Binding("escape", "dismiss(False)", "cancel"), Binding("y", "dismiss(True)")]
    )

    def __init__(self, question: str, yes: str = "Yes") -> None:
        super().__init__()
        self.question, self.yes = question, yes

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.question)
            with Horizontal():
                yield Button(self.yes, id="yes", variant="warning")
                yield Button("Cancel", id="no")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


def dir_matches(value: str, limit: int = 8) -> list[str]:
    """Folders completing a typed path, in the form typed (`~` kept). Dot-folders only when
    the typed name starts with a dot."""
    if "/" not in value:
        return []
    head, _, part = value.rpartition("/")
    try:
        with os.scandir(os.path.expanduser(head or "/")) as it:
            names = sorted(
                e.name
                for e in it
                if e.name.startswith(part)
                and (part.startswith(".") or not e.name.startswith("."))
                and e.is_dir()
            )
    except OSError:
        return []
    return [f"{head}/{n}" for n in names[:limit]]


class DirSuggester(Suggester):
    def __init__(self) -> None:
        super().__init__(use_cache=False, case_sensitive=True)

    async def get_suggestion(self, value: str) -> str | None:
        m = await asyncio.to_thread(dir_matches, value, 1)
        return m[0] if m else None


class FolderInput(Input):
    """tab (or →) takes the grey completion and goes into it, so tab tab tab walks down."""

    BINDINGS = [Binding("tab", "complete", show=False)]

    def action_complete(self) -> None:
        if self._suggestion and len(self._suggestion) > len(self.value):
            self.value = self._suggestion + "/"
            self.cursor_position = len(self.value)


class NewSession(ModalScreen[tuple[str, str] | None]):
    """Pick an agent and a folder to start a session in. The list under the folder shows
    recent folders, then the folders matching what's typed; tap one to fill it in."""

    DEFAULT_CSS = """
    NewSession { align: center middle; }
    NewSession > Vertical { width: 95%; max-width: 70; height: auto; max-height: 90%;
                            border: round $accent; padding: 0 1; background: $surface; }
    NewSession .row { height: auto; }
    NewSession .row Button { width: 1fr; min-width: 0; }
    NewSession OptionList { height: 8; border: none; }  /* fixed: taps can't miss as it fills */
    NewSession Static { margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "dismiss(None)", "cancel")]

    def __init__(self, agents: list[str], folders: list[str]) -> None:
        super().__init__()
        self.agents, self.folders = agents, folders
        self.agent = agents[0] if agents else ""

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("New session: agent")
            with Horizontal(classes="row"):
                for a in self.agents:
                    yield Button(
                        a, id=f"agent-{a}", variant="primary" if a == self.agent else "default"
                    )
            yield Static("folder")
            start = tilde(self.folders[0]) if self.folders else "~/"
            yield FolderInput(value=start, id="folder", suggester=DirSuggester())
            yield OptionList(*[tilde(f) for f in self.folders], id="recent")
            with Horizontal(classes="row"):
                yield Button("Start", id="start", variant="success")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("agent-"):
            self.agent = bid[6:]
            for b in self.query(".row Button").results(Button):
                if (b.id or "").startswith("agent-"):
                    b.variant = "primary" if b.id == bid else "default"
        elif bid == "start":
            self.start()
        else:
            self.dismiss(None)

    def on_mount(self) -> None:
        self.query_one("#folder", Input).focus()

    @on(Input.Changed, "#folder")
    async def typed(self, event: Input.Changed) -> None:
        recent = [tilde(f) for f in self.folders]
        v = event.value
        shown = recent if v in recent else await asyncio.to_thread(dir_matches, v)
        ol = self.query_one("#recent", OptionList)
        if [str(ol.get_option_at_index(i).prompt) for i in range(ol.option_count)] != shown:
            ol.set_options(shown)

    @on(OptionList.OptionSelected, "#recent")
    def recent(self, event: OptionList.OptionSelected) -> None:
        inp = self.query_one("#folder", Input)
        inp.value = str(event.option.prompt) + "/"
        inp.cursor_position = len(inp.value)
        inp.focus()

    @on(Input.Submitted, "#folder")
    def start(self) -> None:
        folder = os.path.expanduser(self.query_one("#folder", Input).value.strip()).rstrip("/")
        folder = folder or "/"
        if not os.path.isdir(folder):
            self.notify(f"not a folder: {folder}", severity="error")
        elif self.agent:
            self.dismiss((self.agent, folder))


def tilde(p: str) -> str:
    home = os.path.expanduser("~")
    return "~" + p[len(home) :] if p == home or p.startswith(home + "/") else p


class Watch(App[None]):
    TITLE = "agentctl"
    CSS = """
    CommandPalette SearchIcon { display: none; }
    #main { height: 1fr; }
    #topbar { height: 1; background: $panel; }
    #brand { width: auto; padding: 0 1; text-style: bold; color: $accent; }
    #overview { width: 1fr; padding: 0 1; text-wrap: nowrap; text-overflow: ellipsis; }
    #state { width: auto; padding: 0 1; color: $text-muted; }
    #connection { width: auto; max-width: 60%; padding: 0 1; color: $success; text-wrap: nowrap;
                  text-overflow: ellipsis; }
    .narrow #brand, .narrow #state { display: none; }
    .narrow #connection { padding: 0 1 0 0; }
    #list, #log, #files { scrollbar-size-vertical: 1; scrollbar-background: $surface;
                          scrollbar-color: $panel; scrollbar-color-hover: $accent; }
    #list > .option-list--option-highlighted { background: $panel; color: $foreground;
                                               text-style: none; }
    #list:focus > .option-list--option-highlighted { background: $primary 30%; }
    /* ANSI themes use the terminal's 16 colours, which can't be blended: a tint turns solid */
    #list:ansi > .option-list--option-highlighted {
        background: $block-cursor-background; color: $block-cursor-foreground; }
    #list:ansi > .option-list--separator { color: ansi_bright_black; }
    #list:ansi, #log:ansi, #files:ansi {
        scrollbar-color: ansi_bright_black; }
    #connection.degraded { color: $warning; }
    #left { width: 35%; min-width: 32; border-right: solid $panel; background: $surface; }
    #list { border: none; padding: 0 1; text-wrap: nowrap; text-overflow: ellipsis;
            scrollbar-gutter: stable; }
    #list { height: 1fr; max-height: 100%; background: $surface; }
    #empty { display: none; height: auto; padding: 1; color: $text-muted; }
    #empty.show { display: block; }
    .show-files #list { height: 50%; }
    #usage { display: none; }
    #usage.has-usage { display: block; }
    #usage { height: auto; padding: 0 1; border-top: solid $panel; text-wrap: nowrap;
             text-overflow: ellipsis; }
    #files-title { display: none; color: $text-muted; text-style: bold; padding: 0 1;
                   border-top: solid $panel;
                   text-wrap: nowrap; text-overflow: ellipsis; }
    #files { height: 1fr; padding: 0; }
    #detail { width: 1fr; }
    .detail-view #left { display: none; }
    .detail-view #detail { display: block; }
    #header { height: auto; padding: 0 1; border-bottom: solid $panel; }
    #log { scrollbar-background: $background; }
    #header:ansi { border-bottom: solid ansi_bright_black; }
    #log { height: 1fr; }
    #prompt { display: none; height: auto; max-height: 8; }
    #prompt.show { display: block; }
    #composer-title { display: none; height: auto; padding: 0 1; background: $panel; }
    #composer-title.show { display: block; }
    #replies { display: none; height: 1; }
    #replies.show { display: block; }
    #replies Button { width: 1fr; min-width: 0; height: 1; border: none; margin: 0 1 0 0;
                      text-wrap: nowrap; text-overflow: ellipsis; }
    #running { height: 1; color: $warning; display: none; text-wrap: nowrap;
               text-overflow: ellipsis; }
    #queued { height: auto; display: none; }
    #queued Button { width: 1fr; height: 1; min-width: 0; border: none; content-align: left middle;
                     text-wrap: nowrap; text-overflow: ellipsis; }
    #actions { height: auto; display: none; }
    #actions.show { display: block; }
    #actions { border-left: outer $warning; background: $warning 8%; }
    #actions:ansi { background: ansi_default; }
    #actions Button { background: transparent; }
    #actions Button.-success { color: $success; }
    #actions Button.-error { color: $error; }
    #actions Button { width: 1fr; height: 1; min-width: 0; border: none; padding: 0 1;
                      text-align: left; content-align: left middle; }
    #actions Static { max-height: 3; padding: 0 1; }
    #tapbar { display: none; height: 3; }
    .composing #tapbar { display: block; }
    #tapbar Button { width: 1fr; min-width: 0; height: 3; margin: 0; }
    #tapbar.slim, #tapbar.slim Button { height: 1; border: none; }
    #files { display: none; }
    .show-files #files-title, .show-files #files.has-root { display: block; }
    .narrow #left { width: 1fr; min-width: 0; border: none; }
    .narrow #detail { display: none; }
    .narrow.detail-view #left { display: none; }
    .narrow.detail-view #detail { display: block; }
    /* phone: one full-height page at a time, a bar of large tap targets at the bottom */
    .narrow #list { height: 1fr; max-height: 100%; padding: 0; }
    .narrow #usage { dock: top; border-top: none; border-bottom: solid $panel; }
    .narrow #files-title, .narrow #files.has-root { display: none; }
    .narrow Footer { display: none; }
    FooterKey .footer-key--key { padding: 0 0 0 2; }
    FooterKey .footer-key--description { padding: 0 0 0 1; }
    .narrow #tapbar { display: block; }
    .narrow #replies { layout: vertical; height: auto; }
    .narrow #replies Button { width: 100%; margin: 0 0 1 0; background: $panel;
                              text-align: left; content-align: left middle; }
    .narrow #actions Button { height: auto; min-height: 3; text-wrap: wrap; }
    .narrow.files-view #left { display: block; }
    .narrow.files-view #detail, .narrow.files-view #list, .narrow.files-view #usage.has-usage {
        display: none;
    }
    .narrow.files-view #files-title, .narrow.files-view #files.has-root { display: block; }
    """
    BINDINGS = nocase(
        [
            Binding("j", "down", "down", show=False),
            Binding("k", "up", "up", show=False),
            Binding("enter", "open", "open"),
            Binding("space", "log", "read"),
            Binding("ctrl+t", "attach", "terminal", show=False),
            Binding("g", "review", "review", show=False),
            Binding("w", "results", "review turn", show=False),
            Binding("v", "files", "files", show=False),
            Binding("escape", "leave", "back"),
            Binding("a", "approve", "approve"),
            Binding("d", "deny", "deny"),
            Binding("s", "send", "reply"),
            Binding("ctrl+enter,ctrl+s", "submit", show=False),
            Binding("i", "interrupt", "stop"),
            Binding("o", "adopt", "adopt"),
            Binding("n", "new", "new"),
            Binding("/", "filter", "find"),
            Binding("x", "hide", "hide", show=False),
            Binding("ctrl+x", "close", "quit and hide", show=False),
            Binding("z", "undo_remove", "undo", show=False),
            Binding("e", "toggle_ended", "ended", show=False),
            Binding("b", "toggle_notify", "bell", show=False),
            Binding("c", "copy", "copy", show=False),
            Binding("l", "later", "later", show=False),
            Binding("u", "digest", "unread", show=False),
            Binding("p", "toggle_projects", "projects", show=False),
            Binding("r", "rename", "rename", show=False),
            Binding("question_mark", "help", "keys"),
            Binding("m", "toggle_markdown", "markdown", show=False),
            Binding("ctrl+r", "refresh", "refresh", show=False),
            Binding("h", "history", "history", show=False),
            Binding("t", "change_theme", "theme", show=False),
            Binding("f", "search", "search", show=False),
            # g alone goes to an approval while one waits
            Binding("ctrl+g,g", "teams", "teams", show=False),
            Binding("q", "quit", "quit"),
            Binding("ctrl+q", "quit_app", show=False, priority=True),
            *[Binding(str(n), f"choose({n})", show=False) for n in range(1, 5)],
        ]
    )

    def __init__(
        self,
        notify: bool = False,
        rpc: Rpc = rpc,
        follow: Follow = follow,
        agents: list[str] | None = None,
        theme: str | None = None,
        start_teams: bool = False,
    ) -> None:
        super().__init__()
        self.register_theme(AGENTCTL)
        self.ansi_theme_dark = STATUS_COLOURS
        self.saved_theme = saved_theme()
        self.theme = theme or self.saved_theme
        self.agents = agents  # installed agents, found on first `n`
        self.start_teams = start_teams
        self.removed: str | None = None  # last session `x` removed, for `z`
        self.by_project = True  # `p`: switch between project and status grouping
        self.conflicts: set[tuple[str, str]] | None = None
        self.selected_pane: str | None = None  # follows a placeholder to its real session
        self.rpc, self.follow_fn = rpc, follow
        self.notify_on = notify
        self.rows: list[dict[str, Any]] = []
        self.selected: str | None = None
        self.filter = ""
        self.prompt_mode: str | None = None
        self.prompt_target: str | None = None  # the session the box was opened for
        self.prompt_return_focus = "list"
        self.prompt_token = 0
        self.submitting = False
        self.drafts: dict[tuple[str, str], str] = {}
        self.composer_shown = ""
        self.files_return_fullscreen = False
        self.files_return_focus = "list"
        # Durable daemon receipts, plus connection failures that never reached the daemon.
        self.sent: dict[str, list[dict[str, Any]]] = {}
        self.last_success: float | None = None
        self.connection_error = ""
        self.stream_state = ""
        self.connection_shown: tuple[str, bool] | None = None
        self.overview_shown = ""
        self.empty_shown = ""
        self.approvals: set[str] | None = None  # None until the first poll
        self.shape: list[tuple[Any, ...]] = []
        self.show_ended = False
        self.markdown = True  # render replies as Markdown; `m` shows the raw text
        self.actions_shown: tuple[Any, ...] | None = None  # tool, options and control availability
        self.queued_shown: Any | None = None
        self.header_shown: list[Any] | None = None  # the lines of the header on screen
        self.switched_at = 0.0  # when the selection last moved
        self.working_since: dict[str, float] = {}  # when each running turn was first seen
        self.cache_warned: set[tuple[str, str]] = set()  # (session, cache expiry) warned about
        self.opened: str | None = None  # opened from search: listed even if old and ended
        self.polls = 0
        self.polled_at = time.monotonic()  # when a poll last finished; see watchdog
        self.watched_at = time.monotonic()
        self.keys_shown: list[bool | None] = []
        self.tapbar_shown: list[tuple[str, str]] = []

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static("◆ agentctl", id="brand")
            yield Static(id="overview")
            yield Static(id="state")
            yield Static(id="connection")
        with Horizontal(id="main"):
            with Vertical(id="left"):
                yield Static(id="empty")
                yield Sessions(id="list")
                yield Static(id="usage")
                yield Static(id="files-title")
                yield Files(HOME, id="files")
            with Vertical(id="detail"):
                yield Static(id="header")
                yield Transcript(id="log")
                yield Static(id="running")
                yield Vertical(id="queued")
                yield Vertical(id="actions")
        yield Static(id="composer-title")
        yield Prompt(id="prompt", soft_wrap=True, show_line_numbers=False)
        yield Horizontal(id="replies")
        yield Horizontal(id="tapbar")
        yield Footer(show_command_palette=True)

    def get_system_commands(self, screen: Screen[Any]) -> Iterable[SystemCommand]:
        yield from super().get_system_commands(screen)
        commands = [
            ("Teams", "Connect a coordinator to worker sessions and review assignments", "teams"),
            ("Review approvals", "Go to the next session needing a decision", "review"),
            ("Unread replies", "See what changed since you last looked", "digest"),
            ("Review latest turn", "Request, full reply, tool outcomes and Git changes", "results"),
            ("Reply to session", "Send a message to the selected session", "send"),
            ("Project files", "Show or hide the project's file browser", "files"),
            ("Open terminal", "Attach to the selected agent's terminal", "attach"),
            (
                "Fullscreen transcript",
                "Read the session across the whole screen; Esc returns",
                "log",
            ),
            ("Sent history", "Review delivery states or reuse a message", "history"),
            ("New session", "Choose an agent and project folder", "new"),
            ("Search transcripts", "Search messages across sessions", "search"),
            ("Group sessions", "Switch between project and status groups", "toggle_projects"),
            ("Show ended sessions", "Toggle ended sessions in the list", "toggle_ended"),
            ("Queue follow-up", "Send a message once the agent is free", "later"),
            ("Adopt session", "Move this session into agentctl", "adopt"),
            ("Refresh", "Reconnect and reload session data", "refresh"),
        ]
        for title, help_text, action in commands:
            if self.check_action(action, ()):

                async def invoke(action: str = action) -> None:
                    await self.run_action(action)

                yield SystemCommand(title, help_text, invoke)

    async def on_mount(self) -> None:
        self.update_subtitle()
        await self.poll()
        self.poll_timer = self.set_interval(1.0, self.poll)
        await self.poll_usage()
        self.set_interval(30.0, self.poll_usage)
        self.set_interval(1.0, self.tick_running)
        self.set_interval(1.0, self.watchdog)
        self.query_one("#list", OptionList).focus()
        if self.start_teams:
            self.action_teams()

    @property
    def narrow(self) -> bool:
        return self.size.width < NARROW

    def on_resize(self) -> None:
        dashboard = self.screen_stack[0]
        if dashboard.has_class("narrow") != self.narrow:
            dashboard.set_class(self.narrow, "narrow")
            self.shape = []  # cards vs one-line rows
            self.rebuild()

    def current(self) -> dict[str, Any] | None:
        return next((r for r in self.rows if r["id"] == self.selected), None)

    def watch_theme(self, theme: str) -> None:
        if theme != self.saved_theme:  # a pick (T, --theme), not the start-up default
            self.saved_theme = theme
            with contextlib.suppress(OSError):
                THEME_FILE.write_text(theme + "\n")

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Footer shows only what applies to the current view and session (and fits a phone)."""
        if self.screen.has_class("teams-dialog") and action != "quit_app":
            return False
        r = self.current()
        if action == "quit_app":
            return True
        if self.prompt_mode:
            # Editor text must not become session commands if focus briefly leaves the box.
            if action not in ("leave", "submit"):
                return False
            return not self.submitting
        detail = not self.narrow or self.screen.has_class("detail-view")
        live = bool(r and r["controllable"] and r["status"] != "ended")
        if action in ("approve", "deny", "choose"):
            return bool(r and r["controllable"] and r["status"] == "awaiting_approval")
        if action == "open":
            return r is not None and self.focused is self.query_one("#list")
        if action == "log":
            return r is not None
        if action == "leave":
            return bool(self.filter) or any(
                self.screen.has_class(c) for c in ("detail-view", "files-view", "show-files")
            )
        if action in ("filter", "toggle_ended"):
            return not detail or not self.narrow
        if action == "send":
            return r is not None
        if action == "interrupt":
            return live and bool(r and r["status"] == "working")
        if action == "adopt":
            return detail and bool(r and not r["controllable"])
        if action == "hide":
            return r is not None
        if action == "close":  # quitting an agent mid-turn would abort the turn
            busy = ("working", "awaiting_approval")
            return r is not None and not (r["tmux_pane"] and r["status"] in busy)
        if action == "new":
            return not detail or not self.narrow
        if action == "later":
            return live and bool(r and r["status"] in ("working", "awaiting_approval"))
        if action in ("digest", "toggle_projects"):
            return not detail or not self.narrow
        if action in ("copy", "rename"):
            return detail and r is not None
        if action == "answer":
            return bool(self.questions())
        if action in ("files", "results"):
            return r is not None and (detail or not self.narrow)
        if action == "review":
            return any(x["status"] == "awaiting_approval" for x in self.rows)
        if action == "attach":
            return bool(r and r["tmux_pane"])
        if action == "undo_remove":
            return self.removed is not None
        return True

    def restream(self) -> None:
        if self.selected:
            sid = self.selected
            self.call_after_refresh(self.stream, sid)

    def update_subtitle(self, extra: str = "") -> None:
        bits = [
            f"filter: {self.filter}" if self.filter else "",
            "bell on" if self.notify_on else "",
        ]
        sub_title = " · ".join(b for b in [extra, *bits] if b)
        if sub_title == self.sub_title:  # called on every poll; an update lays out everything
            return
        self.sub_title = sub_title
        with contextlib.suppress(NoMatches):  # not composed yet
            self.screen_stack[0].query_one("#state", Static).update(Text(self.sub_title))

    def update_connection(self) -> None:
        elapsed = time.monotonic() - self.last_success if self.last_success is not None else None
        degraded = bool(self.connection_error) or elapsed is None or elapsed > STALL
        if degraded:
            age_text = f" · last update {int(elapsed)}s ago" if elapsed is not None else ""
            text = f"Reconnecting{age_text} · {self.connection_error or 'waiting for daemon'}"
        else:
            busy = self.stream_state if self.stream_state != "Transcript connected" else ""
            text = "Live" + (f" · {busy}" if busy else "")
        degraded = degraded or "reconnecting" in self.stream_state.lower()
        if (text, degraded) == self.connection_shown:
            return
        self.connection_shown = (text, degraded)
        box = self.query_one("#connection", Static)
        box.update(Text(text), layout=False)
        box.set_class(degraded, "degraded")

    # --- data ---

    async def poll(self) -> None:
        try:
            rows = await self.rpc("ls")
        except Exception as e:  # daemon restarting etc.: keep the last view
            if self._exit:
                return
            self.update_subtitle(f"daemon: {e}")
            self.connection_error = str(e)
            self.update_connection()
            self.polled_at = time.monotonic()
            return
        if self._exit:  # quit while waiting for the daemon: there's no screen to update
            return
        self.last_success = time.monotonic()
        self.connection_error = ""
        self.update_connection()
        self.update_subtitle()
        if self.opened and all(r["id"] != self.opened for r in rows):
            with contextlib.suppress(Exception):
                rows.append((await self.rpc("tail", id=self.opened, n=0))["session"])
        self.announce(rows)
        self.rows = rows
        self.rebuild()
        await self.check_arrivals(rows)
        self.polls += 1
        if self.selected and self.polls % 5 == 0:
            self.load_edited(self.selected)
        r = self.current()
        if (
            r
            and r.get("unread")
            and self.screen is self.screen_stack[0]
            and (not self.narrow or self.screen.has_class("detail-view"))
        ):
            with contextlib.suppress(Exception):
                await self.rpc("seen", id=r["id"])  # it's on screen: read
        self.polled_at = time.monotonic()

    def watchdog(self) -> None:
        """The poll timer awaits each poll, so one that never finishes (or a cancelled one,
        which ends the timer) would freeze the list for good: restart it."""
        now, last = time.monotonic(), self.watched_at
        self.update_connection()
        self.watched_at = now
        if now - last > 3:  # everything was frozen (e.g. the terminal stopped reading): wait
            self.polled_at = now
        elif now - self.polled_at > STALL:
            self.polled_at = now
            self.poll_timer.stop()  # cancels a poll stuck inside it
            self.poll_timer = self.set_interval(1.0, self.poll)
            self.notify("the list had stopped refreshing; restarted it", severity="warning")

    async def poll_usage(self) -> None:
        """Plan limits under the list, with when each window resets."""
        try:
            text = usage_text(await self.rpc("usage"), resets=True)
        except Exception:
            text = Text()
        box = self.query_one("#usage", Static)
        box.update(text)
        box.set_class(bool(text.plain), "has-usage")

    def alert(self, msg: str, severity: SeverityLevel = "warning", timeout: float = 8) -> None:
        """A toast; with `b` on, also the bell and a Mac notification."""
        self.notify(msg, severity=severity, timeout=timeout)
        if self.notify_on:
            self.bell()
            mac_notify(msg)

    def announce(self, rows: list[dict[str, Any]]) -> None:
        now = {r["id"] for r in rows if r["status"] == "awaiting_approval"}
        if self.approvals is not None:
            for r in rows:
                if r["id"] in now - self.approvals:
                    asks = (r["pending_approval"] or {}).get("questions")
                    what = "has a question" if asks else "needs approval"
                    self.alert(f"{short_id(r['id'])} {what}: {name_of(r)}")
        self.approvals = now
        t, utc = time.time(), datetime.now(UTC)
        for r in rows:
            sid, st = r["id"], r["status"]
            if st in ("working", "awaiting_approval"):
                self.working_since.setdefault(sid, t)
            elif sid in self.working_since:
                took = t - self.working_since.pop(sid)
                if st != "ended" and took >= LONG_TURN:
                    mins = round(took / 60)
                    self.alert(f"{short_id(sid)} finished after {mins} min: {name_of(r)}",
                               "information")  # fmt: skip
            exp = r.get("cache_expires_at")
            if exp and st in ("awaiting_input", "awaiting_approval"):
                left = (datetime.fromisoformat(exp) - utc).total_seconds()
                if 0 < left <= CACHE_WARN and (sid, exp) not in self.cache_warned:
                    self.cache_warned.add((sid, exp))
                    self.alert(f"{short_id(sid)}'s prompt cache expires in {int(left)}s; reply "
                               f"before then to keep it: {name_of(r)}")  # fmt: skip

    async def check_arrivals(self, rows: list[dict[str, Any]]) -> None:
        """Did what you sent show up in the transcript? A toast when it does; a warning if it
        still hasn't ARRIVAL_GRACE seconds after the agent was free to take it."""
        byid = {r["id"]: r for r in rows}
        for sid, entries in list(self.sent.items()):
            waiting = [
                e
                for e in entries
                if e["outcome"] not in ("failed", "cancelled") and "settled" not in e
            ]
            if not waiting:
                continue
            try:
                history = await self.rpc("history", id=sid)
                receipts = {e["id"]: e for e in history} if isinstance(history, list) else {}
                events = (await self.rpc("tail", id=sid, n=200))["events"]
                got = user_texts(events)
            except Exception:
                continue
            r = byid.get(sid)
            free = bool(r and r["status"] in ("awaiting_input", "idle") and not r.get("queued"))
            for e in waiting:
                receipt = receipts.get(e.get("id", ""))
                arrived = (
                    receipt.get("settled") == "arrived"
                    if receipt
                    else ("id" not in e and sent_key(e["text"]) in got)
                )
                if receipt:
                    e["outcome"] = receipt["outcome"]
                    if e["outcome"] in ("failed", "cancelled"):
                        continue
                if arrived:
                    e["settled"] = "arrived"
                    self.notify(f"{short_id(sid)} has your message: {first_line(e['text'])}",
                                timeout=3)  # fmt: skip
                elif not free:
                    e.pop("free_at", None)
                elif time.time() - e.setdefault("free_at", time.time()) >= ARRIVAL_GRACE:
                    e["settled"] = "missing"
                    self.alert(f"{short_id(sid)} still hasn't got {first_line(e['text'])!r}; "
                               "h shows what you sent, to resend it", timeout=15)  # fmt: skip
        found = {(r["id"], c) for r in rows for c in r.get("conflicts") or []}
        if self.conflicts is not None:
            for sid, c in found - self.conflicts:
                self.notify(f"{short_id(sid)} {c}", severity="warning", timeout=10)
        self.conflicts = found

    def filtered(self) -> list[dict[str, Any]]:
        f = self.filter.lower()
        return [r for r in self.rows if f in f"{r['id']} {r['title']} {r['cwd']}".lower()]

    def action_toggle_ended(self) -> None:
        self.show_ended = not self.show_ended
        self.notify("Ended: last 24h by activity; f searches older history", timeout=5)
        self.rebuild()

    def rebuild(self) -> None:
        rows = self.filtered()
        overview = Text()
        counts = [
            (status, sum(r["status"] == status for r in self.rows), label, style)
            for status, label, style in (
                ("awaiting_approval", "approval", "bold yellow"),
                ("awaiting_input", "waiting", "cyan"),
                ("working", "working", "green"),
            )
        ] + [
            ("", sum(bool(r.get("unread")) for r in self.rows), "unread", "bold"),
            ("", sum(bool(r.get("conflicts")) for r in self.rows), "overlap", "yellow"),
        ]
        for status, count, label, style in counts:
            if count:
                mark = f"{GROUP_STYLE[status][0]} " if status else ""
                overview.append("   " if overview.plain else "")
                # a phone has room for the marks, which its cards repeat
                words = "" if mark and self.narrow else f" {label}"
                overview.append(f"{mark}{count}{words}", style=style)
        overview = overview or Text("All caught up", style="dim")
        if overview.plain != self.overview_shown:
            self.overview_shown = overview.plain
            self.query_one("#overview", Static).update(overview)
        empty = self.query_one("#empty", Static)
        visible = [r for r in rows if self.show_ended or self.filter or r["status"] != "ended"]
        empty.set_class(not visible, "show")
        empty_text = (
            "No matching sessions.\nEsc clears the filter."
            if self.filter
            else "Ended sessions hidden (last 24h).\ne shows them; f searches older history."
            if rows
            else "No recent sessions.\nn starts one; f searches older history."
        )
        if empty_text != self.empty_shown:
            self.empty_shown = empty_text
            empty.update(Text(empty_text))
        shape = [
            (
                r["id"], r["status"], r["title"], r["controllable"], age(r["last_activity"]),
                r.get("unread"), len(r.get("conflicts") or []), len(r.get("queued") or []),
                ctx_text(r, short=True).plain, cache_text(r, short=True).plain,
                repr(r.get("preview")), repr(r.get("pending_approval")), r["cwd"],
                r.get("project"), r["source"], r.get("origin"),
            )
            for r in rows
        ] + [(self.show_ended, self.by_project, self.card_width())]  # fmt: skip
        if shape != self.shape:
            self.shape = shape
            ol = self.query_one("#list", OptionList)
            opts: list[Option | None] = self.project_options(rows) if self.by_project else []
            for status, label in [] if self.by_project else GROUPS:
                group = [r for r in rows if r["status"] == status]
                if not group:
                    continue
                folded = status == "ended" and not self.show_ended and not self.filter
                more = " · e shows" if folded else ""
                head = group_heading(status, label, len(group), self.card_width(), more)
                opts.append(Option(head, disabled=True))
                if not folded:
                    opts += self.cards(group) if self.narrow else [
                        Option(row_text(r, self.card_width(), project=True), id=r["id"])
                        for r in group
                    ]  # fmt: skip
            ids = [o.id for o in opts if o]
            if ids == [o.id for o in ol.options]:  # same rows in place: new text, no relayout
                for i, o in enumerate(o for o in opts if o):
                    if o.prompt != ol.get_option_at_index(i).prompt:
                        ol.replace_option_prompt_at_index(i, o.prompt)
            else:
                ol.set_options(opts)
                if self.selected not in ids and self.selected_pane:  # placeholder became real
                    same = next((r for r in rows if r["tmux_pane"] == self.selected_pane), None)
                    if same:
                        self.selected = None
                        self.select(same["id"])
                if self.selected and self.selected in ids:
                    ol.highlighted = ids.index(self.selected)
                elif any(ids):  # setting .highlighted posts no event, so select explicitly
                    i = next(i for i, x in enumerate(ids) if x)
                    ol.highlighted = i
                    self.select(ids[i])
                else:
                    self.selected, self.selected_pane = None, None
                    self.header_shown = None
                    self.clear_detail()
                    self.show_files(None)
        row = next((r for r in rows if r["id"] == self.selected), None)
        self.update_header(row)
        self.update_actions(row)
        self.update_queued(row)
        self.update_composer()
        self.update_tapbar()
        self.tick_running()
        keys = [self.check_action(b.action, ()) for b in self.BINDINGS if isinstance(b, Binding)]
        if keys != self.keys_shown:
            self.keys_shown = keys
            self.refresh_bindings()

    def update_header(self, row: dict[str, Any] | None) -> None:
        """Each update relayouts the whole screen, transcript included: only on a change."""
        if not row:
            return
        header = session_header(row, compact=self.narrow)
        if header.renderables != self.header_shown:
            self.header_shown = header.renderables
            self.query_one("#header", Static).update(header)

    @work(exclusive=True, group="files")
    async def show_files(self, r: dict[str, Any] | None) -> None:
        """The selected session's project (git root, else its folder) under the list."""
        from agentctl.daemon.fleet import project_root

        root = await asyncio.to_thread(project_root, r["cwd"]) if r and r["cwd"] else ""
        title = self.query_one("#files-title", Static)
        tree = self.query_one("#files", Files)
        if not root or not os.path.isdir(root):
            title.update(Text(f"FILES · {tilde(root)} is gone" if root else "FILES"))
            tree.remove_class("has-root")
            return
        title.update(Text(f"FILES · {tilde(root)}"))
        tree.add_class("has-root")
        if str(tree.path) != root:
            tree.path = root

    def card_width(self) -> int:
        width = self.query_one("#list", OptionList).scrollable_content_region.width
        # a phone's list has no padding: keep the ages off its scrollbar
        return (width or self.size.width) - self.narrow

    def cards(self, group: list[dict[str, Any]], folder: bool = True) -> list[Option | None]:
        """Phone cards, a rule between each (None: OptionList's divider)."""
        out: list[Option | None] = []
        for r in group:
            out += [Option(row_text(r, self.card_width(), folder, said=2), id=r["id"]), None]
        return out[:-1]

    def project_options(self, rows: list[dict[str, Any]]) -> list[Option | None]:
        """The list grouped by project (git repo, else folder): projects with sessions that
        need you first; inside each, the daemon's order (needs-you first, then recent)."""
        ended = 0
        if not self.show_ended and not self.filter:
            ended = sum(r["status"] == "ended" for r in rows)
            rows = [r for r in rows if r["status"] != "ended"]
        projects: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            projects.setdefault(
                r.get("project_path") or r.get("project") or short_cwd(r["cwd"]), []
            ).append(r)
        names = [g[0].get("project") or short_cwd(g[0]["cwd"]) for g in projects.values()]
        opts: list[Option | None] = []
        for name, group in zip(names, projects.values(), strict=True):  # sorted, as rows are
            if names.count(name) > 1:  # two repos with the same folder name
                name = project_display(group[0])
            head = project_heading(name, len(group), self.card_width())
            opts.append(Option(head, disabled=True))
            opts += self.cards(group, folder=False) if self.narrow else [
                Option(row_text(r, self.card_width()), id=r["id"]) for r in group
            ]  # fmt: skip
        if ended:
            hint = Text(f" {ended} ended · e shows", style="dim")
            opts.append(Option(hint, disabled=True))
        return opts

    def action_toggle_projects(self) -> None:
        self.by_project = not self.by_project
        self.notify("grouped by " + ("project" if self.by_project else "status"), timeout=2)
        self.rebuild()

    def update_actions(self, row: dict[str, Any] | None) -> None:
        """Tappable approval buttons, one per option, under the transcript, below what they
        approve (on a phone the tool call is folded away in the transcript)."""
        appr = row and row["status"] == "awaiting_approval" and row["pending_approval"]
        choices = (appr["options"] or {"1": "Approve", "0": "Deny"}) if appr else None
        tool = appr and appr.get("tool")
        if appr and (qs := appr.get("questions")):
            choices = {"q": f"answer: {qs[0].get('question')}", "0": "cancel the question"}
            tool = None  # the answer button says what it asks
        controllable = bool(row and row["controllable"])
        if (tool, choices, controllable) == self.actions_shown:
            return
        self.actions_shown = (tool, choices, controllable)
        box = self.query_one("#actions", Vertical)
        box.remove_children()
        box.set_class(bool(choices), "show")
        if tool:
            box.mount(Static(Text().append(f"! {tool}", style="bold yellow")))
        if choices and not controllable:
            reason = (row or {}).get("control_reason") or "Read only · answer in the owning app"
            box.mount(Static(Text(reason, style="dim")))
        for k, label in (choices or {}).items():
            no = label.lower().startswith(("no", "reject", "deny"))
            variant: ButtonVariant = "error" if no else "success" if k in "1q" else "default"
            text = label if k in "0q" else f"{k}. {label}"
            box.mount(Button(text, id=f"opt{k}", variant=variant, disabled=not controllable))

    def tick_running(self) -> None:
        """While it works: what it's running and for how long, so a long command isn't
        mistaken for a stuck screen."""
        row, log = self.current(), self.query_one("#log", Transcript)
        line = self.query_one("#running", Static)
        line.display = bool(row and row["status"] == "working" and log.last_ts)
        if line.display:
            if log.calls:
                label, ts = list(log.calls.values())[-1]
                line.update(Text(f"▸ {label} · running {since(ts)}"), layout=False)
            else:
                line.update(Text(f"… thinking · {since(log.last_ts)}"), layout=False)

    def update_queued(self, row: dict[str, Any] | None) -> None:
        """Messages waiting for the agent to be free; tap one to cancel it."""
        items = list((row or {}).get("queued") or [])
        error = (row or {}).get("queue_error")
        shown = (items, error)
        if shown == self.queued_shown:
            return
        self.queued_shown = shown
        box = self.query_one("#queued", Vertical)
        box.remove_children()
        box.display = bool(items or error)
        if error:
            box.mount(
                Static(Text(f"Delivery held: {error}. Inspect terminal/history before retrying."))
            )
        for i, text in enumerate(items):
            box.mount(Button(f"queued: {first_line(text)} · cancel", name=str(i)))

    @on(Button.Pressed, "#queued Button")
    async def unqueue_pressed(self, event: Button.Pressed) -> None:
        if self.selected:
            i = int(event.button.name or 0)
            try:
                await self.rpc("unqueue", id=self.selected, index=i)
                self.notify("Cancelled", timeout=2)
            except Exception as e:
                self.notify(str(e), severity="error", timeout=8)
            await self.poll()

    @on(Button.Pressed, "#actions Button")
    async def option_pressed(self, event: Button.Pressed) -> None:
        key = (event.button.id or "")[3:]
        if key == "q":
            self.action_answer()
        elif key == "0":
            await self.action_deny()
        elif key:
            await self.control("approve", allow=True, choice=int(key))

    @on(OptionList.OptionHighlighted, "#list")  # not the lists in dialogs
    def highlighted(self, event: OptionList.OptionHighlighted) -> None:
        listing = self.query_one("#list", OptionList)
        if listing.highlighted is None or (
            listing.get_option_at_index(listing.highlighted).id != event.option.id
        ):
            return  # discard a highlight posted before a refresh or a later navigation event
        self.select(event.option.id)
        if self.prompt_mode:
            self.query_one("#prompt", Prompt).focus()

    def select(self, sid: str | None) -> None:
        if sid and sid != self.selected:
            if sid != self.opened:
                self.opened = None
            self.selected = sid
            listing = self.query_one("#list", OptionList)
            for index, option in enumerate(listing.options):
                if option.id == sid and listing.highlighted != index:
                    listing.highlighted = index
                    break
            self.selected_pane = (self.current() or {}).get("tmux_pane")
            now = time.monotonic()
            passing = now - self.switched_at < PASSING
            self.switched_at = now
            self.stream(sid, PASSING if passing else 0)
            self.update_header(self.current())
            self.update_actions(self.current())
            self.update_queued(self.current())
            self.refresh_bindings()

    @work(exclusive=True, group="follow")
    async def clear_detail(self) -> None:
        self.stream_state = "Select a session to read its transcript"
        self.update_connection()
        self.query_one("#header", Static).update(Text("Select a session", style="dim"))
        await self.query_one("#log", Transcript).show([], self.markdown)

    @work(exclusive=True, group="follow")
    async def stream(self, sid: str, delay: float = 0) -> None:
        """Follow the session's events. If the stream drops (e.g. the daemon restarted), keep
        reconnecting, with the transcript reloaded each time, until another session is picked."""
        log = self.query_one("#log", Transcript)
        self.stream_state = "Loading transcript"
        if delay:
            await asyncio.sleep(delay)  # moving on cancels this
        self.load_history(sid)
        self.load_edited(sid)
        self.show_files(self.current())
        while True:
            row = self.current()
            try:
                it = self.follow_fn(sid)
                first = await anext(it)
                self.stream_state = "Transcript connected"
                self.update_connection()
                seen_at = row.get("seen_at") if row else None
                await log.show(first["events"], self.markdown, seen_at)
                self.update_header(first["session"])
                self.tick_running()
                async for ev in it:
                    log.add(ev)
                    if ev["kind"] in ("status_change", "approval_request"):
                        self.refresh_after_control()  # now, not at the next poll
            except (OSError, RuntimeError, StopAsyncIteration):
                pass
            if self.selected != sid:
                return
            self.stream_state = "Transcript reconnecting"
            self.update_connection()
            await asyncio.sleep(1)

    # --- navigation ---

    def on_key(self, event: events.Key) -> None:
        if (
            self.prompt_mode
            and not self.submitting
            and event.is_printable
            and self.screen is self.screen_stack[0]
        ):
            # A click on the transcript may move focus; keep subsequent typing in the draft.
            prompt = self.query_one("#prompt", Prompt)
            if self.focused is not prompt and event.character:
                event.prevent_default()
                event.stop()
                prompt.focus()
                prompt.insert(event.character)

    def action_quit_app(self) -> None:
        self.exit()

    def action_down(self) -> None:
        w = self.focused
        if isinstance(w, (OptionList, DirectoryTree)):
            w.action_cursor_down()
        elif isinstance(w, Transcript):
            w.scroll_down()

    def action_up(self) -> None:
        w = self.focused
        if isinstance(w, (OptionList, DirectoryTree)):
            w.action_cursor_up()
        elif isinstance(w, Transcript):
            w.scroll_up()

    @on(OptionList.OptionSelected, "#list")  # not the lists in dialogs
    async def action_open(self) -> None:
        if self.prompt_mode:
            self.query_one("#prompt", Prompt).focus()
            return
        row = self.current()
        if not self.narrow and row and row.get("tmux_pane"):
            await self.action_attach()
        else:
            self.action_log()

    def action_log(self) -> None:
        if self.selected:
            self.screen.remove_class("show-files", "files-view")
            self.screen.add_class("detail-view")
            self.query_one("#log", Transcript).focus()
            self.refresh_bindings()
            self.update_tapbar()

    def action_files(self) -> None:
        """Phone: a project page. Desktop: an optional browser under the session list."""
        if not self.narrow:
            shown = not self.screen.has_class("show-files")
            if shown:
                self.files_return_fullscreen = self.screen.has_class("detail-view")
                self.files_return_focus = getattr(self.focused, "id", None) or "list"
                self.screen.remove_class("detail-view")
                self.screen.add_class("show-files")
                self.query_one("#files").focus()
            else:
                self.screen.remove_class("show-files")
                self.screen.set_class(self.files_return_fullscreen, "detail-view")
                self.query_one(f"#{self.files_return_focus}").focus()
            self.refresh_bindings()
            return
        if self.screen.has_class("files-view"):
            self.screen.remove_class("files-view")
            self.query_one("#log").focus()
            self.refresh_bindings()
            self.update_tapbar()
            return
        self.screen.add_class("files-view")
        self.query_one("#files", Files).focus()
        self.update_tapbar()

    def action_leave(self) -> None:
        if self.prompt_mode:
            if self.submitting:
                return
            self.close_prompt(clear_filter=self.prompt_mode == "filter")
            return
        if self.screen.has_class("files-view"):  # back to the session
            self.screen.remove_class("files-view")
            self.query_one("#log", Transcript).focus()
        elif self.screen.has_class("show-files"):
            self.action_files()
        elif not self.screen.has_class("detail-view") and self.filter:
            self.filter = ""
            self.rebuild()
            self.update_subtitle()
        else:
            self.screen.remove_class("detail-view")
            self.query_one("#list", OptionList).focus()
        self.refresh_bindings()
        self.update_tapbar()

    def page(self) -> str:
        sc = self.screen_stack[0]  # the dashboard, even under a dialog
        return "files" if sc.has_class("files-view") else "session" if sc.has_class(
            "detail-view") else "list"  # fmt: skip

    def update_tapbar(self) -> None:
        """Phone: the big buttons along the bottom, for what this page is for."""
        if not self.narrow and not self.prompt_mode:
            if self.tapbar_shown:
                self.query_one("#tapbar").remove_children()
                self.tapbar_shown = []
            return
        page = self.page()
        if self.prompt_mode:  # typing: a phone keyboard has no esc, and enter isn't obvious
            done = {"filter": "done", "rename": "save"}.get(self.prompt_mode, "send")
            if self.prompt_mode in ("send", "queue") and self.composer_queues():
                done = "queue"
            if self.submitting:
                done = "sending…"
            wanted = [("cancel", "leave"), (done, "submit")]
        elif page == "list":
            unread = sum(1 for r in self.rows if r.get("unread"))
            waiting = sum(1 for r in self.rows if r["status"] == "awaiting_approval")
            wanted = []
            for label, a in TAPBAR[page]:
                if a == "search" and waiting:  # approving goes via its page, where you see
                    label, a = f"review {waiting}", "review"  # what; search is under more
                elif a == "digest":
                    if not unread:
                        continue
                    label = f"unread {unread}"
                wanted.append((label, a))
        else:
            wanted = TAPBAR[page]
        items = [
            (label, a)
            for label, a in wanted
            if self.prompt_mode or a == "menu" or self.check_action(a, ())
        ]
        if items == self.tapbar_shown:
            return
        self.tapbar_shown = items
        bar = self.query_one("#tapbar", Horizontal)
        bar.set_class(not self.narrow, "slim")  # a mouse needs less than a thumb
        bar.remove_children()
        buttons = [
            Button(
                label, name=a, variant=TAPBAR_VARIANT.get(a, "default"), disabled=self.submitting
            )
            for label, a in items
        ]
        for b in buttons:
            b.can_focus = False  # for tapping; Tab keeps moving between the panes
        bar.mount_all(buttons)

    @on(Button.Pressed, "#tapbar Button")
    async def tapbar_pressed(self, event: Button.Pressed) -> None:
        await self.run_action(event.button.name or "")

    def action_review(self) -> None:
        """Phone: the page of the highlighted session if it's waiting on you, else the first
        that is, with its approval buttons under what they approve."""
        r = self.current()
        if not (r and r["status"] == "awaiting_approval"):
            r = next((x for x in self.rows if x["status"] == "awaiting_approval"), None)
        if r:
            self.filter = ""
            self.update_subtitle()
            self.select(r["id"])
            self.rebuild()
            self.action_log()

    def action_submit(self) -> None:
        inp = self.query_one("#prompt", Prompt)
        if self.prompt_mode and not self.submitting:
            inp.action_submit()

    def action_menu(self) -> None:
        items = [(label, a) for label, a in MENU[self.page()] if self.check_action(a, ())]

        def chosen(action: str | None) -> None:
            if action:
                self.call_later(self.run_action, action)

        self.push_screen(Menu(items), chosen)

    # --- prompt (send / filter) ---

    def open_prompt(
        self, mode: str, placeholder: str, value: str | None = None, target: str | None = None
    ) -> None:
        if self.prompt_mode:
            self.query_one("#prompt", Prompt).focus()
            return
        target = target or self.selected
        self.prompt_return_focus = getattr(self.focused, "id", None) or "list"
        if self.prompt_return_focus not in ("list", "log", "files"):
            self.prompt_return_focus = "log" if self.screen.has_class("detail-view") else "list"
        self.prompt_mode, self.prompt_target = mode, target
        self.screen.add_class("composing")
        self.prompt_token += 1
        inp = self.query_one("#prompt", Prompt)
        inp.token, inp.submitted, inp.read_only = self.prompt_token, False, False
        sends = self.sent.get(target or "", []) if mode in ("send", "queue") else []
        inp.sends, inp.recall, inp.draft = [s["text"] for s in sends], 0, ""
        inp.placeholder = placeholder
        if value is None:
            value = self.drafts.get((mode, target or ""), "")
        inp.load_text(value)
        inp.move_cursor(inp.document.end)
        inp.add_class("show")
        inp.focus()
        box = self.query_one("#replies", Horizontal)
        box.remove_children()
        box.set_class(mode in ("send", "queue"), "show")
        if mode in ("send", "queue"):
            replies = quick_replies()[:3] if self.narrow else quick_replies()  # room to read
            box.mount_all(Button(f"› {r}" if self.narrow else r, name=r) for r in replies)
        self.update_composer()
        self.refresh_bindings()
        self.update_tapbar()

    def composer_queues(self) -> bool:
        target = next((r for r in self.rows if r["id"] == self.prompt_target), None)
        return self.prompt_mode == "queue" or bool(
            target
            and (target["status"] in ("working", "awaiting_approval") or target.get("queued"))
        )

    def update_composer(self) -> None:
        if not self.prompt_mode:
            return
        target = next((r for r in self.rows if r["id"] == self.prompt_target), None)
        name = name_of(target) if target else short_id(self.prompt_target or "")
        if self.prompt_mode in ("send", "queue"):
            gap = "\n" if self.narrow else " · "
            verb = "Queue" if self.prompt_mode == "queue" else "Reply"
            text = f"{verb} to {name} · {short_id(self.prompt_target or '')}"
            if self.submitting:
                text += f"{gap}Sending… draft preserved"
            else:
                text += gap + ("Enter queues" if self.composer_queues() else "Enter sends")
                text += " · Shift+Enter newline · Esc saves draft"
        else:
            text = (
                "Filter sessions · Enter applies · Esc clears"
                if self.prompt_mode == "filter"
                else f"Rename {name} · Enter saves · Esc cancels"
            )
        title = self.query_one("#composer-title", Static)
        title.add_class("show")
        if text != self.composer_shown:
            self.composer_shown = text
            title.update(Text(text, style="bold"))
        for reply in self.query("#replies Button").results(Button):
            reply.disabled = self.submitting

    def close_prompt(self, clear_filter: bool = False, discard: bool = False) -> None:
        inp = self.query_one("#prompt", Prompt)
        key = (self.prompt_mode or "", self.prompt_target or "")
        if self.prompt_mode in ("send", "queue"):
            if discard:
                self.drafts.pop(key, None)
            else:
                self.drafts[key] = inp.text
        if clear_filter:
            self.filter = ""
            self.rebuild()
            self.update_subtitle()
        self.prompt_mode, self.prompt_target = None, None
        self.screen.remove_class("composing")
        self.prompt_token += 1
        inp.submitted, inp.read_only = False, False
        inp.remove_class("show")
        self.query_one("#composer-title").remove_class("show")
        self.query_one("#replies", Horizontal).remove_class("show")
        focus = self.prompt_return_focus
        if focus == "log" and self.narrow and not self.screen.has_class("detail-view"):
            focus = "list"
        if focus == "files" and not self.query_one("#files").display:
            focus = "log" if self.screen.has_class("detail-view") else "list"
        self.query_one(f"#{focus}").focus()
        self.refresh_bindings()
        self.update_tapbar()

    def action_send(self) -> None:
        # Always open the box, even where sending will fail (the error says why and the text is
        # kept): otherwise what you type next would land on the list as commands (a, d, x, …).
        if self.selected:
            self.open_prompt("send", "Type a message")

    @on(Button.Pressed, "#replies Button")
    def reply_pressed(self, event: Button.Pressed) -> None:
        inp = self.query_one("#prompt", Prompt)
        if self.submitting:
            return
        inp.insert(event.button.name or "")
        inp.focus()

    @work(exclusive=True, group="edited")
    async def load_edited(self, sid: str) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#files", Files).set_edited(await self.rpc("edited", id=sid))

    @on(DirectoryTree.FileSelected, "#files")
    def file_selected(self, event: DirectoryTree.FileSelected) -> None:
        self.open_diff(str(event.path))

    @work(exclusive=True, group="diff")
    async def open_diff(self, path: str) -> None:
        from agentctl.daemon.fleet import file_diff

        diff = await asyncio.to_thread(file_diff, path)
        lines = await asyncio.to_thread(coloured, path, diff)
        self.push_screen(Diff(tilde(path), diff, lines))

    @work
    async def action_search(self) -> None:
        sid = await self.push_screen_wait(Search(self.rpc))
        if sid:
            self.filter = ""
            self.update_subtitle()
            self.opened = sid
            self.show_ended = True  # it may well be an ended one
            self.select(sid)  # before the list is rebuilt, so the highlight lands on it
            await self.poll()
            self.show_files(self.current())  # select() ran before its row was listed
            self.action_log()

    def action_filter(self) -> None:
        self.open_prompt("filter", "filter by id, title or folder · esc clears", self.filter)

    @on(TextArea.Changed, "#prompt")
    def filter_changed(self, event: TextArea.Changed) -> None:
        if self.prompt_mode == "filter":
            self.filter = event.text_area.text
            self.rebuild()
            self.update_subtitle()

    @on(Prompt.Submitted)
    async def prompt_submitted(self, event: Prompt.Submitted) -> None:
        if self.submitting or not self.prompt_mode or event.token != self.prompt_token:
            return
        mode, target, text = self.prompt_mode, self.prompt_target, event.value
        inp = self.query_one("#prompt", Prompt)
        if mode in ("send", "queue") and (not text.strip() or not target):
            inp.submitted = False
            inp.focus()
            return
        if mode == "filter":
            self.filter = text
            self.rebuild()
            self.close_prompt()
            return
        self.submitting, inp.read_only = True, True
        self.prompt_token += 1
        inp.token = self.prompt_token
        self.update_composer()
        self.refresh_bindings()
        self.update_tapbar()
        self.deliver_prompt(mode, target, text)

    @work(group="send")
    async def deliver_prompt(self, mode: str, target: str | None, text: str) -> None:
        """Keep input and rendering responsive while the daemon acknowledges a delivery."""
        inp = self.query_one("#prompt", Prompt)
        if mode in ("send", "queue") and target:
            created = time.time()
            result = await self.control(mode, sid=target, text=text)
            ok = bool(result)
            at = datetime.now().strftime("%H:%M:%S")
            entry = {
                "at": at,
                "created": created,
                "text": text,
                "outcome": result.outcome,
                "error": result.error,
            }
            if result.command_id:
                entry["id"] = result.command_id
            entries = self.sent.setdefault(target, [])
            if not any(e.get("id") == result.command_id for e in entries if result.command_id):
                entries.append(entry)
            if not ok:
                self.drafts[(mode, target)] = text
        elif mode == "rename":
            ok = bool(await self.control("rename", sid=target, title=text))
        else:
            ok = True
        self.submitting, inp.read_only, inp.submitted = False, False, False
        if ok:
            self.close_prompt(discard=True)
        else:
            inp.focus()
            self.update_composer()
            self.refresh_bindings()
            self.update_tapbar()

    # --- control ---

    async def control(self, method: str, sid: str | None = None, **params: Any) -> ControlResult:
        sid = sid or self.selected
        if not sid:
            return ControlResult("failed", "No session selected")
        try:
            r = await self.rpc(method, id=sid, **params)
            if "queued" in r:
                method = "queue"
            result = ControlResult(
                "queued" if method == "queue" else "sent", command_id=r.get("command_id")
            )
            done = r.get("chosen") or {
                "send": "sent",
                "interrupt": "interrupted",
                "close": "closed",
                "rename": "renamed",
                "queue": f"busy: queued ({len(r.get('queued') or [])} waiting)",
            }.get(method, method)
            self.notify(f"{short_id(sid)} {done}", timeout=3)
        except Exception as e:
            self.notify(str(e), severity="error", timeout=8)
            result = ControlResult("failed", str(e))
        self.refresh_after_control()
        return result

    @work(exclusive=True, group="control-refresh")
    async def refresh_after_control(self) -> None:
        await self.poll()

    async def action_approve(self) -> None:
        if self.questions():
            self.action_answer()
        else:
            await self.control("approve", allow=True)

    def questions(self) -> list[dict[str, Any]]:
        r = self.current()
        appr = r and r["status"] == "awaiting_approval" and r["pending_approval"]
        return list(appr.get("questions") or []) if appr else []

    @work
    async def action_answer(self) -> None:
        """The agent asked (AskUserQuestion): answer it in a form, typed into its menu."""
        sid, qs, r = self.selected, self.questions(), self.current()
        if r and qs and not r["controllable"]:  # e.g. the Codex desktop app has it open
            self.notify("it's open in another app: answer it there", severity="warning")
        elif sid and qs and (answers := await self.push_screen_wait(Questions(qs))):
            await self.control("answer", sid=sid, answers=answers)

    async def action_deny(self) -> None:
        await self.control("approve", allow=False)

    async def action_choose(self, n: int) -> None:
        row = next((r for r in self.rows if r["id"] == self.selected), None)
        if self.questions():
            self.action_answer()
        elif row and row["status"] == "awaiting_approval":
            await self.control("approve", allow=True, choice=n)

    async def action_interrupt(self) -> None:
        await self.control("interrupt")

    # --- copy / rename / help ---

    def action_copy(self) -> None:
        """OSC 52: lands in the clipboard of the terminal showing this, e.g. the phone's."""
        text, what = self.query_one("#log", Transcript).last_reply, "last reply"
        if not text:
            self.notify(f"no {what} to copy", timeout=3)
            return
        self.copy_to_clipboard(text)
        self.notify(f"copied the {what} ({len(text)} chars)", timeout=3)

    def action_later(self) -> None:
        if self.selected:
            to = short_id(self.selected)
            self.open_prompt("queue", f"for {to} once it's free · enter queues · esc cancels")

    @work
    async def action_digest(self) -> None:
        try:
            rows = await self.rpc("digest")
        except Exception as e:
            self.notify(str(e), severity="error")
            return
        if not rows:
            self.notify("nothing new since you last looked", timeout=3)
            return
        sid = await self.push_screen_wait(Digest(rows))
        if sid:
            self.filter = ""
            self.update_subtitle()
            self.select(sid)
            self.rebuild()
            self.action_log()  # came to read what's new

    def action_rename(self) -> None:
        r = self.current()
        if r:
            self.open_prompt("rename", "new name · empty restores the agent's · esc cancels",
                             r["title"] or "")  # fmt: skip

    def action_help(self) -> None:
        self.push_screen(Help())

    # --- new / adopt / close ---

    @work
    async def action_new(self) -> None:
        if self.agents is None:
            from agentctl.setup import AGENTS, agent_exe

            found = await asyncio.gather(*(asyncio.to_thread(agent_exe, a) for a in AGENTS))
            self.agents = [a for a, exe in zip(AGENTS, found, strict=True) if exe]
        rows = sorted(self.rows, key=lambda r: r["last_activity"], reverse=True)
        cur = self.current()
        folders = [cur["cwd"]] if cur and cur["cwd"] else []
        folders = list(dict.fromkeys(folders + [r["cwd"] for r in rows if r["cwd"]]))
        choice = await self.push_screen_wait(NewSession(self.agents, folders[:8]))
        if not choice:
            return
        agent, folder = choice
        params: dict[str, Any] = {"agent": agent, "cwd": folder, "name": None, "extra": []}
        try:
            r = await self.rpc("launch", **params, path=os.environ.get("PATH", ""))
        except Exception as e:
            self.notify(str(e), severity="error", timeout=10)
            return
        await self.jump(r["socket"], r["pane"])

    @work(exclusive=True, group="teams")
    async def action_teams(self) -> None:
        from agentctl.tui.teams import TeamsScreen

        while True:
            intent = await self.push_screen_wait(TeamsScreen(self.rpc))
            self.on_resize()  # the terminal may have resized while the dashboard was covered
            if not intent:
                return
            if intent.action == "new":
                await self.action_new().wait()
                continue
            if intent.session_id:
                await self.poll()
                self.select(intent.session_id)
                self.rebuild()
                if intent.action == "reply":
                    self.open_prompt(
                        "send",
                        "message to coordinator or worker · enter sends",
                        value=intent.text,
                        target=intent.session_id,
                    )
                elif intent.action == "transcript":
                    self.action_log()
                elif intent.action == "terminal":
                    await self.action_attach()
            return

    async def jump(self, sock: str | None, pane: str) -> None:
        """Into the agent's pane until ctrl-] d (or it exits), then back here on that session.
        In the ctrl-] w popup the agent is under the popup: close it instead."""
        from agentctl.cli import _attach

        popup = os.environ.get("TMUX", "").split(",")[0] == sock
        with self.suspend():
            _attach(sock, pane)
        if popup:
            self.exit()
            return
        await self.poll()
        row = next((r for r in self.rows if r["tmux_pane"] == pane), None)
        if row:
            self.select(row["id"])
            self.rebuild()

    @work
    async def action_adopt(self) -> None:
        from agentctl.cli import AdoptError, DaemonError, adopt_plan, adopt_run

        if not self.selected:
            return
        try:
            plan = await asyncio.to_thread(adopt_plan, self.selected, False)
        except (AdoptError, DaemonError) as e:
            self.notify(str(e), severity="error", timeout=10)
            return
        if not await self.push_screen_wait(Confirm(plan.question, "Move it here")):
            return
        try:
            await asyncio.to_thread(adopt_run, plan)
        except (AdoptError, DaemonError) as e:
            self.notify(str(e), severity="error", timeout=10)
            return
        self.notify(f"{short_id(plan.session['id'])} is now in agentctl", timeout=5)
        await self.poll()

    @work
    async def action_hide(self) -> None:
        r = self.current()
        if not r:
            return
        sid = r["id"]
        if not await self.push_screen_wait(
            Confirm(
                "Hide this session? Its agent keeps running; new activity can restore it.",
                "Hide only",
            )
        ):
            return
        try:
            await self.rpc("hide", id=sid)
            self.removed = sid
            self.notify(f"Hidden {short_id(sid)} · z unhides it", timeout=6)
        except Exception as e:
            self.notify(str(e), severity="error", timeout=8)
        await self.poll()

    @work
    async def action_close(self) -> None:
        r = self.current()
        if not r:
            return
        name, sid = r["title"] or short_cwd(r["cwd"]), r["id"]
        if r["tmux_pane"]:
            q = f"Quit {name} and hide it? z only unhides it; o resumes the stopped chat."
        else:
            q = f"Remove {name} from the list? Nothing is deleted; it's back if it gets active."
        if not await self.push_screen_wait(
            Confirm(q, "Quit and remove" if r["tmux_pane"] else "Remove")
        ):
            return
        try:
            if r["tmux_pane"]:
                await self.rpc("close", id=sid)
            await self.rpc("hide", id=sid)
            self.removed = sid
            self.notify(f"Hidden {short_id(sid)} · z unhides it (does not restart it)", timeout=6)
        except Exception as e:
            self.notify(str(e), severity="error", timeout=8)
        await self.poll()

    async def action_undo_remove(self) -> None:
        sid, self.removed = self.removed, None
        if sid:
            try:
                await self.rpc("unhide", id=sid)
                self.notify(f"{short_id(sid)} is back", timeout=3)
            except Exception as e:
                self.notify(str(e), severity="error", timeout=8)
            await self.poll()
            self.select(sid)
            self.rebuild()

    @work
    async def action_results(self) -> None:
        row = self.current()
        if not row:
            return
        try:
            report = await self.rpc("review", id=row["id"])
        except Exception as e:
            if "unknown method" not in str(e) or "review" not in str(e):
                self.notify(str(e), severity="error")
                return
            # An editable install can update this UI while an older daemon is still running.
            # Its existing tail API supplies the same local evidence without restarting agents.
            from agentctl.daemon.fleet import review_turn
            from agentctl.models import Session, SessionEvent

            try:
                snapshot = await self.rpc("tail", id=row["id"], n=500)
                session = Session.model_validate(snapshot["session"])
                events = [SessionEvent.model_validate(ev) for ev in snapshot["events"]]
                report = await asyncio.to_thread(review_turn, session, events)
            except Exception as fallback_error:
                self.notify(str(fallback_error), severity="error")
                return
        self.push_screen(Review(name_of(row), report))

    async def refresh_history(self, sid: str) -> None:
        history = await self.rpc("history", id=sid)
        if isinstance(history, list):
            # Keep local connection failures which never reached the daemon.
            local = [e for e in self.sent.get(sid, []) if "id" not in e]
            self.sent[sid] = [*history, *local]

    @work(exclusive=True, group="history")
    async def load_history(self, sid: str) -> None:
        with contextlib.suppress(Exception):
            await self.refresh_history(sid)

    @work
    async def action_history(self) -> None:
        r = self.current()
        if not r:
            return
        arrived: set[str] = set()
        with contextlib.suppress(Exception):
            await self.refresh_history(r["id"])
        with contextlib.suppress(Exception):  # which sends show up in its transcript
            arrived = user_texts((await self.rpc("tail", id=r["id"], n=500))["events"])
        title = r["title"] or short_id(r["id"])
        text = await self.push_screen_wait(History(title, self.sent.get(r["id"], []), arrived))
        if text:
            self.open_prompt(
                "send", f"message to {short_id(r['id'])} · enter sends", text, target=r["id"]
            )

    async def action_refresh(self) -> None:
        """Reload everything: list, transcript, files."""
        self.shape = []
        await self.poll()
        self.restream()
        self.query_one("#files", Files).reload()
        self.notify("refreshed", timeout=2)

    def action_toggle_markdown(self) -> None:
        self.markdown = not self.markdown
        self.notify("replies: " + ("rendered" if self.markdown else "raw text"), timeout=2)
        self.restream()

    def action_toggle_notify(self) -> None:
        self.notify_on = not self.notify_on
        self.update_subtitle()
        self.notify(f"notifications {'on' if self.notify_on else 'off'}", timeout=2)

    async def action_attach(self) -> None:
        if not self.selected:
            return
        try:
            r = await self.rpc("pane", id=self.selected)
        except Exception as e:
            self.notify(str(e), severity="error", timeout=8)
            return
        await self.jump(r["socket"], r["pane"])


def mac_notify(msg: str) -> None:
    """macOS notification; the text is an argv item, never part of the AppleScript source."""
    if shutil.which("osascript"):
        script = [
            "-e",
            "on run argv",
            "-e",
            'display notification (item 1 of argv) with title "agentctl"',
            "-e",
            "end run",
        ]
        subprocess.Popen(
            ["osascript", *script, msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
