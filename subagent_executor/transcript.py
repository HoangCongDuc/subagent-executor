"""Readable view of `transcript.jsonl`: one line per message (one per content block)."""

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO

WIDTH = 200


def format_entry(entry: dict[str, Any]) -> list[str]:
    """Return the readable lines of one transcript entry."""
    kind = entry.get("_type", "?")
    if kind == "Prompt":
        return [f"prompt: {_short(entry['content'])}"]
    if kind == "AssistantMessage":
        return [_block("assistant", b) for b in entry["content"]]
    if kind == "UserMessage":
        content = entry["content"]
        return [f"user: {_short(content)}"] if isinstance(content, str) else [_block("user", b) for b in content]
    if kind == "ResultMessage":
        return [f"result {entry['subtype']}: {_short(entry.get('result') or '')}"]
    if "subtype" in entry:
        return [f"system: {entry['subtype']}"]
    return [kind]


def _block(role: str, block: dict[str, Any]) -> str:
    """Format one content block: text, tool call, tool result, or thinking."""
    kind = block.get("_type")
    if kind == "TextBlock":
        return f"{role}: {_short(block['text'])}"
    if kind == "ToolUseBlock":
        return f"tool {block['name']}: {_short(json.dumps(block['input']))}"
    if kind == "ToolResultBlock":
        return f"tool result: {_short(str(block.get('content') or ''))}"
    if kind == "ThinkingBlock":
        return f"thinking: {_short(block['thinking'])}"
    return f"{role}: {kind}"


def _short(text: str) -> str:
    """Put text on one line and cut it to WIDTH characters."""
    flat = " ".join(text.split())
    return flat if len(flat) <= WIDTH else flat[: WIDTH - 3] + "..."


def read_lines(path: Path, follow: bool) -> Iterator[str]:
    """Yield the readable lines of a transcript; with `follow`, wait for new entries forever."""
    with path.open() as f:
        for raw in _raw_lines(f, follow):
            yield from format_entry(json.loads(raw))


def _raw_lines(f: TextIO, follow: bool) -> Iterator[str]:
    """Yield complete lines; with `follow`, poll for more and never yield a half-written line."""
    while True:
        pos = f.tell()
        raw = f.readline()
        if raw.endswith("\n"):
            yield raw
            continue
        if not follow:
            return
        f.seek(pos)
        time.sleep(0.5)
