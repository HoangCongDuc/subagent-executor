"""Claude backend runner: run one executor turn through the Agent SDK (P4.1-P4.3), with steering (P2.7, P2.8)."""

import asyncio
import json
import os
import shutil
import warnings
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, NoReturn, TextIO
from uuid import uuid4

from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    Message,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    UserMessage,
)

from subagent_executor import procs, state
from subagent_executor.backends.claude.profiles import user_agent_definitions
from subagent_executor.records import ExecRecord, MailEntry, TurnHooks, TurnResult
from subagent_executor.state import config_dir


POLL_SECONDS = 0.3

# Harness tools that act outside the executor's task: schedules, other sessions, publishing.
# The executor asks through a QUESTION result, and the orchestrator does the planning.
BLOCKED_TOOLS = [
    "AskUserQuestion",
    "EnterPlanMode",
    "ExitPlanMode",
    "CronCreate",
    "CronDelete",
    "CronList",
    "ScheduleWakeup",
    "RemoteTrigger",
    "PushNotification",
    "SendMessage",
    "ListAgents",
    "Workflow",
    "PublishPlugin",
    "ShareOnboardingGuide",
    # No nested subex executors: an executor never needs the CLI.
    "Bash(subex:*)",
    "Bash(subagent-executor:*)",
    "Bash(subagent-executor-claude-helper:*)",
]

# A grant such as `WebFetch` allows a whole tool, so the SDK warns that can_use_tool never sees it. That is intended.
warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)

DENY_MESSAGE = (
    "This call needs a permission that you do not have: tool {tool}. Do not retry it and do not look for a way "
    "around it. End your turn with a QUESTION that asks the orchestrator for the permission. Name the tool and "
    "the exact permission rule that you need, for example Bash(git push:*)."
)


@dataclass
class _Progress:
    """What the runner has seen so far in the turn."""

    session_id: str | None
    last_text: str = ""


@dataclass
class _Tracker:
    """Decides when the turn is over (P2.7).

    The CLI runs with --replay-user-messages, so it echoes each user message we
    send, with our uuid, when it takes the message in. The turn is over when every
    sent message was echoed and a ResultMessage came after the last echo. This
    covers a steer that starts its own CLI turn and an extra result before the
    real answer (after resume). The error result of a turn that a --now interrupt
    ended never counts, whether it comes before or after the echo of the new message.
    """

    unechoed: set[str] = field(default_factory=set)
    answered: bool = False
    stopping: bool = False
    interrupted: int = 0  # error results still owed by turns that a --now interrupt ended
    result: ResultMessage | None = None

    def expect(self) -> str:
        """Register a message that we are about to send; return its uuid."""
        uid = str(uuid4())
        self.unechoed.add(uid)
        self.answered = False
        return uid

    def supersede(self) -> None:
        """Forget messages that an interrupt made obsolete."""
        self.unechoed.clear()
        self.answered = False

    def redirect(self) -> str:
        """Register a --now message: forget the obsolete messages, owe one error result; return the uuid."""
        self.supersede()
        self.interrupted += 1
        return self.expect()

    def observe(self, msg: Message) -> None:
        """Count an echo of one of our messages, or a result."""
        if isinstance(msg, UserMessage) and msg.uuid in self.unechoed:
            self.unechoed.discard(msg.uuid)
            self.answered = False
        elif isinstance(msg, ResultMessage) and not self._superseded(msg):
            self.result, self.answered = msg, True

    def _superseded(self, msg: ResultMessage) -> bool:
        """True for an owed error result of an interrupted turn; count it once.

        Any other result means that the interrupted turn ended by itself, so no
        error result is owed any more. A stop needs its error result, so none is skipped.
        """
        if msg.subtype != "error_during_execution" or self.stopping:
            self.interrupted = 0
            return False
        if not self.interrupted:
            return False
        self.interrupted -= 1
        return True

    def done(self) -> bool:
        """True when every sent message was echoed and a result came after the last echo."""
        return self.answered and not self.unechoed


def run_turn(
    record: ExecRecord, message: str, exec_dir: Path, scratch: Path, system_append: str, hooks: TurnHooks
) -> TurnResult:
    """Run one turn: send `message`, stream the reply into the transcript, return the result."""
    progress = _Progress(record.backend_session_id)
    try:
        return asyncio.run(_run(record, message, exec_dir, scratch, system_append, hooks, progress))
    except Exception as e:
        return TurnResult("error", f"runner error: {e}", progress.session_id)


