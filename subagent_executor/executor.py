"""Executor turns: state transitions, the question log, the system prompt, printed output."""

import os
import re
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path

from subagent_executor import procs, state
from subagent_executor.backends.registry import AGENT_LISTS, BACKENDS
from subagent_executor.lock import file_lock
from subagent_executor.records import ExecRecord, MailEntry, State, TurnResult

QUESTION_MARKER = re.compile(r"^Q:", re.MULTILINE)


STOP_WAIT = 5.0  # seconds that `stop` waits for the runner before it kills it
STOP_POLL = 0.1
CRASHED = "the runner had crashed; the turn ended without a result"

Runner = tuple[int | None, str | None]  # (pid, host) of a runner, as exec.json stores them


def spawn(
    exec_id: str, backend: str, model: str, max_turns: int, brief: str, agent: str | None = None, bash_max_ms: int | None = None
) -> None:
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
        backend, model, max_turns, str(Path.cwd()), pid=os.getpid(), host=procs.hostname(), agent=agent,
        bash_max_ms=bash_max_ms,
    )
    procs.write_heartbeat(folder)  # before exec.json exists, so no reader sees `running` without a heartbeat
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
        procs.write_heartbeat(folder)
        state.write_exec(folder, record)
    print("started a new turn" + (f"; logged {', '.join(ids)}" if ids else ""))
    _run_and_print(exec_id, folder, record, message)


def stop(exec_id: str) -> None:
    """Stop the running turn (P2.8); print the header, then the result text when this call ended the turn."""
    folder = state.existing_exec_dir(exec_id)
    text = _stop(exec_id, folder)
    print(_header(exec_id, state.read_exec(folder)))
    if text:
        print(text)


def _stop(exec_id: str, folder: Path) -> str | None:
    """Ask the runner to stop through the mailbox, kill it after STOP_WAIT; return the text to print, if any.

    A crashed runner (state `running`, runner dead) gets the state `error` at once.
    """
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
        if record.state != "running":
            return None
        if not procs.runner_alive(folder, record.pid, record.host):
            return _end_dead_turn(exec_id, folder, record, TurnResult("error", CRASHED, None))
        state.append_mail(folder, {"kind": "stop"})
    seen = (record.pid, record.host)
    _wait_not_running(folder, seen)
    killed = _kill_runner(exec_id, folder, seen)
    if killed:
        return killed
    return "STOPPED" if state.read_exec(folder).state == "stopped" else None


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


def _wait_not_running(folder: Path, seen: Runner) -> None:
    """Poll exec.json, at most STOP_WAIT seconds, while the runner `seen` still runs the turn."""
    deadline = time.monotonic() + STOP_WAIT
    while time.monotonic() < deadline and _still_running(folder, seen):
        time.sleep(STOP_POLL)


def _still_running(folder: Path, seen: Runner) -> bool:
    """True while exec.json says `running` with the runner `seen`, and that runner is alive."""
    record = state.read_exec(folder)
    return record.state == "running" and (record.pid, record.host) == seen and procs.runner_alive(folder, *seen)


def _kill_runner(exec_id: str, folder: Path, seen: Runner) -> str | None:
    """Under the lock, kill the runner `seen` if it still runs the turn, store STOPPED, and return the text to print.

    Return None when the turn ended or a newer turn runs. A live runner on another
    host cannot be killed from here: raise, and leave the state as it is.
    """
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
        if record.state != "running" or (record.pid, record.host) != seen:
            return None
        alive = procs.runner_alive(folder, record.pid, record.host)
        if alive and record.host != procs.hostname():
            raise state.SubexError(f"the runner on host {record.host} could not be stopped from here")
        if alive:
            procs.kill_tree(record.pid)
        return _end_dead_turn(exec_id, folder, record, TurnResult("stopped", "STOPPED", None))


