"""Antigravity CLI (`agy`): transcripts from its JSONL logs, status and pending approvals from its
per-conversation SQLite files (opened read-only), and the owning process from the presence lock
it holds. Nothing is installed into Antigravity. Formats: docs/formats.md.

Status comes from the DB, not the transcript: a turn that dies (quota, network) ends with an
error step that is only in the DB, and a permission prompt is a step with status WAITING.
"""

import asyncio
import contextlib
import json
import logging
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from agentctl import ANTIGRAVITY_DIR, HOME, launcher, tmux
from agentctl.adapters.base import ControlError
from agentctl.adapters.claude_code import LIVE_GRACE, cap, first_line, parse_ts
from agentctl.daemon.registry import Registry
from agentctl.models import ApprovalRequest, Session, SessionEvent, Status, short_id
from agentctl.tailer import FileTail

log = logging.getLogger(__name__)

# CortexStepStatus / CortexStepType numbers, from the descriptors in the 1.6.1 binary
ACTIVE = {1, 2, 8, 11}  # pending, running, generating, queued
WAITING = 9
STOPPED = {6, 12}  # canceled, interrupted
PLANNER, ERROR_MESSAGE = 15, 17
# ponytail: a finished tool step means the model is thinking about it. If nothing follows for
# this long the turn is taken as over; a single model call slower than this shows as "input".
THINKING = 600
USAGE_EVERY = 300  # seconds between `agy usage` calls (an account lookup, not a model call)
SUMMARY_KEYS = (
    "CommandLine", "Path", "AbsolutePath", "Query", "Url", "Role", "Prompt", "Message",
    "toolSummary",
)  # fmt: skip
REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)
STAMPS = re.compile(r"\A(?:(?:Created|Completed) At: [^\n]*\n?)+")
CHOICE = re.compile(r"^[\s│|]*([>❯›])?\s*(?:\d+\.\s+)?((?:Yes|No)\b[^│|]*?)[\s│|]*$")


def agy_exe(path: str | None = None) -> str | None:
    fallback = HOME / ".local" / "bin" / "agy"  # its installer's location; launchd's PATH lacks it
    return shutil.which("agy", path=path) or (str(fallback) if fallback.exists() else None)


