"""State folder layout and session records."""

import json
import os
import re
import secrets
from datetime import datetime
from pathlib import Path

from subagent_executor.lock import file_lock


class UnknownSession(Exception):
    """Raised when a session id has no folder."""


def state_root() -> Path:
    """Return `${XDG_STATE_HOME:-~/.local/state}/subagent-executor`."""
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "subagent-executor"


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


def add_note(session: str, text: str) -> str:
    """Append a note entry to the session log under the lock; return its id (N1, N2, ...).

    Assumption: question ids use the `Q` prefix, so `N` ids never collide with them.
    """
    folder = session_dir(session)
    log = folder / "log.md"
    with file_lock(folder / "log.lock"):
        count = len(re.findall(r"^## N\d+ ", log.read_text(), re.MULTILINE))
        entry_id = f"N{count + 1}"
        with log.open("a") as f:
            f.write(f"## {entry_id} (note)\n\n{text}\n\n")
    return entry_id
