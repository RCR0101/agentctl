"""agentctl's own truecolor theme, next to Textual's."""

from rich.terminal_theme import TerminalTheme
from textual.theme import BUILTIN_THEMES, Theme

AGENTCTL = Theme(
    name="agentctl",
    primary="#6ea8fe",
    secondary="#67d4e0",
    accent="#67d4e0",
    warning="#f0b35a",
    error="#f2727f",
    success="#6fd08c",
    foreground="#d5dae5",
    background="#0e1116",
    surface="#141920",
    panel="#222934",
)
THEMES = {**BUILTIN_THEMES, AGENTCTL.name: AGENTCTL}


def rgb(colour: str) -> tuple[int, int, int]:
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)


# What "yellow", "cyan" etc. in status text become in every dark truecolor theme: the same
# colours as above, so a status looks alike in the list, the header and the buttons.
STATUS_COLOURS = TerminalTheme(
    rgb("#0e1116"),
    rgb("#d5dae5"),
    [rgb(c) for c in ("#0e1116", "#f2727f", "#6fd08c", "#f0b35a",
                      "#6ea8fe", "#c49bf0", "#67d4e0", "#d5dae5")],
    [rgb(c) for c in ("#5b6675", "#ff8f9a", "#8be3a5", "#ffc97a",
                      "#93bfff", "#d8b8ff", "#8ce6f0", "#ffffff")],
)  # fmt: skip
