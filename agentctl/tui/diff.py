"""A file's changes since the last commit, with line numbers and syntax colours."""

import re
from dataclasses import dataclass

from pygments.lexers import get_lexer_for_filename  # type: ignore[import-untyped]
from pygments.util import ClassNotFound  # type: ignore[import-untyped]
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import ScrollableContainer, Vertical
from textual.content import Content
from textual.highlight import HighlightTheme, highlight
from textual.screen import ModalScreen
from textual.widgets import Static

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)")


@dataclass
class Line:
    sign: str  # "+", "-", " ", or "@" for the gap before a hunk
    number: int  # in the file as it is now; for a removed line, as it was
    text: Content


class Colours(HighlightTheme):
    STYLES = {token: s.replace(" underline", "") for token, s in HighlightTheme.STYLES.items()}


def parse_diff(diff: str) -> list[Line]:
    """The hunks of a one-file unified diff; nothing if it has none (a message, a binary)."""
    out: list[Line] = []
    old = new = 0
    for raw in diff.removesuffix("\n").split("\n"):
        if m := HUNK.match(raw):
            old, new = int(m[1]), int(m[2])
            out.append(Line("@", 0, Content(m[3])))
        elif not out or raw.startswith("\\"):  # the file header; "\ No newline at end of file"
            continue
        elif raw.startswith("-"):
            out.append(Line("-", old, Content(raw[1:])))
            old += 1
        else:
            sign = "+" if raw.startswith("+") else " "
            out.append(Line(sign, new, Content(raw[1:])))
            new += 1
            old += sign == " "
    return out


def coloured(path: str, diff: str) -> list[Line]:
    """parse_diff with syntax colours. Slow for a big diff: call it in a thread.
    ponytail: only the hunks are lexed, so one that starts inside a multi-line string is
    coloured as code; lex the whole file if that matters."""
    lines = parse_diff(diff)
    try:
        language = get_lexer_for_filename(path).aliases[0]
    except (ClassNotFound, IndexError):
        return lines
    for signs in (" -", " +"):  # each version of the file on its own; context ends up as new
        side = [ln for ln in lines if ln.sign in signs]
        code = "\n".join(ln.text.plain for ln in side)
        styled = highlight(code, language=language, theme=Colours).split("\n")
        for ln, text in zip(side, styled, strict=False):
            if text.plain == ln.text.plain.expandtabs(8):  # a lexer may drop blank lines
                ln.text = text
    return lines


def render_diff(lines: list[Line], width: int, tint: bool) -> Content:
    """One row per line. `tint` gives changed lines a full-width background; ANSI themes have
    no shades to do that with, so there the sign and number carry the colour."""
    digits = len(str(max((ln.number for ln in lines), default=0)))
    width = max([width, *(ln.text.cell_length + digits + 3 for ln in lines)]) if tint else 0
    rows = []
    for i, ln in enumerate(lines):
        if ln.sign == "@":
            gap = "⋯".rjust(digits) + "  "
            rows.append(Content.assemble((gap, "dim"), (ln.text.plain, "dim")) if i else None)
            continue
        colour = {"+": "$success", "-": "$error"}.get(ln.sign, "")
        row = Content.assemble(
            (f"{ln.number:>{digits}} ", colour or "dim"), (f"{ln.sign} ", f"bold {colour}"), ln.text
        )
        if tint and colour:
            row = row.pad_right(width - row.cell_length).stylize_before(f"on {colour} 12%")
        rows.append(row)
    return Content("\n").join([row for row in rows if row is not None])


class Diff(ModalScreen[None]):
    DEFAULT_CSS = """
    Diff { align: center middle; }
    Diff > Vertical { width: 95%; height: 90%; border: round $accent; background: $surface; }
    Diff #diff-title { height: 1; padding: 0 1; margin-bottom: 1; }
    Diff ScrollableContainer { height: 1fr; padding: 0 1; scrollbar-size: 1 1; }
    Diff #diff-body { width: auto; text-wrap: nowrap; }
    Diff.narrow #diff-body { width: 100%; text-wrap: wrap; }
    """
    BINDINGS = [Binding("escape,q,Q", "dismiss", "close")]

    def __init__(self, path: str, diff: str, lines: list[Line]) -> None:
        super().__init__()
        self.path, self.diff, self.lines = path, diff, lines

    def compose(self) -> ComposeResult:
        narrow = self.app.size.width < 80
        self.set_class(narrow, "narrow")
        title = Content.assemble((self.path, "bold"))
        for sign, mark, colour in (("+", "+", "$success"), ("-", "−", "$error")):
            if n := sum(ln.sign == sign for ln in self.lines):
                title += Content.styled(f"  {mark}{n}", colour)
        body = Content(self.diff)  # why there's no diff
        if self.lines:
            inside = int(self.app.size.width * 0.95) - 5  # the border, padding and scrollbar
            tint = not self.app.native_ansi_color
            body = render_diff(self.lines, 0 if narrow else inside, tint)
        with Vertical():
            yield Static(title, id="diff-title")
            with ScrollableContainer():
                yield Static(body, id="diff-body")
