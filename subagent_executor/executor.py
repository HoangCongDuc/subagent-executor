"""Executor turns: state transitions, the question log, the system prompt, printed output."""

import os
import re
from importlib.resources import files
from pathlib import Path

from subagent_executor import state
from subagent_executor.backends import BACKENDS
from subagent_executor.lock import file_lock
from subagent_executor.records import ExecRecord, State, TurnResult

QUESTION_MARKER = re.compile(r"^Q:", re.MULTILINE)


class TurnRunning(state.SubexError):
    """Raised when `send` finds a live runner (stage 4 replaces this with steering)."""


def spawn(exec_id: str, backend: str, model: str, max_turns: int, brief: str) -> None:
    """Create an executor, run its first turn, and print the result."""
    folder = state.exec_dir(exec_id)
    try:
        folder.mkdir()  # mkdir is the atomic "already exists" check
    except FileExistsError:
        raise state.ExecutorExists(f"executor exists: {exec_id}") from None
    (folder / "transcript.jsonl").touch()
    record = ExecRecord(backend, model, max_turns, str(Path.cwd()), pid=os.getpid())
    state.write_exec(folder, record)
    _run_and_print(exec_id, folder, record, brief)


def send(exec_id: str, message: str) -> None:
    """Start a new turn with `message`; log the answered questions when the executor was asking."""
    folder = state.existing_exec_dir(exec_id)
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
        current = effective_state(record)
        if current == "running":
            raise TurnRunning(f"turn running: {exec_id}")
        ids = state.log_answers(exec_id, record.pending_questions, message) if current == "asking" else []
        record.state, record.pid, record.pending_questions = "running", os.getpid(), []
        state.write_exec(folder, record)
    print("started a new turn" + (f"; logged {', '.join(ids)}" if ids else ""))
    _run_and_print(exec_id, folder, record, message)


def status_lines(session: str) -> list[str]:
    """Return one tab-separated line per executor: id, state, turns, model, updated."""
    return [
        "\t".join([exec_id, effective_state(r), str(r.turns), r.model, r.updated])
        for exec_id, r in state.list_execs(session)
    ]


def effective_state(record: ExecRecord) -> State:
    """Return the stored state, but `error` for a running record whose runner process is gone."""
    if record.state == "running" and not _pid_alive(record.pid):
        return "error"
    return record.state


def _pid_alive(pid: int | None) -> bool:
    """Check that a process exists. Assumption: the runner ran on this host."""
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _run_and_print(exec_id: str, folder: Path, record: ExecRecord, message: str) -> None:
    """Run the turn outside the lock, store the outcome, and print the header and final message."""
    scratch = state.scratch_dir(exec_id)
    scratch.mkdir(parents=True, exist_ok=True)
    log_path = state.session_dir(state.split_exec_id(exec_id)[0]) / "log.md"
    run_turn = BACKENDS[record.backend]
    result = run_turn(record, message, folder, scratch, system_append(log_path, scratch))
    record = _finish(folder, result)
    print(f"{exec_id} {record.state} turn {record.turns}")
    print(result.text)


def _finish(folder: Path, result: TurnResult) -> ExecRecord:
    """Under the executor lock, set the final state, count the turn, and store pending questions."""
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
        record.state = turn_state(result)
        record.turns += 1
        record.pid = None
        record.backend_session_id = result.backend_session_id or record.backend_session_id
        record.pending_questions = split_questions(result.text) if record.state == "asking" else []
        state.write_exec(folder, record)
    return record


def turn_state(result: TurnResult) -> State:
    """Map a turn result to a state: first word QUESTION -> asking, anything else -> reported (P4.2)."""
    if result.kind == "error":
        return "error"
    return "asking" if re.match(r"\W*QUESTION\b", result.text) else "reported"


def split_questions(text: str) -> list[str]:
    """Split a QUESTION message on `Q:` marker lines; without a marker the whole message is one question."""
    starts = [m.start() for m in QUESTION_MARKER.finditer(text)]
    if not starts:
        return [text.strip()]
    return [text[a:b].strip() for a, b in zip(starts, starts[1:] + [len(text)])]


def system_append(log_path: Path, scratch: Path) -> str:
    """Return the text appended to the system prompt: the filled protocol, then executor.md."""
    prompts = files("subagent_executor") / "prompts"
    protocol = (prompts / "executor-protocol.md").read_text()
    protocol = protocol.replace("{log_path}", str(log_path)).replace("{scratch}", str(scratch))
    user_file = state.config_dir() / "executor.md"
    executor = user_file.read_text() if user_file.is_file() else (prompts / "executor.md").read_text()
    return f"{protocol}\n{executor}"
