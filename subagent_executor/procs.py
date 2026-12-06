"""Runner processes: liveness with a host check, and killing a process tree. Assumption: Linux (/proc)."""

import os
import signal
import socket
import time
from pathlib import Path

HEARTBEAT_EVERY = 2.0  # seconds between two heartbeats of a runner
HEARTBEAT_MAX_AGE = 15.0  # a runner on another host is dead when its heartbeat is older
EXEC_ENV = "SUBEX_EXEC"  # env var that marks the CLI process of an executor, and so its children


def hostname() -> str:
    """Return the name of this host, stored next to each runner pid."""
    return socket.gethostname()


def runner_alive(folder: Path, pid: int | None, host: str | None) -> bool:
    """Same host: the pid exists. Other host: the heartbeat in `folder` is young."""
    if pid is None:
        return False
    if host == hostname():
        return pid_exists(pid)
    return heartbeat_fresh(folder)


def write_heartbeat(folder: Path) -> None:
    """Write the current time into `<folder>/heartbeat` atomically, so a reader never sees a partial write."""
    tmp = folder / "heartbeat.tmp"
    tmp.write_text(str(time.time()))
    tmp.replace(folder / "heartbeat")


def heartbeat_fresh(folder: Path) -> bool:
    """True when the heartbeat is younger than HEARTBEAT_MAX_AGE.

    Reads the content, not the mtime, because NFS caches file attributes.
    """
    try:
        return time.time() - float((folder / "heartbeat").read_text()) < HEARTBEAT_MAX_AGE
    except (OSError, ValueError):
        return False


def pid_exists(pid: int) -> bool:
    """Check that a process exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def descendants(pid: int) -> list[int]:
    """Return all descendant pids of `pid`, found through the ppid field of /proc/<pid>/stat."""
    children: dict[int, list[int]] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            text = stat.read_text()
        except OSError:
            continue  # the process exited during the walk
        # The comm field may hold spaces and parentheses, so split after the last ")".
        ppid = int(text.rsplit(")", 1)[1].split()[1])
        children.setdefault(ppid, []).append(int(stat.parent.name))
    found, todo = [], [pid]
    while todo:
        kids = children.get(todo.pop(), [])
        found += kids
        todo += kids
    return found


def kill_tree(pid: int) -> None:
    """SIGKILL a process and all its descendants; collect the tree first, then kill the root first."""
    for target in [pid, *descendants(pid)]:
        try:
            os.kill(target, signal.SIGKILL)
        except ProcessLookupError:
            pass


def kill_marked(exec_id: str) -> None:
    """SIGKILL every process of the current user whose environment holds `SUBEX_EXEC=<exec_id>`.

    This reaches an orphan CLI and its children after a runner crash. The entry is
    matched whole (NUL-terminated), so `s1.A` does not match `s1.AB`.
    """
    entry = f"{EXEC_ENV}={exec_id}".encode() + b"\0"
    for environ in Path("/proc").glob("[0-9]*/environ"):
        pid = int(environ.parent.name)
        try:
            marked = entry in environ.read_bytes()
        except OSError:
            continue  # exited, or owned by another user
        if marked and pid != os.getpid():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
