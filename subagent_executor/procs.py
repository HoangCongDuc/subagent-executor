"""Runner processes: liveness with a host check, and killing a process tree. Assumption: Linux (/proc)."""

import os
import signal
import socket
from pathlib import Path


def hostname() -> str:
    """Return the name of this host, stored next to each runner pid."""
    return socket.gethostname()


def runner_alive(pid: int | None, host: str | None) -> bool:
    """A runner is alive only when it ran on this host and its pid exists."""
    return pid is not None and host == hostname() and pid_exists(pid)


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
