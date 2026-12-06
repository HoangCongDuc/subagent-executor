"""Records shared by the core and the backends: the executor record and a turn result."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

State = Literal["running", "asking", "reported", "error"]


@dataclass
class ExecRecord:
    """Content of `<session>/<name>/exec.json`."""

    backend: str
    model: str
    max_turns: int
    cwd: str
    backend_session_id: str | None = None
    state: State = "running"
    turns: int = 0
    pid: int | None = None
    pending_questions: list[str] = field(default_factory=list)
    updated: str = ""


@dataclass
class TurnResult:
    """What a backend returns for one turn.

    `kind` is "done" when the executor wrote a final message (the core reads its
    first word) and "error" when the runner failed; `text` is then a short error.
    """

    kind: Literal["done", "error"]
    text: str
    backend_session_id: str | None


# run_turn(record, message, exec_dir, scratch, system_append) -> TurnResult
RunTurn = Callable[[ExecRecord, str, Path, Path, str], TurnResult]