def _end_dead_turn(exec_id: str, folder: Path, record: ExecRecord, result: TurnResult) -> str:
    """Kill the marked CLI processes, empty the mailbox, store `result`; return its text with the dropped messages.

    The caller holds the lock. The marked CLI survives a dead runner, so it must go before a turn resumes the session.
    """
    procs.kill_marked(exec_id)
    steers = [m for m in state.take_mail(folder) if m["kind"] == "steer"]
    _store(folder, record, result)
    return result.text + _dropped_note(steers)


@dataclass
class _Turn:
    """The core side of one running turn: the hooks a backend calls (TurnHooks)."""

    folder: Path
    stopping: bool = False  # a stop entry was taken; steers after it are dropped
    dropped: list[MailEntry] = field(default_factory=list)  # queued steers that no turn will see
    result: TurnResult | None = None  # the final result, set by finish
    record: ExecRecord | None = None  # set once the result is stored
    lock: ExitStack = field(default_factory=ExitStack)  # the executor lock, held from finish until store

    def on_session(self, session_id: str) -> None:
        """Store the backend session id in exec.json at once."""
        with file_lock(self.folder / "lock"):
            record = state.read_exec(self.folder)
            record.backend_session_id = session_id
            state.write_exec(self.folder, record)

    def take_mail(self) -> list[MailEntry]:
        """Read and empty the mailbox under the executor lock; drop the steers that come after a stop."""
        with file_lock(self.folder / "lock"):
            mail = state.take_mail(self.folder)
        return [entry for entry in mail if self._admit(entry)]

    def _admit(self, entry: MailEntry) -> bool:
        """Pass an entry on, except a steer after a stop: record that one as dropped (a stop wins)."""
        if entry["kind"] == "stop":
            self.stopping = True
        elif self.stopping:
            self.dropped.append(entry)
            return False
        return True

    def finish(self, result: TurnResult, force: bool = False) -> list[MailEntry]:
        """Under the lock: return the waiting steers; or take `result` as final, keep the lock, and return [].

        A stop (a stopped result, a stop entry, an earlier stop) or `force` makes the
        result final and drops the steers. The lock stays held until `store`, so a
        `send` sees the final state only after the backend closed its client.
        """
        with ExitStack() as lock:
            lock.enter_context(file_lock(self.folder / "lock"))
            mail = state.take_mail(self.folder)
            steers = [m for m in mail if m["kind"] == "steer"]
            final = force or self.stopping or result.kind == "stopped" or len(steers) < len(mail)
            if steers and not final:
                return steers
            self.result = result
            self.dropped += steers
            self.lock = lock.pop_all()
        return []

    def store(self, fallback: TurnResult) -> None:
        """Store the final result and release the lock; finish with `fallback` first if the backend never did."""
        if self.result is None:
            self.finish(fallback, force=True)
        with self.lock:
            self.record = _store(self.folder, state.read_exec(self.folder), self.result)


def _run_and_print(exec_id: str, folder: Path, record: ExecRecord, message: str) -> None:
    """Run the turn outside the lock, store the outcome, and print the header and final message."""
    scratch = state.scratch_dir(exec_id)
    scratch.mkdir(parents=True, exist_ok=True)
    log_path = state.session_dir(state.split_exec_id(exec_id)[0]) / "log.md"
    run_turn = BACKENDS[record.backend]
    turn = _Turn(folder)
    try:
        result = run_turn(record, message, folder, scratch, system_append(log_path, scratch), turn)
    except Exception as e:  # the state must never stay `running`
        result = TurnResult("error", f"runner error: {e}", None)
    turn.store(result)
    print(_header(exec_id, turn.record))
    print(turn.result.text + _dropped_note(turn.dropped))


def _dropped_note(steers: list[MailEntry]) -> str:
    """Return the lines that list queued messages that no turn saw, or ""."""
    if not steers:
        return ""
    return "\n\nDropped messages:\n" + "\n".join(f"- {s['text']}" for s in steers)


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
