import asyncio
import io
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    UserMessage,
)

from subagent_executor.backends.claude import runner
from subagent_executor.records import ExecRecord, MailEntry, TurnResult


def result(subtype: str = "success", is_error: bool = False, text: str | None = "REPORT ok", **kw) -> ResultMessage:
    return ResultMessage(subtype, 1, 1, is_error, 1, "sess-r", result=text, **kw)


def test_options(tmp_path: Path):
    rec = ExecRecord("claude", "haiku", 7, "/work", backend_session_id="sess-1")
    opts = runner.build_options(rec, tmp_path / "sc", "APPEND")
    assert opts.system_prompt == {"type": "preset", "preset": "claude_code", "append": "APPEND"}
    assert opts.setting_sources == ["project", "local"]
    assert (opts.permission_mode, opts.model, opts.max_turns, opts.cwd, opts.resume) == ("auto", "haiku", 7, "/work", "sess-1")
    assert opts.add_dirs == [tmp_path / "sc"]
    assert opts.env == {"TMPDIR": str(tmp_path / "sc")}
    assert opts.extra_args == {"replay-user-messages": None}
    assert (opts.allowed_tools, opts.can_use_tool, opts.agents) == ([], runner.deny_call, {})


def test_options_agent_allow_and_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".claude" / "agents").mkdir(parents=True)
    (tmp_path / "home" / ".claude" / "agents" / "rev.md").write_text("---\ndescription: d\n---\nBe a reviewer.")
    rec = ExecRecord("claude", "haiku", 7, "/work", agent="Explore")
    opts = runner.build_options(rec, tmp_path, "A", ["Bash(git push:*)"], "s1.A")
    assert opts.extra_args == {"replay-user-messages": None, "agent": "Explore"}
    assert opts.allowed_tools == ["Bash(git push:*)"]
    assert opts.env["SUBEX_EXEC"] == "s1.A"
    assert opts.agents["rev"].prompt == "Be a reviewer."


def test_deny_call_message():
    deny = asyncio.run(runner.deny_call("Bash", {"command": "git push"}, ToolPermissionContext()))
    assert (deny.behavior, deny.interrupt) == ("deny", False)
    assert "tool Bash" in deny.message and "orchestrator" in deny.message and "Bash(git push:*)" in deny.message


def test_poll_writes_heartbeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(runner.procs, "HEARTBEAT_EVERY", 0.05)

    async def go() -> None:
        poller = asyncio.create_task(runner._poll(None, runner._Tracker(), Hooks(), tmp_path))
        await asyncio.sleep(0.2)
        poller.cancel()

    asyncio.run(go())
    assert runner.procs.heartbeat_fresh(tmp_path)


