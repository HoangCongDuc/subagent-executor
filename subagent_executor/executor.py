"""Executor turns: state transitions, the question log, the system prompt, printed output."""

import os
import re
import sys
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
WAIT_POLL = 0.3  # seconds between two reads of exec.json while a spawn or send waits for its turn
CRASHED = "the runner had crashed; the turn ended without a result"

Runner = tuple[int | None, str | None]  # (pid, host) of a runner, as exec.json stores them


def spawn(
    exec_id: str, backend: str, model: str, max_turns: int, brief: str, agent: str | None = None, bash_max_ms: int | None = None
) -> None:
    """Create an executor, start its first turn in a worker, and print the result when the turn ends."""
    if agent and agent not in {a.name for a in AGENT_LISTS[backend](Path.cwd())}:
        raise state.SubexError(f"unknown agent: {agent}")
    folder = state.exec_dir(exec_id)
    try:
        folder.mkdir()  # mkdir is the atomic "already exists" check
    except FileExistsError:
        raise state.ExecutorExists(f"executor exists: {exec_id}") from None
    (folder / "transcript.jsonl").touch()
    record = ExecRecord(backend, model, max_turns, str(Path.cwd()), agent=agent, bash_max_ms=bash_max_ms)
    with file_lock(folder / "lock"):
        runner = _start_turn(exec_id, folder, record, brief)
    print(_await_turn(exec_id, folder, runner, record.turns))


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
        record.state, record.pending_questions = "running", []
        runner = _start_turn(exec_id, folder, record, message)
    print("started a new turn" + (f"; logged {', '.join(ids)}" if ids else ""), flush=True)
    print(_await_turn(exec_id, folder, runner, record.turns))


def wait(exec_id: str) -> None:
    """Wait for the running turn to end, then print what spawn or send print; when idle, print the last result."""
    folder = state.existing_exec_dir(exec_id)
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
    if record.state == "running":  # a dead runner too: _await_turn ends its turn as a crash
        print(_await_turn(exec_id, folder, (record.pid, record.host), record.turns))
        return
    path = _result_path(folder, record.turns)
    if not path.is_file():
        raise state.SubexError(f"{exec_id} has no result yet")
    print(path.read_text())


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
    return _conclude(exec_id, folder, record, result, steers)


@dataclass
class _Turn:
    """The core side of one running turn: the hooks a backend calls (TurnHooks)."""

    folder: Path
    exec_id: str
    stopping: bool = False  # a stop entry was taken; steers after it are dropped
    dropped: list[MailEntry] = field(default_factory=list)  # queued steers that no turn will see
    result: TurnResult | None = None  # the final result, set by finish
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
            _conclude(self.exec_id, self.folder, state.read_exec(self.folder), self.result, self.dropped)


def _start_turn(exec_id: str, folder: Path, record: ExecRecord, message: str) -> Runner:
    """Hand the turn to a new detached worker, record the worker as the runner, and return it. The caller holds the lock.

    The worker first waits for this lock, so it runs only once exec.json names it. And
    its pid exists before exec.json names it, so no reader sees a crashed runner.
    """
    (folder / "message.txt").write_text(message)
    procs.write_heartbeat(folder)  # before exec.json says `running`, so no reader sees it without a heartbeat
    record.pid, record.host = _launch(exec_id, folder), procs.hostname()
    state.write_exec(folder, record)
    return record.pid, record.host


def _launch(exec_id: str, folder: Path) -> int:
    """Start `run_worker(exec_id)` in a detached process; return its pid.

    The cwd is the executor folder, so `-m` puts no project file on sys.path; the
    backend takes the project cwd from the record.
    """
    argv = [sys.executable, "-m", "subagent_executor.worker", exec_id]
    root = str(Path(__file__).resolve().parent.parent)  # the worker may not find the package otherwise
    path = os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")]))
    return procs.detach(argv, folder, folder / "worker.log", {**os.environ, "PYTHONPATH": path})


