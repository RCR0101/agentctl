"""Keyboard and mouse team graph, connection editor, and assignment review."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Select, Static, TextArea, Tree

from agentctl.cli import AGENT
from agentctl.tui.presentation import COLOUR, GROUP_STYLE

Rpc = Callable[..., Awaitable[Any]]
# Textual renamed its no-selection sentinel; keep the supported older releases working.
NO_SELECTION = getattr(Select, "NULL", Select.BLANK)


@dataclass(frozen=True)
class TeamIntent:
    action: str
    session_id: str | None = None
    text: str | None = None


class TeamForm(ModalScreen[dict[str, Any] | None]):
    DEFAULT_CLASSES = "teams-dialog"
    DEFAULT_CSS = """
    TeamForm { align: center middle; }
    TeamForm > VerticalScroll { width: 92%; max-width: 78; height: auto; max-height: 90%;
        padding: 1 2; background: $surface; border: round $accent; }
    TeamForm .caption { height: auto; margin-top: 1; text-style: bold; color: $text-muted; }
    TeamForm .form-title { color: $text; margin: 0 0 1 0; }
    TeamForm .hint { color: $text-muted; margin: 1 0; }
    TeamForm TextArea { height: 7; }
    TeamForm Horizontal { height: auto; align-horizontal: right; }
    TeamForm Button { min-width: 10; margin-left: 1; }
    """
    BINDINGS = [Binding("escape", "dismiss(None)", "cancel")]

    def __init__(
        self, kind: str, sessions: list[dict[str, Any]], values: dict[str, Any] | None = None
    ) -> None:
        super().__init__()
        self.kind, self.sessions, self.values = kind, sessions, values or {}

    def compose(self) -> ComposeResult:
        v = self.values
        worker = self.kind == "worker"
        with VerticalScroll():
            yield Static(
                "Connect worker" if worker else "Team details", classes="caption form-title"
            )
            yield Static("Role" if worker else "Name", classes="caption")
            yield Input(v.get("role" if worker else "name", ""), id="name")
            yield Static("Session" if worker else "Coordinator session", classes="caption")
            options = [
                (f"{s.get('title') or s['id'][:12]} [{s['source']}] {s['status']}", s["id"])
                for s in self.sessions
            ]
            selected = v.get("session_id" if worker else "coordinator")
            yield Select(
                options,
                value=selected if selected in [o[1] for o in options] else NO_SELECTION,
                prompt="Choose a session",
                id="session",
            )
            yield Static("Worker scope" if worker else "Goal", classes="caption")
            yield TextArea(v.get("brief" if worker else "goal", ""), id="scope")
            if worker:
                yield Static(
                    "Intended model for fresh assignments (blank: agent default)", classes="caption"
                )
                yield Input(v.get("model", ""), id="model")
                yield Static("Connection permission", classes="caption")
                yield Select(
                    [
                        ("Observe — read only", "observe"),
                        ("Propose — human approves each assignment", "propose"),
                        ("Delegate — coordinator can send work", "delegate"),
                    ],
                    value=v.get("permission", "propose"),
                    allow_blank=False,
                    id="permission",
                )
            else:
                yield Static("Maximum worker routing grant", classes="caption")
                yield Select(
                    [
                        ("Observe — read only", "observe"),
                        ("Propose — human approves assignments", "propose"),
                        ("Delegate — coordinator can send assignments", "delegate"),
                    ],
                    value=v.get("permission_ceiling", "propose"),
                    allow_blank=False,
                    id="permission-ceiling",
                )
            yield Static("Saving sends no messages. Active runs pause for review.", classes="hint")
            with Horizontal():
                yield Button("Save", id="save", variant="primary")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        name = self.query_one("#name", Input).value.strip()
        session = self.query_one("#session", Select).value
        scope = self.query_one("#scope", TextArea).text.strip()
        if not name or session is NO_SELECTION or (self.kind != "worker" and not scope):
            self.notify("Choose a session and fill in the name and goal", severity="warning")
            return
        if self.kind == "worker":
            self.dismiss(
                {
                    "role": name,
                    "session_id": session,
                    "brief": scope,
                    "model": self.query_one("#model", Input).value.strip(),
                    "permission": self.query_one("#permission", Select).value,
                }
            )
        else:
            self.dismiss(
                {
                    "name": name,
                    "coordinator": session,
                    "goal": scope,
                    "permission_ceiling": self.query_one("#permission-ceiling", Select).value,
                }
            )


class TeamDetail(ModalScreen[str | None]):
    DEFAULT_CLASSES = "teams-dialog"
    DEFAULT_CSS = """
    TeamDetail { align: center middle; }
    TeamDetail > VerticalScroll { width: 92%; max-width: 104; height: 90%;
        padding: 1 2; background: $surface; border: round $accent; }
    TeamDetail .caption { margin: 1 0; text-style: bold; color: $secondary; }
    TeamDetail .detail-title { padding-bottom: 1;
        border-bottom: solid $panel; }
    TeamDetail Horizontal { height: auto; layout: grid; grid-size: 2;
        grid-gutter: 0 1; margin-top: 1; }
    TeamDetail Button { width: 1fr; min-width: 0; }
    TeamDetail TextArea { height: 12; }
    """
    BINDINGS = [Binding("escape", "dismiss(None)", "close")]

    def __init__(
        self,
        title: str,
        sections: list[tuple[str, str]],
        actions: list[tuple[str, str]] | None = None,
    ) -> None:
        super().__init__()
        self.heading, self.sections, self.actions = title, sections, actions or []

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text(self.heading, style="bold"), classes="detail-title")
            for heading, content in self.sections:
                yield Static(heading, classes="caption")
                # Full selectable text, including the end of long replies.
                yield Static(Text(content))
            with Horizontal():
                for label, action in self.actions:
                    yield Button(label, id=action)
                yield Button("Close", id="close")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None if event.button.id == "close" else event.button.id)


# status -> its mark and colour; the first ones are waiting for you
ASSIGNMENT = {
    "proposed": ("!", "yellow"), "blocked": ("!", "yellow"), "unknown": ("!", "yellow"),
    "reported_complete": ("?", "cyan"), "queued": ("○", "dim"), "waiting": ("○", "dim"),
    "sending": ("●", "green"), "sent": ("●", "green"), "accepted": ("✓", "green"),
    "failed": ("✗", "red"), "cancelled": ("·", "dim"),
}  # fmt: skip
RUN = {"running": ("●", "green"), "paused": ("○", "yellow")}
PERMISSION = {
    "observe": "observe: read only",
    "propose": "propose: you approve each assignment",
    "delegate": "delegate: the coordinator sends work itself",
}


def assignment_label(a: dict[str, Any]) -> Text:
    """Its mark, the request's first line, then the status and what it waits for."""
    mark, colour = ASSIGNMENT.get(a["status"], ("·", "dim"))
    label = Text().append(f"{mark} ", style=colour).append(a["text"].splitlines()[0][:60])
    status = a["status"].replace("_", " ")
    if a.get("after") and a["status"] in ("proposed", "queued", "blocked"):
        status += f" after {len(a['after'])}"
    return label.append(f"  {status}", style="dim")


