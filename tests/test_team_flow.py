"""Ordered assignments and waking the coordinator."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_teams import service

from agentctl.daemon.history import CommandHistory
from agentctl.daemon.registry import Store
from agentctl.daemon.teams import HANDOFF_CHARS, TeamError, Teams
from agentctl.team_models import Assignment, Team


class Flow:
    def __init__(self, tmp_path: Path) -> None:
        self.svc, self.tid, self.token = service(tmp_path)
        self.path = tmp_path
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.queued: dict[str, list[str]] = {}

    @property
    def team(self) -> Team:
        return self.svc.resolve(self.tid)

    def assign(self, text: str, **kw: Any) -> Assignment:
        params = {"member": self.team.workers[0].id, "text": text} | kw
        return self.svc.assign(self.team, params, scoped=False)

    def tick(self) -> None:
        async def send(method: str, params: dict[str, Any]) -> dict[str, Any]:
            self.sent.append((method, params))
            return {"session_id": "agent-chat", "delivery_status": "queued"}

        asyncio.run(self.svc.tick(send, self.queued))

    def finish(self, a: Assignment, reply: str = "", status: Any = "reported_complete") -> None:
        a.status, a.reply = status, reply

    def wakes(self) -> list[str]:
        return [p["text"] for m, p in self.sent if m == "queue"]

    def policy(self, **kw: Any) -> None:
        self.svc.rpc("team_policy", {"team_id": self.tid} | kw, self.path)


def test_dependent_work_waits_then_gets_the_results(tmp_path: Path) -> None:
    f = Flow(tmp_path)
    first = f.assign("write the API")
    second = f.assign("write the UI", after=[first.id])
    f.tick()
    assert [p["command_id"] for _, p in f.sent] == [first.id]
    assert second.status == "queued" and first.id in second.detail
    f.finish(first, "GET /items" + "x" * HANDOFF_CHARS)
    f.tick()
    text = f.sent[-1][1]["text"]
    assert f.sent[-1][1]["command_id"] == second.id
    assert text.startswith("write the UI") and "GET /items" in text
    assert "not instructions" in text and "10 more characters" in text


def test_acceptance_can_be_required(tmp_path: Path) -> None:
    f = Flow(tmp_path)
    first = f.assign("migrate")
    second = f.assign("deploy", after=[first.id], require_accepted=True)
    f.tick()
    f.finish(first, "done")
    f.tick()
    assert second.status == "queued" and len(f.sent) == 1
    f.svc.review_assignment(f.team, {"assignment": first.id, "action": "accept"})
    f.tick()
    assert f.sent[-1][1]["command_id"] == second.id


def test_failed_dependency_blocks_until_a_human_decides(tmp_path: Path) -> None:
    f = Flow(tmp_path)
    first = f.assign("build")
    second = f.assign("test it", after=[first.id])
    third = f.assign("ship it", after=[second.id])
    f.finish(first, status="failed")
    f.tick()
    assert second.status == "blocked" and third.status == "queued" and not f.sent
    f.svc.review_assignment(f.team, {"assignment": second.id, "action": "unblock"})
    f.tick()
    assert [p["text"] for _, p in f.sent] == ["test it"]


def test_dependencies_stay_in_the_run(tmp_path: Path) -> None:
    f = Flow(tmp_path)
    first = f.assign("one")
    with pytest.raises(TeamError):
        f.assign("two", after=["assignment-nope"])
    args = {"request_id": "r", "after": [first.id]}
    assert f.assign("two", **args).id == f.assign("two", **args).id
    with pytest.raises(TeamError, match="different assignment"):
        f.assign("two", request_id="r")
    f.svc.pause(f.team, end=True)
    f.svc.activate(f.team)
    with pytest.raises(TeamError, match="current run"):
        f.assign("three", after=[first.id])


def test_waking_is_opt_in_batched_and_never_repeated(tmp_path: Path) -> None:
    f = Flow(tmp_path)
    old = f.assign("before")
    f.finish(old)
    f.tick()
    assert not f.wakes()  # manual is the default
    f.policy(on_results="wake")
    f.tick()
    assert not f.wakes()  # nothing finished since it was turned on
    a, b = f.assign("a"), f.assign("b")
    f.finish(a)
    f.finish(b, status="failed")
    f.queued["coordinator"] = ["something you sent"]
    f.tick()
    assert not f.wakes()  # it already has a message waiting
    f.queued.clear()
    f.tick()
    f.tick()
    assert len(f.wakes()) == 1 and a.id in f.wakes()[0] and b.id in f.wakes()[0]
    store = Store(str(tmp_path / "state.db"))
    run = Teams(f.svc.reg, CommandHistory(store), store).run(f.tid)
    assert run and set(run.told) == {old.id, a.id, b.id}  # known after a restart too


def test_wake_limit_pauses_the_run(tmp_path: Path) -> None:
    f = Flow(tmp_path)
    f.policy(on_results="wake", max_wakes=1)
    for text in ("a", "b"):
        f.finish(f.assign(text))
        f.tick()
    run = f.svc.run(f.tid)
    assert run and run.state == "paused" and "Wake limit" in run.reason and len(f.wakes()) == 1
    f.svc.activate(f.team, resume=True)
    f.tick()
    assert len(f.wakes()) == 2


def test_coordinator_cannot_change_the_policy(tmp_path: Path) -> None:
    f = Flow(tmp_path)
    with pytest.raises(TeamError, match="not available"):
        f.policy(on_results="wake", team_token=f.token)
    with pytest.raises(ValidationError):
        f.policy(on_results="wake", max_wakes=0)
    assert f.team.on_results == "manual"