async def _run(
    record: ExecRecord,
    message: str,
    exec_dir: Path,
    scratch: Path,
    system_append: str,
    hooks: TurnHooks,
    progress: _Progress,
) -> TurnResult:
    """Open a streaming client, send the message, poll the mailbox, and read until the turn is over."""
    tracker = _Tracker()
    with (exec_dir / "transcript.jsonl").open("a") as transcript:
        _write(transcript, {"_type": "Prompt", "content": message})
        procs.write_heartbeat(exec_dir)
        exec_id = f"{exec_dir.parent.name}.{exec_dir.name}"
        options = build_options(record, scratch, system_append, state.read_allow(exec_dir), exec_id)
        async with ClaudeSDKClient(options) as client:
            await _send(client, message, tracker.expect())
            return await _race(
                _read(client, tracker, hooks, progress, transcript), _poll(client, tracker, hooks, exec_dir)
            )


async def _race(reader: Coroutine[Any, Any, TurnResult], poller: Coroutine[Any, Any, NoReturn]) -> TurnResult:
    """Run the reader and the poller; return the reader's result, or raise the poller's error at once.

    Both tasks are over when this returns. So no hook runs while the client closes,
    when the core may hold the executor lock (a second flock in one process blocks).
    """
    read, poll = asyncio.create_task(reader), asyncio.create_task(poller)
    try:
        await asyncio.wait([read, poll], return_when=asyncio.FIRST_COMPLETED)
        return read.result() if read.done() else poll.result()
    finally:
        read.cancel()
        poll.cancel()
        await asyncio.gather(read, poll, return_exceptions=True)


async def _read(
    client: ClaudeSDKClient, tracker: _Tracker, hooks: TurnHooks, progress: _Progress, transcript: TextIO
) -> TurnResult:
    """Read messages until the turn is over and the core finds no waiting steer."""
    async for msg in client.receive_messages():
        _write(transcript, _jsonable(msg))
        _track(msg, progress, hooks)
        tracker.observe(msg)
        if not tracker.done():
            continue
        result = _turn_result(tracker.result, progress, tracker.stopping)
        steers = hooks.finish(result, force=tracker.stopping)
        if not steers:
            return result
        for entry in steers:
            await _send(client, entry["text"], tracker.expect())  # the CLI turn is over: `now` has nothing to interrupt
    return TurnResult("error", "the turn ended without a result", progress.session_id)


async def _poll(client: ClaudeSDKClient, tracker: _Tracker, hooks: TurnHooks, exec_dir: Path) -> NoReturn:
    """Every POLL_SECONDS, drain the mailbox and act on each entry; every HEARTBEAT_EVERY, write the heartbeat."""
    beat = asyncio.get_running_loop().time()
    while True:
        await asyncio.sleep(POLL_SECONDS)
        if (now := asyncio.get_running_loop().time()) - beat >= procs.HEARTBEAT_EVERY:
            procs.write_heartbeat(exec_dir)
            beat = now
        for entry in hooks.take_mail():
            await _apply(client, tracker, entry)


async def _apply(client: ClaudeSDKClient, tracker: _Tracker, entry: MailEntry) -> None:
    """Act on one mailbox entry: stop -> interrupt; steer -> query; steer with now -> interrupt, then query.

    The tracker is updated before the first await, so `_read` never ends the turn
    between taking a steer from the mailbox and sending it.
    """
    if tracker.stopping:
        return  # a stop wins over later steers; the core lists them as dropped
    if entry["kind"] == "stop":
        tracker.stopping = True
        tracker.supersede()
        await client.interrupt()
        return
    if entry.get("now"):
        uid = tracker.redirect()
        await client.interrupt()
    else:
        uid = tracker.expect()
    await _send(client, entry["text"], uid)