def session_mark(session: dict[str, Any]) -> Text:
    status = session.get("status", "ended")
    return Text().append(f"{GROUP_STYLE[status][0]} ", style=COLOUR.get(status, "dim"))


def heading(text: str, count: int) -> Text:
    return Text().append(text, style="bold cyan").append(f"  {count}", style="dim")


def facts(
    title: str,
    state: str,
    rows: list[tuple[str, str]],
    sections: list[tuple[str, str]],
    note: str = "",
) -> Text:
    """The inspector's one layout: what it is, its details in a column, longer text, a note.
    One Text, so it can all be selected."""
    t = Text().append(title, style="bold").append(f"  {state}", style="dim")
    for i, (key, value) in enumerate((k, v) for k, v in rows if v):
        t.append("\n" if i else "\n\n").append(f"{key:<12}", style="dim").append(value)
    for head, body in sections:
        if body:
            t.append(f"\n\n{head}\n", style="bold cyan").append(body)
    return t.append(f"\n\n{note}" if note else "", style="dim")


class TeamsScreen(ModalScreen[TeamIntent | None]):
    """Tree edges carry grants; selection opens a complete inspector or editor."""

    DEFAULT_CLASSES = "teams-dialog"
    DEFAULT_CSS = """
    TeamsScreen { background: $background; }
    TeamsScreen #team-frame { width: 100%; height: 1fr; }
    TeamsScreen #team-title { height: 1; padding: 0 1; background: $panel; }
    TeamsScreen #team-picker { display: none; margin: 0 1; }
    TeamsScreen #team-picker.several { display: block; }
    TeamsScreen #team-body { height: 1fr; border-top: solid $panel; }
    TeamsScreen #team-body:ansi { border-top: solid ansi_bright_black; }
    TeamsScreen #team-graph { width: 43%; border-right: solid $panel; padding: 0 1;
                              background: $surface; }
    TeamsScreen #team-inspector { width: 1fr; padding: 0 2; }
    TeamsScreen #team-info { height: auto; margin-bottom: 1; }
    /* one line each with a mouse; phones get tall ones, for tapping */
    TeamsScreen .toolbar { height: auto; layout: grid; grid-size: 4; grid-gutter: 0 1; }
    TeamsScreen #team-actions { padding: 0 1; }
    TeamsScreen #team-inspector .toolbar { grid-size: 3; }
    TeamsScreen Button { min-width: 0; width: 1fr; height: 1; border: none !important; }
    TeamsScreen.roomy #team-actions { layout: horizontal; }
    TeamsScreen.roomy #team-actions Button { width: auto; padding: 0 1; margin-right: 1; }
    TeamsScreen.narrow Button { height: 3; text-wrap: wrap; content-align: center middle; }
    TeamsScreen .toolbar Button.-default { background: $panel; }
    TeamsScreen #back { display: none; }
    TeamsScreen.narrow #back { display: block; }
    TeamsScreen #team-graph, TeamsScreen #team-inspector { scrollbar-size: 1 1;
        scrollbar-color: $panel; scrollbar-color-hover: $accent;
        scrollbar-background: $background; overflow-x: hidden; }
    TeamsScreen #team-error { height: auto; color: $error; padding: 0 1; display: none; }
    TeamsScreen.narrow #team-body { layout: vertical; }
    TeamsScreen.narrow #team-graph { width: 100%; height: 40%; border-right: none; padding: 0; }
    TeamsScreen.narrow #team-inspector { width: 100%; height: 1fr; padding: 0 1; }
    TeamsScreen.narrow .toolbar { grid-size: 3; grid-rows: 3; grid-gutter: 1 1; }
    """
    BINDINGS = [
        Binding("escape", "dismiss(None)", "back"),
        Binding("r", "reload", "refresh"),
        Binding("n", "create", "new team"),
    ]

    def __init__(self, rpc: Rpc) -> None:
        super().__init__()
        self.rpc = rpc
        self.teams: list[dict[str, Any]] = []
        self.team: dict[str, Any] | None = None
        self.selection: tuple[str, str] = ("team", "")
        self.signature = ""
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="team-frame"):
            yield Static("Teams", id="team-title")
            yield Select([], prompt="Choose a team", id="team-picker", compact=True)
            with Horizontal(classes="toolbar", id="team-actions"):
                for label, action in [
                    ("New team", "new"),
                    ("Edit team", "edit-team"),
                    ("Connect worker", "connect"),
                    ("New session", "new-session"),
                    ("MCP setup", "setup"),
                    ("Start run", "start"),
                    ("Pause", "pause"),
                    ("End run", "end"),
                    ("Brief coordinator", "brief"),
                    ("Wake on results: off", "wake"),
                    ("Back", "back"),
                ]:
                    yield Button(
                        label, id=action, variant="primary" if action == "start" else "default"
                    )
            yield Static("", id="team-error")
            with Horizontal(id="team-body"):
                graph: Tree[Any] = Tree("No team selected", id="team-graph")
                graph.auto_expand = False  # selecting a node, as each redraw does, would fold it
                yield graph
                with VerticalScroll(id="team-inspector"):
                    yield Static(
                        "Create a team, choose its coordinator, then connect workers.",
                        id="team-info",
                    )
                    with Horizontal(classes="toolbar"):
                        for label, action in [
                            ("Inspect / Review", "inspect"),
                            ("Edit connection", "edit"),
                            ("Disconnect", "disconnect"),
                            ("Take over", "hold"),
                            ("Open transcript", "transcript"),
                            ("Reply", "reply"),
                            ("Open terminal", "terminal"),
                        ]:
                            yield Button(label, id=action)
        yield Footer()

    async def on_mount(self) -> None:
        self.on_resize()
        await self.reload()
        self.set_interval(2, self.reload)

    def on_resize(self) -> None:
        self.set_class(self.size.width < 80, "narrow")
        self.set_class(self.size.width >= 130, "roomy")  # every action fits on one line

    async def reload(self) -> None:
        if self.busy or self.app.screen is not self:
            return
        try:
            teams = await self.rpc("teams_list")
            signature = json.dumps(teams, sort_keys=True)
            if signature == self.signature:
                return
            self.signature, self.teams = signature, teams
            old = self.team["id"] if self.team else None
            self.team = next((t for t in teams if t["id"] == old), teams[0] if teams else None)
            picker = self.query_one("#team-picker", Select)
            with picker.prevent(Select.Changed):
                picker.set_options([(t["name"], t["id"]) for t in teams])
                picker.value = self.team["id"] if self.team else NO_SELECTION
            picker.set_class(len(teams) > 1, "several")
            self.draw()
            self.query_one("#team-error", Static).display = False
        except Exception as error:
            box = self.query_one("#team-error", Static)
            box.update(Text(str(error)))
            box.display = True

    async def action_reload(self) -> None:
        self.signature = ""
        await self.reload()

    @on(Select.Changed, "#team-picker")
    def picked(self, event: Select.Changed) -> None:
        self.team = next((t for t in self.teams if t["id"] == event.value), None)
        self.selection = ("team", "")
        self.draw()

    def draw(self) -> None:
        tree = self.query_one("#team-graph", Tree)
        tree.clear()
        t = self.team
        self.update_controls()
        state = ((t or {}).get("run") or {}).get("state") or "not started"
        mark, colour = RUN.get(state, ("○", "dim"))
        title = Text().append("◆ Teams", style="bold cyan")
        if t:
            title.append(f"   {mark} {state}", style=colour)
        self.query_one("#team-title", Static).update(title)
        if not t:
            tree.root.set_label("No teams yet")
            return
        tree.root.set_label(Text(t["name"], style="bold"))
        tree.root.data = ("team", "")
        coordinator = t.get("coordinator_session") or {}
        name = coordinator.get("title") or t["coordinator"][:12]
        root = tree.root.add(
            session_mark(coordinator).append(name).append("  coordinator", "dim"),
            ("coordinator", t["coordinator"]),
            expand=True,
        )
        for m in t["workers"]:
            session = m.get("session") or {}
            label = session_mark(session).append(m["role"])
            if not m["enabled"]:
                label.append("  disconnected", "dim")
            elif m["held"]:
                label.append("  you have control", "yellow")
            else:
                label.append(f"  {m['permission']}", "dim")
            root.add_leaf(label, ("worker", m["id"]))
        assignments = tree.root.add(
            heading("Assignments", len(t["assignments"])), ("team", ""), expand=True
        )
        for a in reversed(t["assignments"]):
            assignments.add_leaf(
                assignment_label(a),
                ("assignment", a["id"]),
            )
        proposals = [p for p in t.get("proposals", []) if p["status"] == "pending"]
        pending_nodes = []
        if proposals:
            pending = tree.root.add(
                heading("Setup proposals", len(proposals)), ("team", ""), expand=True
            )
            for proposal in proposals:
                pending_nodes.append(
                    pending.add_leaf(
                        Text()
                        .append("! ", "yellow")
                        .append(f"{len(proposal['changes'])} worker changes"),
                        ("proposal", proposal["id"]),
                    )
                )
        if self.selection[0] == "proposal" and all(
            self.selection[1] != proposal["id"] for proposal in proposals
        ):
            self.selection = ("team", "")
        tree.root.expand()
        for node in [tree.root, root, *root.children, *assignments.children, *pending_nodes]:
            if node.data == self.selection:
                # once the rebuilt lines exist; before that the cursor lands on the root
                self.call_after_refresh(tree.move_cursor, node)
                break
        self.inspect_summary()

    @on(Tree.NodeSelected, "#team-graph")
    @on(Tree.NodeHighlighted, "#team-graph")
    def selected(self, event: Tree.NodeSelected[Any] | Tree.NodeHighlighted[Any]) -> None:
        if event.node.data:
            self.selection = event.node.data
            self.inspect_summary()

    def worker(self) -> dict[str, Any] | None:
        return next(
            (
                m
                for m in (self.team or {}).get("workers", [])
                if self.selection == ("worker", m["id"])
            ),
            None,
        )

    def assignment(self) -> dict[str, Any] | None:
        return next(
            (
                a
                for a in (self.team or {}).get("assignments", [])
                if self.selection == ("assignment", a["id"])
            ),
            None,
        )

    def proposal(self) -> dict[str, Any] | None:
        return next(
            (
                proposal
                for proposal in (self.team or {}).get("proposals", [])
                if self.selection == ("proposal", proposal["id"])
            ),
            None,
        )

    def session_id(self) -> str | None:
        if self.selection[0] == "coordinator":
            return self.selection[1]
        m, a = self.worker(), self.assignment()
        if a:
            return str(a.get("delivery_session_id") or a["session_id"])
        if m:
            delivery = next(
                (
                    a.get("delivery_session_id")
                    for a in reversed((self.team or {}).get("assignments", []))
                    if a["member_id"] == m["id"]
                    and a["session_id"] == m["session_id"]
                    and a.get("delivery_session_id")
                ),
                None,
            )
            return str(delivery or m["session_id"])
        return None

    def inspect_summary(self) -> None:
        self.update_controls()
        t = self.team
        if not t:
            return
        m, a, proposal = self.worker(), self.assignment(), self.proposal()
        if m:
            session = m.get("session") or {}
            text = facts(
                m["role"],
                "worker" if m["enabled"] else "disconnected worker",
                [
                    ("Session", session.get("title") or m["session_id"]),
                    ("Agent", AGENT.get(session.get("source", ""), "unavailable")),
                    ("Control", "available" if session.get("controllable") else "read only"),
                    ("Held", "you have control; release it to send work" if m["held"] else ""),
                    ("Permission", PERMISSION[m["permission"]]),
                    ("Model", f"{m.get('model') or 'agent default'} (effective unverified)"),
                    ("Reference", m["session_id"]),
                    ("Id", m["id"]),
                ],
                [("Brief", m["brief"])],
                "Assignments start a new agent chat. User conversations stay protected.",
            )
        elif a:
            model = a.get("requested_model") or "agent default"
            text = facts(
                "Assignment",
                a["status"].replace("_", " "),
                [
                    ("Runs after", ", ".join(a.get("after") or [])),
                    ("Model", f"{model} (effective unverified)"),
                    ("Detail", a["detail"]),
                    ("Id", a["id"]),
                ],
                [("Request", a["text"])],
                "Inspect / Review opens the full request and reply.",
            )
        elif proposal:
            changes = "\n".join(
                " · ".join(
                    str(part)
                    for part in (
                        change["action"],
                        change.get("role") or change.get("member"),
                        change.get("permission"),
                        change.get("brief"),
                    )
                    if part
                )
                for change in proposal["changes"]
            )
            text = facts(
                "Setup proposal",
                proposal["status"],
                [("Detail", proposal["detail"]), ("Id", proposal["id"])],
                [("Worker changes", changes)],
                "Approval applies the worker changes, checks the permission ceiling, and pauses "
                "the run for review.",
            )
        else:
            run = t.get("run") or {}
            text = facts(
                t["name"],
                run.get("state") or "not started",
                [
                    ("Run", run.get("reason", "")),
                    ("MCP", "connected" if t.get("last_mcp_contact") else "setup required"),
                    ("Workers", f"at most {t.get('permission_ceiling', 'delegate')}"),
                    ("Revision", str(t["revision"])),
                ],
                [
                    ("Goal", t["goal"]),
                    (
                        "Activity",
                        "\n".join(f"{e['kind']}: {e['detail']}" for e in t["events"][:10]),
                    ),
                ],
                "Start enables routing. Brief coordinator opens a message for you to send.\n"
                "Pause stops future sends; running agents keep working.",
            )
        self.query_one("#team-info", Static).update(text)

    def update_controls(self) -> None:
        """Only the actions that apply to the team and the inspected node, labelled for them."""
        t, m, a, proposal = self.team, self.worker(), self.assignment(), self.proposal()
        state = ((t or {}).get("run") or {}).get("state")
        wakes = (t or {}).get("on_results") == "wake"
        shown = {
            **dict.fromkeys(("edit-team", "connect", "setup", "brief", "wake"), t is not None),
            "start": t is not None and state != "running",
            "pause": state == "running",
            "end": state in ("running", "paused"),
            **dict.fromkeys(("edit", "disconnect", "hold"), m is not None),
            "inspect": a is not None or proposal is not None,
            **dict.fromkeys(("transcript", "reply", "terminal"), self.session_id() is not None),
        }
        for action, applies in shown.items():
            self.query_one(f"#{action}", Button).display = applies
        for action, label in {
            "wake": f"Wake on results: {'on' if wakes else 'off'}",
            "start": "Resume run" if state == "paused" else "Start run",
            "hold": "Release worker" if m and m["held"] else "Take over",
            "inspect": "Review setup" if proposal else "Inspect / Review",
        }.items():
            self.query_one(f"#{action}", Button).label = label

    @work(group="team-control")
    async def action_create(self) -> None:
        await self.control("new")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.run_control(event.button.id or "")

    @work(group="team-control")
    async def run_control(self, action: str) -> None:
        await self.control(action)

    async def control(self, action: str) -> None:
        if self.busy:
            return
        self.busy = True
        try:
            await self.perform(action)
        except Exception as error:
            self.notify(str(error), severity="error", timeout=10)
        finally:
            self.busy = False
            self.signature = ""
            await self.reload()

    async def perform(self, action: str) -> None:
        if action == "back":
            self.dismiss(None)
            return
        if action == "new-session":
            self.dismiss(TeamIntent("new"))
            return
        if action == "new":
            values = await self.app.push_screen_wait(TeamForm("team", await self.rpc("ls")))
            if values:
                self.team = await self.rpc("team_create", **values)
            return
        t = self.team
        if not t:
            raise ValueError("Create or select a team first")

        async def call(method: str, **params: Any) -> Any:
            return await self.rpc(method, team_id=t["id"], **params)

        m, a = self.worker(), self.assignment()
        if action in ("transcript", "reply", "terminal"):
            sid = self.session_id()
            if not sid:
                raise ValueError("Select the coordinator or a worker")
            self.dismiss(TeamIntent(action, sid))
        elif action == "brief":
            brief = await call("team_brief")
            self.dismiss(TeamIntent("reply", brief["session_id"], brief["text"]))
        elif action == "wake":
            on = t.get("on_results") == "wake"
            await call("team_policy", on_results="manual" if on else "wake")
            if not on:
                self.notify(
                    f"The coordinator gets a message when assignments finish, at most "
                    f"{t.get('max_wakes', 10)} per run. Each one is a turn and uses tokens.",
                    timeout=8,
                )
        elif action in ("connect", "edit", "edit-team"):
            if action == "edit" and not m:
                raise ValueError("Select a worker connection to edit")
            kind = "team" if action == "edit-team" else "worker"
            sessions = await self.rpc("ls")
            if kind == "worker":
                sessions = [s for s in sessions if s["id"] != t["coordinator"]]
            values = await self.app.push_screen_wait(
                TeamForm(kind, sessions, t if kind == "team" else m if action == "edit" else None)
            )
            if values:
                method = "team_update" if kind == "team" else "team_edit_worker"
                await call(
                    method, **values, **({"member": m["id"]} if action == "edit" and m else {})
                )
        elif action in ("disconnect", "hold"):
            if not m:
                raise ValueError("Select a worker connection first")
            method = (
                "team_remove_worker"
                if action == "disconnect"
                else ("team_release" if m["held"] else "team_takeover")
            )
            await call(method, member=m["id"])
        elif action == "setup":
            setup = await call("team_mcp_setup")
            await self.app.push_screen_wait(
                TeamDetail(
                    "Scoped MCP setup",
                    [
                        (
                            "Register in the coordinator's agent, then reconnect that session",
                            setup["note"],
                        ),
                        ("Stdio command", setup["stdio_command"]),
                        (
                            "MCP server configuration",
                            json.dumps(
                                {
                                    "mcpServers": {
                                        "agentctl-team": {
                                            "command": setup["command"],
                                            "args": setup["args"],
                                        }
                                    }
                                },
                                indent=2,
                            ),
                        ),
                        (
                            "Permissions",
                            "This connection exposes only this team's tools. "
                            "Configure it for the coordinator only. Team grants limit routing; "
                            "native shell, file, and tool permission prompts still belong to you. "
                            "Do not add --allow-write.",
                        ),
                    ],
                )
            )
        elif action in ("start", "pause", "end"):
            run = t.get("run") or {}
            method = (
                "team_resume"
                if action == "start" and run.get("state") == "paused"
                else ("team_start" if action == "start" else f"team_{action}")
            )
            await call(method)
        elif action == "inspect":
            proposal = self.proposal()
            if proposal:
                result = await self.app.push_screen_wait(
                    TeamDetail(
                        proposal["id"],
                        [
                            ("Proposed worker changes", json.dumps(proposal["changes"], indent=2)),
                            ("Permission ceiling", t.get("permission_ceiling", "delegate")),
                            ("Review", "Approval applies these changes and pauses the run."),
                        ],
                        [("Approve setup", "approve"), ("Reject setup", "reject")],
                    )
                )
                if result:
                    await call("team_proposal_review", proposal=proposal["id"], action=result)
                return
            if not a:
                raise ValueError("Select an assignment or setup proposal to inspect")
            a = await call("team_result", assignment=a["id"])
            actions = []
            if a["status"] == "proposed":
                actions.append(("Approve delivery", "approve"))
            if a["status"] == "reported_complete":
                actions.append(("Accept result", "accept"))
            if a["status"] in ("proposed", "queued", "waiting", "blocked"):
                actions.append(("Cancel assignment", "cancel"))
            if a["status"] == "blocked":
                actions.append(("Send without waiting", "unblock"))
            if a["status"] == "unknown":
                actions.append(("Inspected; close tracking", "resolve_unknown"))
            result = await self.app.push_screen_wait(
                TeamDetail(
                    a["id"],
                    [
                        ("Status", a["status"].replace("_", " ") + "\n" + a["detail"]),
                        ("Request", a["text"]),
                        ("Full reported reply", a["reply"] or "No reply recorded yet"),
                    ],
                    actions,
                )
            )
            if result:
                await call("team_assignment_review", assignment=a["id"], action=result)
