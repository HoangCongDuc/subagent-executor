"""Records shared by the core and the backends: the executor record, a turn result, the turn hooks."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, TypedDict

State = Literal["running", "asking", "reported", "stopped", "error"]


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
    host: str | None = None
    pending_questions: list[str] = field(default_factory=list)
    agent: str | None = None
    bash_max_ms: int | None = None
    updated: str = ""


@dataclass
class AgentInfo:
    """One line of `subex agents`: the name, where it comes from, and a description."""

    name: str
    source: Literal["built-in", "user", "project"]
    description: str


@dataclass
class TurnResult:
    """What a backend returns for one turn.

    `kind` is "done" when the executor wrote a final message (the core reads its
    first word), "stopped" when `subex stop` ended the turn, and "error" when the
    runner failed; `text` is then a short error.
    """

    kind: Literal["done", "stopped", "error"]
    text: str
    backend_session_id: str | None


class _MailKind(TypedDict):
    kind: Literal["steer", "stop"]


class MailEntry(_MailKind, total=False):
    """One line of `<exec>/mailbox.jsonl`: a steer (`text`, `now`) or a stop."""

    text: str
    now: bool


class TurnHooks(Protocol):
    """Callbacks from a backend into the core while a turn runs."""

    def on_session(self, session_id: str) -> None:
        """Store the backend session id at once, so a killed turn stays resumable."""

    def take_mail(self) -> list[MailEntry]:
        """Read and empty the mailbox under the executor lock."""

    def finish(self, result: TurnResult, force: bool = False) -> list[MailEntry]:
        """Return the waiting steers; or, if none waits or `force`, take `result` as final and return [].

        After [] the core holds the executor lock until it stores the result, which
        happens after `run_turn` returns. So the backend must stop every task that
        calls a hook, then close its client and return.
        """


# list_agents(cwd) -> every agent that a spawn with --agent can name
ListAgents = Callable[[Path], list[AgentInfo]]

# run_turn(record, message, exec_dir, scratch, system_append, hooks) -> TurnResult
RunTurn = Callable[[ExecRecord, str, Path, Path, str, TurnHooks], TurnResult]
