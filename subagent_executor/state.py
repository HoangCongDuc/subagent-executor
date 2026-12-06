"""State folder layout: sessions, the shared log, and executor records."""

import json
import os
import re
import secrets
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from subagent_executor.lock import file_lock
from subagent_executor.records import ExecRecord, MailEntry


class SubexError(Exception):
    """An error that the CLI prints as one line before it exits 1."""


class UnknownSession(SubexError):
    """Raised when a session id has no folder."""


class UnknownExecutor(SubexError):
    """Raised when an executor id has no folder."""


class ExecutorExists(SubexError):
    """Raised when `spawn` names an executor that already exists."""


def state_root() -> Path:
    """Return `${XDG_STATE_HOME:-~/.local/state}/subagent-executor`."""
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "subagent-executor"


def config_dir() -> Path:
    """Return `${XDG_CONFIG_HOME:-~/.config}/subagent-executor`."""
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "subagent-executor"


def now() -> str:
    """Return the local time as an ISO string, to the second."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def session_dir(session: str) -> Path:
    """Return the folder of an existing session."""
    path = state_root() / session
    if not path.is_dir():
        raise UnknownSession(f"unknown session: {session}")
    return path


def create_session(scratch: Path | None) -> str:
    """Create a session folder with session.json and an empty log.md; return its id."""
    root = state_root()
    root.mkdir(parents=True, exist_ok=True)
    while True:
        session = "s" + secrets.token_hex(2)[:3]
        try:
            (root / session).mkdir()  # mkdir is the atomic collision check
        except FileExistsError:
            continue
        break
    record = {
        "id": session,
        "created": datetime.now().astimezone().isoformat(),
        "cwd": str(Path.cwd()),
        "scratch": str(scratch.resolve()) if scratch else None,
    }
    (root / session / "session.json").write_text(json.dumps(record, indent=2) + "\n")
    (root / session / "log.md").touch()
    return session


def list_sessions() -> list[dict]:
    """Return session records, newest first."""
    records = [json.loads(p.read_text()) for p in state_root().glob("*/session.json")]
    return sorted(records, key=lambda r: r["created"], reverse=True)


def append_log_entries(session: str, prefix: str, label: str, bodies: list[str]) -> list[str]:
    """Append `## <prefix><k> (<label>)` entries to the session log under its lock; return the ids.

    Ids count the existing headings with the same prefix, so N and Q ids never collide.
    """
    folder = session_dir(session)
    log = folder / "log.md"
    with file_lock(folder / "log.lock"):
        count = len(re.findall(rf"^## {prefix}\d+ ", log.read_text(), re.MULTILINE))
        ids = [f"{prefix}{count + k}" for k in range(1, len(bodies) + 1)]
        with log.open("a") as f:
            for entry_id, body in zip(ids, bodies):
                f.write(f"## {entry_id} ({label})\n\n{body}\n\n")
    return ids


def add_note(session: str, text: str) -> str:
    """Append a note entry to the session log; return its id (N1, N2, ...)."""
    return append_log_entries(session, "N", "note", [text])[0]


def log_answers(exec_id: str, questions: list[str], answer: str) -> list[str]:
    """Append one Q entry per question, each with the same answer; return the ids."""
    bodies = [f"{q}\n\nAnswer: {answer}" for q in questions]
    return append_log_entries(split_exec_id(exec_id)[0], "Q", exec_id, bodies)


def split_exec_id(exec_id: str) -> tuple[str, str]:
    """Split `s3f2.A` into the session id and the executor name."""
    session, _, name = exec_id.partition(".")
    if not session or not name:
        raise SubexError(f"bad executor id: {exec_id}; expected <session>.<name>, e.g. s3f2.A")
    return session, name


def exec_dir(exec_id: str) -> Path:
    """Return the folder of an executor; it may not exist yet."""
    session, name = split_exec_id(exec_id)
    return session_dir(session) / name


def existing_exec_dir(exec_id: str) -> Path:
    """Return the folder of an existing executor."""
    folder = exec_dir(exec_id)
    if not (folder / "exec.json").is_file():
        raise UnknownExecutor(f"unknown executor: {exec_id}")
    return folder


def read_exec(folder: Path) -> ExecRecord:
    """Read `exec.json` of an executor folder."""
    return ExecRecord(**json.loads((folder / "exec.json").read_text()))


def write_exec(folder: Path, record: ExecRecord) -> None:
    """Write `exec.json` atomically, with a fresh `updated` time."""
    record.updated = now()
    tmp = folder / "exec.json.tmp"
    tmp.write_text(json.dumps(asdict(record), indent=2) + "\n")
    tmp.replace(folder / "exec.json")


def list_execs(session: str) -> list[tuple[str, ExecRecord]]:
    """Return (executor id, record) pairs of a session, sorted by name."""
    folders = sorted(p.parent for p in session_dir(session).glob("*/exec.json"))
    return [(f"{session}.{f.name}", read_exec(f)) for f in folders]


def scratch_dir(exec_id: str) -> Path:
    """Return the scratch folder of an executor (P6.2): `<scratch>/<name>` or `<session>/scratch/<name>`."""
    session, name = split_exec_id(exec_id)
    folder = session_dir(session)
    scratch = json.loads((folder / "session.json").read_text())["scratch"]
    return (Path(scratch) if scratch else folder / "scratch") / name


def read_allow(folder: Path) -> list[str]:
    """Return the permission rules granted to an executor (`allow.json`), or []."""
    path = folder / "allow.json"
    return json.loads(path.read_text()) if path.is_file() else []


def add_allow(folder: Path, rule: str) -> None:
    """Add a rule to `allow.json` under the executor lock; a rule that is already there stays once."""
    with file_lock(folder / "lock"):
        rules = read_allow(folder)
        if rule in rules:
            return
        tmp = folder / "allow.json.tmp"
        tmp.write_text(json.dumps([*rules, rule], indent=2) + "\n")
        tmp.replace(folder / "allow.json")


def append_mail(folder: Path, entry: MailEntry) -> None:
    """Append one entry to the mailbox of an executor. The caller holds the executor lock."""
    with (folder / "mailbox.jsonl").open("a") as f:
        f.write(json.dumps(entry) + "\n")


def take_mail(folder: Path) -> list[MailEntry]:
    """Read and empty the mailbox of an executor. The caller holds the executor lock."""
    path = folder / "mailbox.jsonl"
    if not path.is_file():
        return []
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    path.write_text("")
    return entries