def summary(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in SUMMARY_KEYS:
        if isinstance(args.get(key), str) and args[key]:
            return cap(args[key], 300)
    return cap(json.dumps(args), 300)


@dataclass
class Conversation(FileTail):
    cid: str = ""
    root: str = ""  # the session it's shown under: itself, or a subagent's top-level parent
    cwd: str = ""
    calls: list[tuple[str, str, str]] = field(default_factory=list)  # no result yet
    tokens: int | None = None


def parse_step(d: dict[str, Any], c: Conversation) -> list[SessionEvent]:
    """One transcript line as events. Results carry no call id; they follow their calls in
    order, so they are matched first in, first out."""
    ts, typ, n = parse_ts(d.get("created_at")), d.get("type"), d.get("step_index")
    sub = {"agent_id": c.cid} if c.root != c.cid else {}

    def ev(kind: Any, **payload: Any) -> SessionEvent:
        return SessionEvent(session_id=c.root, kind=kind, ts=ts, payload=payload | sub)

    text = str(d.get("content") or "")
    if typ == "USER_INPUT":
        c.calls.clear()
        if sub:  # a subagent's prompt is its parent's tool call; skip the repeat
            return []
        m = REQUEST.search(text)
        return [ev("message", role="user", text=m[1] if m else text)]
    if typ == "PLANNER_RESPONSE":
        # cached tokens are reported apart from input_tokens; both are in the context
        c.tokens = (d.get("input_tokens") or 0) + (d.get("cache_read_tokens") or 0) or c.tokens
        c.calls = [
            (f"{n}.{i}", str(t.get("name") or "?"), summary(t.get("args")))
            for i, t in enumerate(d.get("tool_calls") or [])
        ]
        out = [ev("message", role="assistant", text=text)] if text.strip() else []
        return out + [ev("tool_call", id=i, name=name, summary=s) for i, name, s in c.calls]
    if typ == "GENERIC":
        call = c.calls.pop(0)[0] if c.calls else None
        failed = d.get("status") == "ERROR"
        body = str(d.get("error") or text) if failed else STAMPS.sub("", text)
        return [ev("tool_result", tool_use_id=call, text=cap(body), is_error=failed)]
    if typ == "ERROR_MESSAGE":
        return [ev("error", text=cap(str(d.get("error") or text), 500))]
    if typ == "CHECKPOINT":
        return [ev("notice", text="Conversation compacted")]
    return []  # system messages: reminders to the model


def step_status(steps: list[tuple[int, int]], age: float) -> Status:
    """Status of an open conversation from its newest steps, [(type, status)], newest first."""
    if any(status == WAITING for _, status in steps):
        return "awaiting_approval"
    if not steps:
        return "awaiting_input"
    typ, status = steps[0]
    if status in ACTIVE:
        return "working"
    if typ in (PLANNER, ERROR_MESSAGE) or status in STOPPED or age > THINKING:
        return "awaiting_input"
    return "working"


def parse_menu(screen: str) -> tuple[dict[str, str], int | None]:
    """The Yes/No menu at the bottom of the screen: {"1": "Yes, allow once", ...} and which
    one is highlighted (0-based), None if that can't be told."""
    rows: list[tuple[bool, str]] = []
    for line in screen.splitlines()[-25:]:
        if m := CHOICE.match(line):
            rows.append((bool(m[1]), m[2].strip()))
    marked = [i for i, (mark, _) in enumerate(rows) if mark]
    options = {str(i + 1): label for i, (_, label) in enumerate(rows)}
    return options, marked[0] if len(marked) == 1 else None


def parse_usage(data: dict[str, Any]) -> dict[str, Any] | None:
    """`agy usage --json` in the shape the other agents' limits have."""
    windows = []
    for group in data.get("groups") or []:
        for b in group.get("buckets") or []:
            if b.get("remaining_fraction") is None:
                continue
            reset = parse_ts(b["reset_time"]).timestamp() if b.get("reset_time") else 0
            name = str(b.get("window") or b.get("name") or "limit")
            windows.append(
                {
                    "name": {"weekly": "week"}.get(name.lower(), name),
                    "used_percent": round((1 - float(b["remaining_fraction"])) * 100, 1),
                    "resets_at": reset,
                }
            )
    if not windows:
        return None
    return {"plan": None, "at": datetime.now(UTC).isoformat(), "windows": windows}


class AntigravityAdapter:
    source = "antigravity"

    def __init__(self, reg: Registry, root: Path = ANTIGRAVITY_DIR) -> None:
        self.reg = reg
        self.root = root
        self.convs: dict[str, Conversation] = {}
        self.holders: dict[str, int] = {}  # conversation -> the agy process that has it open
        self.panes: dict[int, tuple[str | None, str] | None] = {}  # its pane; None: not in tmux
        self.sockets: set[str | None] = {None, launcher.socket_path()}
        self.sig: tuple[float, ...] = ()
        self.usage_now: dict[str, Any] | None = None

    # --- lifecycle ---

    async def discover(self) -> None:
        if not self.root.is_dir():
            log.info("no Antigravity data at %s; adapter idle", self.root)
            return
        self.read_summaries(startup=True)
        await self.scan_locks()
        self.sync_all()

    async def watch(self) -> None:
        asked = 0.0
        usage: asyncio.Task[None] | None = None
        try:
            while True:
                await asyncio.sleep(1)
                if not self.root.is_dir():
                    continue
                await self.tick()
                if self.holders and time.monotonic() - asked > USAGE_EVERY:
                    asked = time.monotonic()
                    usage = asyncio.create_task(self.read_usage())  # slow: never hold up status
        finally:
            if usage:
                usage.cancel()

    async def tick(self) -> None:
        with contextlib.suppress(sqlite3.Error):  # mid-migration or locked: retry next tick
            self.read_summaries()
        await self.scan_locks()
        for c in self.convs.values():
            self.ingest(c, publish=True)
        self.sync_all()

    def query(self, db: Path, sql: str) -> list[Any]:
        """mode=ro: SQLite refuses every write on this connection."""
        with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
            return conn.execute(sql).fetchall()

    # --- transcripts ---

    def read_summaries(self, startup: bool = False) -> None:
        db = self.root / "conversation_summaries.db"
        files = (db, db.with_name(db.name + "-wal"))
        sig = tuple(p.stat().st_mtime if p.exists() else 0 for p in files)
        if sig == self.sig or not sig[0]:
            return
        rows = self.query(
            db,
            "SELECT conversation_id, title, workspace_uris, parent_conversation_id, step_count "
            "FROM conversation_summaries",
        )
        self.sig = sig
        parents = {cid: parent for cid, _, _, parent, _ in rows if parent}
        for cid, title, uris, _, steps in rows:
            root = cid
            for _ in range(10):
                root = parents.get(root, root)
            cwd = ""
            with contextlib.suppress(ValueError, TypeError, IndexError):
                cwd = unquote(urlparse(json.loads(uris)[0]).path)
            c = self.open(cid, root, cwd, startup) if steps else self.convs.get(cid)
            if c and root == cid:
                c.cwd = c.cwd or cwd
                s = self.reg.sessions[cid]
                s.cwd = s.cwd or cwd
                s.title = title[:80] or s.title

    def open(self, cid: str, root: str, cwd: str = "", startup: bool = False) -> Conversation:
        if cid in self.convs:
            return self.convs[cid]
        path = self.root / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
        c = self.convs[cid] = Conversation(path=path, cid=cid, root=root, cwd=cwd)
        if root == cid:
            self.reg.upsert(
                Session(
                    id=cid,
                    source="antigravity",
                    origin="cli",
                    cwd=cwd,
                    last_activity=datetime.fromtimestamp(0, UTC),
                )
            )
        with contextlib.suppress(FileNotFoundError):
            if startup:
                c.skip_to_tail()
            self.ingest(c, publish=not startup)
        return c

    def ingest(self, c: Conversation, publish: bool) -> None:
        s = self.reg.sessions.get(c.root)
        for raw in c.read_lines():
            try:
                d = json.loads(raw)
                events = parse_step(d, c) if isinstance(d, dict) else []
            except Exception:  # one unreadable line must not stop the rest
                log.warning("unreadable line in %s", c.path)
                continue
            for ev in events if s else ():
                self.reg.add_event(ev, publish=publish)
                if s and not s.title and ev.kind == "message" and ev.payload["role"] == "user":
                    s.title = first_line(ev.payload["text"])
        if s and c.root == c.cid:
            s.context_tokens = c.tokens

    # --- who has it open ---

    async def scan_locks(self) -> None:
        """Each open conversation's presence file is locked by its agy process. The lock is an
        flock, which names no owner, so ask lsof (~0.2 s, off the event loop)."""
        presence = self.root / "presence"
        proc = await asyncio.create_subprocess_exec(
            "lsof", "-Fpn", "-c", "agy",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await proc.communicate()
        holders, pid = {}, 0
        for ln in out.decode(errors="replace").splitlines():
            if ln.startswith("p"):
                pid = int(ln[1:])
            elif ln.startswith("n") and ln.endswith(".lock") and Path(ln[1:]).parent == presence:
                holders[Path(ln[1:]).stem] = pid
        self.holders = holders
        for cid in holders:
            if cid not in self.convs:  # brand new: its summary row comes a little later
                self.open(cid, cid)
        self.panes = {p: where for p, where in self.panes.items() if p in holders.values()}
        todo = set(holders.values()) - set(self.panes)
        if not todo:
            return
        panes = [(sk, pn, pp) for sk in self.sockets for pn, pp in await tmux.all_panes(sk)]
        parent = await tmux.parents()
        for pid in todo:
            self.panes[pid] = None
            for sock, pane, root in panes:
                if await tmux.is_descendant(pid, root, parent):
                    self.panes[pid] = (sock, pane)
                    break

    def register_pane(self, sock: str | None, pane: str) -> None:
        self.sockets.add(sock)

    def holder(self, sid: str) -> int | None:
        return self.holders.get(sid)

    def where(self, sid: str) -> tuple[str | None, str] | None:
        """The pane showing this conversation. One agy can keep several open (Agent View); its
        pane then shows an unknown one of them, so none of them is controllable."""
        pid = self.holders.get(sid)
        if pid is None or list(self.holders.values()).count(pid) != 1:
            return None
        return self.panes.get(pid)

    # --- status ---

    def sync_all(self) -> None:
        for cid, c in self.convs.items():
            if c.root == cid:
                self.sync(cid)

    def steps(self, cid: str) -> list[tuple[int, int]]:
        db = self.root / "conversations" / f"{cid}.db"
        return self.query(db, "SELECT step_type, status FROM steps ORDER BY idx DESC LIMIT 40")

    def sync(self, sid: str) -> None:
        s, c = self.reg.sessions.get(sid), self.convs[sid]
        if s is None:
            return
        pid, where = self.holders.get(sid), self.where(sid)
        age = time.time() - s.last_activity.timestamp()
        status: Status
        steps: list[tuple[int, int]] = []
        if pid:
            try:
                steps = self.steps(sid)
            except sqlite3.Error:
                return  # being written: keep the last status, look again in a second
            status, reason = step_status(steps, age), "open_conversation_steps"
        elif age < LIVE_GRACE.total_seconds():
            status, reason = "idle", "recent_transcript_inference"
        else:
            status, reason = "ended", "no_process_has_it_open"
        s.controllable, s.tmux_pane = bool(where), where[1] if where else None
        asking = status == "awaiting_approval" and not s.pending_approval
        if status != "awaiting_approval":
            s.pending_approval = None
        elif asking:
            what = " ".join(c.calls[0][1:]) if c.calls else "a tool call"
            s.pending_approval = ApprovalRequest(tool=cap(what, 300), detail="Antigravity")
        self.reg.set_status(
            sid, status, reason,
            {"pid": pid, "pane": s.tmux_pane, "last_step": list(steps[0]) if steps else None},
        )  # fmt: skip
        if asking and s.pending_approval:
            self.reg.add_event(
                SessionEvent(
                    session_id=sid,
                    kind="approval_request",
                    ts=datetime.now(UTC),
                    payload=s.pending_approval.model_dump(),
                )
            )

    # --- plan limits ---

    async def read_usage(self) -> None:
        exe = agy_exe()
        if not exe:
            return
        proc = await asyncio.create_subprocess_exec(
            exe, "usage", "--json", cwd=HOME, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 30)
            self.usage_now = parse_usage(json.loads(out)["command"]["data"]) or self.usage_now
        except (TimeoutError, ValueError, KeyError, TypeError) as e:
            log.info("agy usage gave no limits: %s", type(e).__name__)
        finally:
            if proc.returncode is None:
                proc.kill()

    def usage(self) -> dict[str, Any] | None:
        return self.usage_now

    # --- control ---

    async def verified(self, sid: str) -> tuple[str | None, str]:
        await self.scan_locks()  # fresh: the TUI may have moved to another conversation
        where, pid = self.where(sid), self.holders.get(sid)
        if not where:
            raise ControlError(
                "session isn't open in a tmux pane agentctl can reach; "
                f"`agentctl adopt {short_id(sid)}` reopens it there"
            )
        root = await tmux.pane_pid(*where)
        if root is None or pid is None or not await tmux.is_descendant(pid, root):
            raise ControlError("its Antigravity pane is gone")
        return where

    def waiting(self, sid: str) -> bool:
        try:
            return any(status == WAITING for _, status in self.steps(sid))
        except sqlite3.Error as e:
            raise ControlError(f"can't read the conversation's state: {e}") from None

    async def send(self, session_id: str, text: str) -> None:
        sock, pane = await self.verified(session_id)
        if self.waiting(session_id):
            raise ControlError("session is waiting for approval: approve or deny it first")
        await tmux.send_text(sock, pane, text, settle=0.3)

    async def approve(self, session_id: str, choice: int | None, allow: bool) -> str:
        """Move to the option, then press Enter only once the screen shows it highlighted."""
        sock, pane = await self.verified(session_id)
        if not self.waiting(session_id):
            raise ControlError("session isn't waiting for approval")
        options, at = parse_menu(await tmux.capture(sock, pane))
        if not options or at is None:
            raise ControlError(
                "can't read the prompt in its pane; answer it with `agentctl attach`"
            )
        if choice is None:
            word = "Yes" if allow else "No"
            picks = [k for k, v in options.items() if v.startswith(word) and "always" not in v]
            if not picks:
                raise ControlError(
                    f"no plain {word} option; choices: {', '.join(options.values())}"
                )
            key = picks[0]
        else:
            key = str(choice)
        if key not in options:
            raise ControlError(f"no option {key}; choices: {', '.join(options)}")
        move = int(key) - 1 - at
        for _ in range(abs(move)):
            await tmux.keys(sock, pane, "Down" if move > 0 else "Up")
        for _ in range(20):
            now, at = parse_menu(await tmux.capture(sock, pane))
            if now == options and at == int(key) - 1:
                await tmux.keys(sock, pane, "Enter")
                return f"{key}. {options[key]}"
            await asyncio.sleep(0.05)
        raise ControlError("the prompt changed while answering; nothing was confirmed")

    async def interrupt(self, session_id: str) -> None:
        sock, pane = await self.verified(session_id)
        await tmux.keys(sock, pane, "Escape")