def run_worker(exec_id: str) -> None:
    """Run the turn that spawn or send handed to this process: the worker side of `_start_turn`.

    Do nothing when exec.json does not name this process as the runner of a running
    turn: the CLI died before the handoff, or the turn already ended.
    """
    folder = state.exec_dir(exec_id)
    with file_lock(folder / "lock"):
        if not (folder / "exec.json").is_file():
            return
        record = state.read_exec(folder)
        if (record.state, record.pid, record.host) != ("running", os.getpid(), procs.hostname()):
            return
        message = (folder / "message.txt").read_text()
    _run_and_store(exec_id, folder, record, message)


def _run_and_store(exec_id: str, folder: Path, record: ExecRecord, message: str) -> None:
    """Run the turn outside the lock; store the outcome and the output to print."""
    scratch = state.scratch_dir(exec_id)
    scratch.mkdir(parents=True, exist_ok=True)
    log_path = state.session_dir(state.split_exec_id(exec_id)[0]) / "log.md"
    run_turn = BACKENDS[record.backend]
    turn = _Turn(folder, exec_id)
    try:
        result = run_turn(record, message, folder, scratch, system_append(log_path, scratch), turn)
    except Exception as e:  # the state must never stay `running`
        result = TurnResult("error", f"runner error: {e}", None)
    turn.store(result)


def _await_turn(exec_id: str, folder: Path, runner: Runner, turns: int) -> str:
    """Wait on disk until the turn that `runner` runs as turn `turns + 1` ends; return the output to print.

    A runner that died ends its turn here as a crash, like `stop` would.
    """
    while _runs_turn(folder, runner, turns):
        time.sleep(WAIT_POLL)
    with file_lock(folder / "lock"):
        record = state.read_exec(folder)
        if _is_turn(record, runner, turns):  # the loop saw this turn with a dead runner
            _end_dead_turn(exec_id, folder, record, TurnResult("error", CRASHED, None))
        path = _result_path(folder, turns + 1)
        if path.is_file():
            return path.read_text()
        # a send found the dead runner first and started a new turn without a result for this one
        return f"{_header(exec_id, record)}\n{CRASHED}"


def _runs_turn(folder: Path, runner: Runner, turns: int) -> bool:
    """True while exec.json shows the turn after `turns` run by `runner`, and that runner is alive."""
    return _is_turn(state.read_exec(folder), runner, turns) and procs.runner_alive(folder, *runner)


def _is_turn(record: ExecRecord, runner: Runner, turns: int) -> bool:
    """True when `record` is running the turn after `turns` with `runner`."""
    return record.state == "running" and (record.pid, record.host) == runner and record.turns == turns


def _result_path(folder: Path, turn: int) -> Path:
    """Return the file that holds the printed output of turn number `turn`."""
    return folder / "results" / f"{turn}.txt"


def _conclude(exec_id: str, folder: Path, record: ExecRecord, result: TurnResult, dropped: list[MailEntry]) -> str:
    """Store `result`, write the header and text into the result file of the turn; return the text. The caller holds the lock."""
    _store(record, result)
    text = result.text + _dropped_note(dropped)
    path = _result_path(folder, record.turns)
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"{_header(exec_id, record)}\n{text}")  # before exec.json, so a crash between loses no result
    state.write_exec(folder, record)
    return text


def _dropped_note(steers: list[MailEntry]) -> str:
    """Return the lines that list queued messages that no turn saw, or ""."""
    if not steers:
        return ""
    return "\n\nDropped messages:\n" + "\n".join(f"- {s['text']}" for s in steers)


def _header(exec_id: str, record: ExecRecord) -> str:
    """Return the header line: executor, state, turns (P2.6)."""
    return f"{exec_id} {effective_state(state.exec_dir(exec_id), record)} turn {record.turns}"


def _store(record: ExecRecord, result: TurnResult) -> None:
    """Set the final state, count the turn, store pending questions in `record`."""
    record.state = turn_state(result)
    record.turns += 1
    record.pid = record.host = None
    record.backend_session_id = result.backend_session_id or record.backend_session_id
    record.pending_questions = split_questions(result.text) if record.state == "asking" else []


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
    """Return the text appended to the system prompt: the protocol with the log and scratch paths filled in."""
    protocol = (files("subagent_executor") / "prompts" / "executor-protocol.md").read_text()
    return protocol.replace("{log_path}", str(log_path)).replace("{scratch}", str(scratch))