def test_env_with_token(tmp_path: Path):
    token = tmp_path / "config" / "subagent-executor" / "oauth_token"
    token.parent.mkdir(parents=True)
    token.write_text("tok-123\n")
    assert runner.build_env(tmp_path)["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-123"


class Hooks:
    """Fake core hooks: record session ids, hand out queued steers at finish."""

    def __init__(self, steers: list[list[MailEntry]] | None = None) -> None:
        self.sessions: list[str] = []
        self.finished: list[TurnResult] = []
        self.steers = steers or []

    def on_session(self, session_id: str) -> None:
        self.sessions.append(session_id)

    def take_mail(self) -> list[MailEntry]:
        return []

    def finish(self, result: TurnResult) -> list[MailEntry]:
        self.finished.append(result)
        return self.steers.pop(0) if self.steers else []


def test_track_and_result():
    progress, hooks = runner._Progress("sess-old"), Hooks()
    runner._track(SystemMessage("init", {"session_id": "sess-i"}), progress, hooks)
    runner._track(SystemMessage("init", {"session_id": "sess-i"}), progress, hooks)
    runner._track(AssistantMessage([TextBlock("last words")], "m"), progress, hooks)
    assert (progress.session_id, progress.last_text) == ("sess-i", "last words")
    assert hooks.sessions == ["sess-i"]  # saved once, when new
    assert runner._turn_result(result(), progress) == runner.TurnResult("done", "REPORT ok", "sess-i")
    assert runner._turn_result(result(text=None), progress).text == "last words"


def test_error_results():
    progress = runner._Progress("sess-1")
    max_turns = runner._turn_result(result("error_max_turns", True, None, errors=["Reached max turns (3)"]), progress)
    assert (max_turns.kind, max_turns.text) == ("error", "error_max_turns: Reached max turns (3)")
    api = runner._turn_result(result("success", True, "API Error: 529"), progress)
    assert (api.kind, api.text) == ("error", "API Error: 529")


def test_jsonable_keeps_class_names():
    msg = AssistantMessage([TextBlock("hi")], "m")
    data = json.loads(json.dumps(runner._jsonable(msg), default=str))
    assert data["_type"] == "AssistantMessage"
    assert data["content"] == [{"_type": "TextBlock", "text": "hi"}]


def test_stopped_result():
    progress = runner._Progress("sess-1")
    aborted = result("error_during_execution", True, None)
    assert runner._turn_result(aborted, progress, stopping=True) == TurnResult("stopped", "STOPPED", "sess-1")
    assert runner._turn_result(result(), progress, stopping=True).kind == "done"  # the turn ended first


def echo(uid: str) -> UserMessage:
    return UserMessage("text", uuid=uid)


def test_tracker_mid_turn_steer():
    """A steer merged into the running turn: one result after both echoes ends the turn."""
    t = runner._Tracker()
    first = t.expect()
    t.observe(echo(first))
    steer = t.expect()
    t.observe(UserMessage([], uuid="tool-result"))
    assert not t.done()
    t.observe(echo(steer))
    t.observe(result())
    assert t.done()


def test_tracker_late_steer_and_injected_result():
    """A result before our message is echoed (late steer, or a replayed turn after resume) is not the end."""
    t = runner._Tracker()
    first = t.expect()
    t.observe(result(text=""))
    assert not t.done()
    t.observe(echo(first))
    assert not t.done()
    t.observe(result())
    assert t.done()


def test_tracker_now_and_stop():
    t = runner._Tracker()
    t.observe(echo(t.expect()))
    t.supersede()
    redirect = t.expect()
    t.observe(result("error_during_execution", True, None))  # the interrupted result comes before the echo
    assert not t.done()
    t.observe(echo(redirect))
    t.observe(result())
    assert t.done()


class FakeClient:
    """Echo each sent message with its uuid, then answer it with a result that repeats its text."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.interrupts = 0

    async def query(self, prompt: AsyncIterator[dict[str, Any]]) -> None:
        async for msg in prompt:
            await self.queue.put(echo(msg["uuid"]))
            await self.queue.put(result(text=f"REPORT {msg['message']['content']}"))

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def receive_messages(self) -> AsyncIterator[Any]:
        while True:
            yield await self.queue.get()


def test_read_sends_steers_from_finish():
    """When finish returns a steer, the runner sends it and ends only at the next answered result."""

    async def play() -> tuple[TurnResult, Hooks, FakeClient]:
        client, tracker = FakeClient(), runner._Tracker()
        hooks = Hooks(steers=[[{"kind": "steer", "text": "more", "now": True}]])
        await runner._send(client, "first", tracker.expect())
        out = await runner._read(client, tracker, hooks, runner._Progress("s"), io.StringIO())
        return out, hooks, client

    out, hooks, client = asyncio.run(play())
    assert [r.text for r in hooks.finished] == ["REPORT first", "REPORT more"]
    assert out.text == "REPORT more" and client.interrupts == 1


def test_apply_stop_ignores_later_steers():
    async def play() -> tuple[runner._Tracker, FakeClient]:
        client, tracker = FakeClient(), runner._Tracker()
        await runner._apply(client, tracker, {"kind": "stop"})
        await runner._apply(client, tracker, {"kind": "steer", "text": "x", "now": False})
        return tracker, client

    tracker, client = asyncio.run(play())
    assert tracker.stopping and client.interrupts == 1 and client.queue.empty()
