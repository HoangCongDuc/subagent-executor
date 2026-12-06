"""Executor turns: state transitions, the question log, the system prompt, printed output."""

import os
import re
import time
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from subagent_executor import procs, state
from subagent_executor.backends.registry import AGENT_LISTS, BACKENDS
from subagent_executor.lock import file_lock
from subagent_executor.records import ExecRecord, MailEntry, State, TurnResult

QUESTION_MARKER = re.compile(r"^Q:", re.MULTILINE)


STOP_WAIT = 5.0  # seconds that `stop` waits for the runner before it kills it
STOP_POLL = 0.1


def spawn(exec_id: str, backend: str, model: str, max_turns: int, brief: str, agent: str | None = None) -> None:
    """Create an executor, run its first turn, and print the result."""
    if agent and agent not in {a.name for a in AGENT_LISTS[backend](Path.cwd())}:
        raise state.SubexError(f"unknown agent: {agent}")
    folder = state.exec_dir(exec_id)
    try:
        folder.mkdir()  # mkdir is the atomic "already exists" check
    except FileExistsError:
        raise state.ExecutorExists(f"executor exists: {exec_id}") from None
    (folder / "transcript.jsonl").touch()
    record = ExecRecord(
        backend, model, max_turns, str(Path.cwd()), pid=os.getpid(), host=procs.hostname(), agent=agent
    )
    state.write_exec(folder, record)
    _run_and_print(exec_id, folder, record, brief)


def send(exec_id: str, message: str, now: bool = False) -> None:
    """Steer the running turn (case A), or start a new turn with `message` (case B, P2.7).

    In case B, log the answered questions when the executor was asking.
    """
    folder = state.existing_exec_dir(exec_id)
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
        current = effective_state(folder, record)
        if current == "running":
            state.append_mail(folder, {"kind": "steer", "text": message, "now": now})
            print("queued into the running turn")
            return
        ids = state.log_answers(exec_id, record.pending_questions, message) if current == "asking" else []
        if current == "error" and record.state == "running":
            procs.kill_marked(exec_id)  # the dead runner may have left its CLI running
        state.take_mail(folder)  # entries left by a dead runner belong to no turn
        record.state, record.pid, record.host, record.pending_questions = "running", os.getpid(), procs.hostname(), []
        state.write_exec(folder, record)
    print("started a new turn" + (f"; logged {', '.join(ids)}" if ids else ""))
    _run_and_print(exec_id, folder, record, message)


def stop(exec_id: str) -> None:
    """Stop the running turn (P2.8): ask the runner through the mailbox, kill it after STOP_WAIT."""
    folder = state.existing_exec_dir(exec_id)
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
        running = effective_state(folder, record) == "running"
        if running:
            state.append_mail(folder, {"kind": "stop"})
    if running:
        _wait_not_running(folder)
        _kill_runner(exec_id, folder)  # does nothing when the runner already stored a final state
    record = state.read_exec(folder)
    print(_header(exec_id, record))
    if running and record.state == "stopped":
        print("STOPPED")


def allow(exec_id: str, rule: str) -> None:
    """Grant a permission rule to an executor; it applies from the next turn (P4.4)."""
    state.add_allow(state.existing_exec_dir(exec_id), rule)
    print(f"granted {rule} to {exec_id}; applies from its next turn")


def status_lines(session: str) -> list[str]:
    """Return one tab-separated line per executor: id, state, turns, model, updated."""
    return [
        "\t".join([exec_id, effective_state(state.exec_dir(exec_id), r), str(r.turns), r.model, r.updated])
        for exec_id, r in state.list_execs(session)
    ]


def effective_state(folder: Path, record: ExecRecord) -> State:
    """Return the stored state, but `error` for a running record whose runner is gone."""
    if record.state == "running" and not procs.runner_alive(folder, record.pid, record.host):
        return "error"
    return record.state


def _wait_not_running(folder: Path) -> None:
    """Poll exec.json until the state leaves `running` or the runner dies, at most STOP_WAIT seconds."""
    deadline = time.monotonic() + STOP_WAIT
    while time.monotonic() < deadline and effective_state(folder, state.read_exec(folder)) == "running":
        time.sleep(STOP_POLL)


def _kill_runner(exec_id: str, folder: Path) -> None:
    """Under the lock, kill a runner that is still running (or mark a dead one), and store STOPPED.

    Also kills the marked CLI processes, which survive a dead runner.
    """
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
        if record.state != "running":
            return  # the runner finished between the wait and the lock
        if procs.runner_alive(folder, record.pid, record.host) and record.host == procs.hostname():
            procs.kill_tree(record.pid)
        procs.kill_marked(exec_id)
        state.take_mail(folder)
        _store(folder, record, TurnResult("stopped", "STOPPED", None))


@dataclass
class _Turn:
    """The core side of one running turn: the hooks a backend calls (TurnHooks)."""

    folder: Path
    record: ExecRecord | None = None  # set once the result is stored
    result: TurnResult | None = None

    def on_session(self, session_id: str) -> None:
        """Store the backend session id in exec.json at once."""
        with file_lock(self.folder / "lock"):
            record = state.read_exec(self.folder)
            record.backend_session_id = session_id
            state.write_exec(self.folder, record)

    def take_mail(self) -> list[MailEntry]:
        """Read and empty the mailbox under the executor lock."""
        with file_lock(self.folder / "lock"):
            return state.take_mail(self.folder)

    def finish(self, result: TurnResult, force: bool = False) -> list[MailEntry]:
        """Under the lock: return the waiting steers, or store `result` and return [].

        A stop result, a stop entry, or `force` stores the result and drops the steers: a stop wins.
        """
        with file_lock(self.folder / "lock"):
            mail = state.take_mail(self.folder)
            steers = [m for m in mail if m["kind"] == "steer"]
            final = force or result.kind == "stopped" or len(steers) < len(mail)
            if steers and not final:
                return steers
            self.record = _store(self.folder, state.read_exec(self.folder), result)
            self.result = result
        return []


def _run_and_print(exec_id: str, folder: Path, record: ExecRecord, message: str) -> None:
    """Run the turn outside the lock, store the outcome, and print the header and final message."""
    scratch = state.scratch_dir(exec_id)
    scratch.mkdir(parents=True, exist_ok=True)
    log_path = state.session_dir(state.split_exec_id(exec_id)[0]) / "log.md"
    run_turn = BACKENDS[record.backend]
    turn = _Turn(folder)
    result = run_turn(record, message, folder, scratch, system_append(log_path, scratch), turn)
    if turn.result is None:  # the backend failed before it called finish
        turn.finish(result, force=True)
    print(_header(exec_id, turn.record))
    print(turn.result.text)


def _header(exec_id: str, record: ExecRecord) -> str:
    """Return the header line: executor, state, turns (P2.6)."""
    return f"{exec_id} {effective_state(state.exec_dir(exec_id), record)} turn {record.turns}"


def _store(folder: Path, record: ExecRecord, result: TurnResult) -> ExecRecord:
    """Set the final state, count the turn, store pending questions. The caller holds the lock."""
    record.state = turn_state(result)
    record.turns += 1
    record.pid = record.host = None
    record.backend_session_id = result.backend_session_id or record.backend_session_id
    record.pending_questions = split_questions(result.text) if record.state == "asking" else []
    state.write_exec(folder, record)
    return record


def turn_state(result: TurnResult) -> State:
    """Map a turn result to a state: first word QUESTION -> asking, anything else -> reported (P4.2)."""
    if result.kind != "done":
        return result.kind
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
