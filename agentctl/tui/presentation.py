"""Session rows and their headings, shared by both dashboard layouts."""

import re
import textwrap
from typing import Any

from rich.style import Style
from rich.text import Text

from agentctl.cli import (
    age,
    agent_label,
    cache_text,
    ctx_text,
    short_cwd,
)

GROUP_STYLE = {  # the mark before each session, and its group's banner
    "awaiting_approval": ("!", "bold black on yellow"),
    "awaiting_input": ("?", "bold black on cyan"),
    "working": ("●", "bold black on green"),
    "idle": ("○", "bold black on white"),
    "ended": ("·", "bold white on bright_black"),
}
COLOUR = {"awaiting_approval": "yellow", "awaiting_input": "cyan", "working": "green"}
SAID = {"assistant": "◆ ", "user": "› ", "tool": "▸ "}
CONTEXT_WARN = 60  # % of the context window: where ctx_text turns yellow
TITLE_ROOM = 18  # columns a title keeps before the details beside it start dropping out


def group_heading(status: str, label: str, count: int, width: int, more: str = "") -> Text:
    """Full-width status banners, recognizable by text and markers as well as color."""
    marker, style = GROUP_STYLE[status]
    heading = Text(
        f" [{marker}] {label} ({count}){more} ",
        style=Style.parse(style),  # parsed here, so its colours are the theme's and not CSS's
        no_wrap=True,
        overflow="crop",
    )
    heading.truncate(max(width, 1), overflow="crop")
    heading.pad_right(max(width - heading.cell_len, 0))
    return heading


def project_heading(name: str, count: int, width: int) -> Text:
    """` agentctl ───────── 4`"""
    head = Text(f" {name} ", style="bold cyan", no_wrap=True, overflow="ellipsis")
    head.truncate(max(width - 6, 1), overflow="ellipsis")
    rule = "─" * max(width - head.cell_len - len(str(count)) - 1, 0)
    return Text(no_wrap=True).append_text(head).append(f"{rule} {count}", style="dim")


def plain_md(text: str) -> str:
    """Markdown's marks out of a one-line preview: [text](url) -> text; *, `, # dropped (not
    _, which is in too many names)."""
    return re.sub(r"[*`#]", "", re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text))


def row_text(r: dict[str, Any], width: int, project: bool = False, said: int = 0) -> Text:
    """One line per session: its status mark and task, then who and how long ago at the right
    edge. A second line only when there's something to act on or read: what it wants approved,
    the tool it's running, an unread reply. With `said` (phone cards, which have no transcript
    beside them), up to that many lines of what it last said. Ids and paths are in the header."""
    status, unread = r["status"], r.get("unread")
    mark, colour = GROUP_STYLE[status][0], COLOUR.get(status, "dim")
    # (when to drop it, the higher the sooner; the cell), left to right
    cells: list[tuple[int, Text]] = []
    if r.get("conflicts"):
        cells.append((2, Text("overlap", style="yellow")))
    if r.get("queued"):
        cells.append((3, Text(f"{len(r['queued'])} queued", style="cyan")))
    if unread:
        cells.append((1, Text(f"{unread} new", style="bold cyan")))
    used, window = r.get("context_tokens"), r.get("context_window")
    if used and window and used * 100 >= window * CONTEXT_WARN and status != "ended":
        cells.append((4, Text("ctx ", style="dim").append_text(ctx_text(r, short=True))))
    cache = cache_text(r, short=True)
    if cache.plain and cache.style == "yellow" and status != "working":
        cells.append((5, Text("cache ", style="dim").append_text(cache)))
    if project:
        name = Text(str(r.get("project") or short_cwd(r["cwd"])), style="cyan")
        name.truncate(16, overflow="ellipsis")
        cells.append((6, name))
    cells.append((0, Text(agent_label(r), style="dim")))
    cells.append((0, Text(age(r["last_activity"]).rjust(3), style="dim")))

    def room() -> int:
        return width - 2 - sum(c.cell_len + 2 for _, c in cells)

    while room() < TITLE_ROOM and (least := max(p for p, _ in cells)):
        cells = [(p, c) for p, c in cells if p != least]
    quiet = "dim" if status == "ended" else "bold" if unread or status == "working" else ""
    title = Text(r["title"] or short_cwd(r["cwd"]))
    title.stylize("bold yellow" if status == "awaiting_approval" else quiet)
    title.truncate(max(room(), 1), overflow="ellipsis", pad=True)
    t = Text(no_wrap=True, overflow="ellipsis")
    t.append(f"{mark} ", style=f"bold {colour}").append_text(title)
    for _, c in cells:
        t.append("  ").append_text(c)

    text, style, preview = "", "dim", r.get("preview")
    if status == "awaiting_approval":
        appr = r.get("pending_approval") or {}
        text, style = appr.get("tool") or "wants your approval", "yellow"
        if qs := appr.get("questions"):
            more = f" (+{len(qs) - 1} more)" if len(qs) > 1 else ""
            text = f"{qs[0].get('question')}{more}"
    elif preview and status != "ended" and (said or unread or status == "working"):
        text = SAID.get(preview["kind"], "") + plain_md(preview["text"])
    for ln in textwrap.wrap(text, max(width - 2, 10), max_lines=said or 1, placeholder="…"):
        t.append("\n  ").append(ln, style=style)
    return t
