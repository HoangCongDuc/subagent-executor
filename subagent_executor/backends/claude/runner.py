"""Claude backend runner: run one executor turn through the Agent SDK (P4.1-P4.3)."""

import asyncio
import json
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from typing import Any, TextIO

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    Message,
    ResultMessage,
    SystemMessage,
    TextBlock,
)

from subagent_executor.records import ExecRecord, TurnResult
from subagent_executor.state import config_dir


@dataclass
class _Progress:
    """What the runner has seen so far in the turn."""

    session_id: str | None
    last_text: str = ""


def run_turn(
    record: ExecRecord, message: str, exec_dir: Path, scratch: Path, system_append: str
) -> TurnResult:
    """Run one turn: send `message`, stream the reply into the transcript, return the result."""
    progress = _Progress(record.backend_session_id)
    try:
        return asyncio.run(_run(record, message, exec_dir, scratch, system_append, progress))
    except Exception as e:
        return TurnResult("error", f"runner error: {e}", progress.session_id)


async def _run(
    record: ExecRecord,
    message: str,
    exec_dir: Path,
    scratch: Path,
    system_append: str,
    progress: _Progress,
) -> TurnResult:
    """Open a streaming client, send one query, and read until the ResultMessage."""
    result: ResultMessage | None = None
    with (exec_dir / "transcript.jsonl").open("a") as transcript:
        _write(transcript, {"_type": "Prompt", "content": message})
        async with ClaudeSDKClient(build_options(record, scratch, system_append)) as client:
            await client.query(message)
            async for msg in client.receive_response():
                _write(transcript, _jsonable(msg))
                _track(msg, progress)
                if isinstance(msg, ResultMessage):
                    result = msg
    if result is None:
        return TurnResult("error", "the turn ended without a result", progress.session_id)
    return _turn_result(result, progress)


def build_options(record: ExecRecord, scratch: Path, system_append: str) -> ClaudeAgentOptions:
    """Build SDK options: preset prompt + appended protocol, project/local settings, auto mode."""
    return ClaudeAgentOptions(
        system_prompt={"type": "preset", "preset": "claude_code", "append": system_append},
        setting_sources=["project", "local"],
        permission_mode="auto",
        model=record.model,
        max_turns=record.max_turns,
        cwd=record.cwd,
        resume=record.backend_session_id,
        add_dirs=[scratch],
        env=build_env(scratch),
    )


def build_env(scratch: Path) -> dict[str, str]:
    """Set TMPDIR to the scratch folder, and pass the stored OAuth token when the file exists."""
    env = {"TMPDIR": str(scratch)}
    token = config_dir() / "oauth_token"
    if token.is_file():
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token.read_text().strip()
    return env


def _track(msg: Message, progress: _Progress) -> None:
    """Save the session id from the init message and the last top-level assistant text."""
    if isinstance(msg, SystemMessage) and msg.subtype == "init":
        progress.session_id = msg.data["session_id"]
        return
    if isinstance(msg, AssistantMessage) and msg.parent_tool_use_id is None:
        text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
        progress.last_text = text or progress.last_text


def _turn_result(result: ResultMessage, progress: _Progress) -> TurnResult:
    """Map the ResultMessage to a TurnResult; error subtypes (e.g. max turns) give "error"."""
    session_id = progress.session_id or result.session_id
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