async def _send(client: ClaudeSDKClient, text: str, uid: str) -> None:
    """Send one user message with our uuid, so the CLI echo can be matched to it."""
    message = {"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None, "uuid": uid}

    async def one() -> AsyncIterator[dict[str, Any]]:
        yield message

    await client.query(one())


async def deny_call(tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext) -> PermissionResultDeny:
    """Deny every call that reaches the callback and tell the executor to ask the orchestrator (P4.4)."""
    return PermissionResultDeny(message=DENY_MESSAGE.format(tool=tool_name), interrupt=False)


def build_options(
    record: ExecRecord, scratch: Path, system_append: str, allow: list[str] | None = None, exec_id: str | None = None
) -> ClaudeAgentOptions:
    """Build SDK options: preset prompt + appended protocol, normal settings loading, auto mode.

    `allow` holds the granted rules (P4.4). User agents also go in `agents`, because a programmatic agent
    overrides the file agent of the same name, and so their `model` and `permissionMode` are dropped (P5.2).
    """
    extra_args: dict[str, str | None] = {"replay-user-messages": None}
    if record.agent:
        extra_args["agent"] = record.agent
    return ClaudeAgentOptions(
        cli_path=claude_path(),
        system_prompt={"type": "preset", "preset": "claude_code", "append": system_append},
        setting_sources=["user", "project", "local"],
        permission_mode="auto",
        model=record.model,
        max_turns=record.max_turns,
        cwd=record.cwd,
        resume=record.backend_session_id,
        add_dirs=[scratch],
        env=build_env(scratch, exec_id, record.bash_max_ms),
        extra_args=extra_args,
        allowed_tools=allow or [],
        disallowed_tools=BLOCKED_TOOLS,
        can_use_tool=deny_call,
        agents=user_agent_definitions(),
    )


def claude_path() -> str | None:
    """Return the `claude` on PATH, or None (the SDK's bundled binary) if there is none or SUBEX_CLAUDE=bundled."""
    if os.environ.get("SUBEX_CLAUDE") == "bundled":
        return None
    return shutil.which("claude")


def build_env(scratch: Path, exec_id: str | None = None, bash_max_ms: int | None = None) -> dict[str, str]:
    """Set TMPDIR to the scratch folder, mark the CLI with the executor id, and pass the stored OAuth token if any.

    `bash_max_ms` raises the ceiling of a foreground Bash call; None leaves the parent env or CLI default.
    """
    env = {"TMPDIR": str(scratch)}
    if exec_id:
        env[procs.EXEC_ENV] = exec_id
    if bash_max_ms:
        env["BASH_MAX_TIMEOUT_MS"] = str(bash_max_ms)
    token = config_dir() / "oauth_token"
    if token.is_file():
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token.read_text().strip()
    return env


def _track(msg: Message, progress: _Progress, hooks: TurnHooks) -> None:
    """Save the session id from the init message (and tell the core when it is new), and the last top-level text."""
    if isinstance(msg, SystemMessage) and msg.subtype == "init":
        if msg.data["session_id"] != progress.session_id:
            progress.session_id = msg.data["session_id"]
            hooks.on_session(progress.session_id)
        return
    if isinstance(msg, AssistantMessage) and msg.parent_tool_use_id is None:
        text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
        progress.last_text = text or progress.last_text


def _turn_result(result: ResultMessage, progress: _Progress, stopping: bool = False) -> TurnResult:
    """Map the ResultMessage to a TurnResult: an interrupt by stop gives "stopped", error subtypes give "error"."""
    session_id = progress.session_id or result.session_id
    if stopping and result.subtype != "success":
        return TurnResult("stopped", "STOPPED", session_id)
    if result.is_error or result.subtype != "success":
        detail = "; ".join(result.errors or []) or result.result or ""
        label = "" if result.subtype == "success" else result.subtype  # API errors come as "success"
        return TurnResult("error", ": ".join(filter(None, [label, detail])), session_id)
    return TurnResult("done", result.result or progress.last_text, session_id)


def _jsonable(obj: Any) -> Any:
    """Convert SDK dataclasses to plain JSON data, keeping each class name under `_type`."""
    if is_dataclass(obj) and not isinstance(obj, type):
        data = {f.name: _jsonable(getattr(obj, f.name)) for f in fields(obj)}
        return {"_type": type(obj).__name__, **data}
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj


def _write(transcript: TextIO, data: Any) -> None:
    """Append one JSON line and flush, so `subex log -f` sees it at once."""
    transcript.write(json.dumps(data, default=str) + "\n")
    transcript.flush()
