import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from subagent_executor import procs
from subagent_executor.backends.claude import profiles as agents
from subagent_executor.cli import main


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temp HOME with one user agent that has a string `tools`, a model, and a permissionMode."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    folder = tmp_path / "home" / ".claude" / "agents"
    folder.mkdir(parents=True)
    (folder / "rev.md").write_text(
        "---\nname: reviewer\ndescription: Reviews code\ntools: Read, Grep\nmodel: opus\npermissionMode: plan\n---\n"
        "You review code.\n"
    )
    (folder / "lst.md").write_text("---\ndescription: List tools\ntools: [Read, Glob]\n---\nBody.\n")
    return tmp_path / "home"


def test_user_definitions(home: Path):
    defs = agents.user_agent_definitions()
    assert set(defs) == {"reviewer", "lst"}  # name from frontmatter, else the file stem
    rev = defs["reviewer"]
    assert (rev.description, rev.prompt, rev.tools) == ("Reviews code", "You review code.", ["Read", "Grep"])
    assert (rev.model, rev.permissionMode) == (None, None)
    assert defs["lst"].tools == ["Read", "Glob"]


def test_no_user_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    assert agents.user_agent_definitions() == {}


def test_agents_command(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    project = tmp_path / "proj"
    (project / ".claude" / "agents").mkdir(parents=True)
    (project / ".claude" / "agents" / "p.md").write_text("---\nname: pa\ndescription: Project\n  agent\n---\nx")
    monkeypatch.chdir(project)
    main(["agents"])
    lines = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    sources = {name: (source, desc) for name, source, desc in lines}
    assert sources["Explore"][0] == "built-in" and sources["general-purpose"][0] == "built-in"
    assert sources["reviewer"] == ("user", "Reviews code")
    assert sources["pa"] == ("project", "Project agent")
    assert len(lines) == 5 + 2 + 1


def test_heartbeat(tmp_path: Path):
    assert not procs.heartbeat_fresh(tmp_path)
    procs.write_heartbeat(tmp_path)
    assert procs.heartbeat_fresh(tmp_path)
    (tmp_path / "heartbeat").write_text(str(time.time() - 16))
    assert not procs.heartbeat_fresh(tmp_path)
    (tmp_path / "heartbeat").write_text("garbage")
    assert not procs.heartbeat_fresh(tmp_path)


def test_runner_alive(tmp_path: Path):
    assert procs.runner_alive(tmp_path, os.getpid(), procs.hostname())
    assert not procs.runner_alive(tmp_path, None, None)
    assert not procs.runner_alive(tmp_path, os.getpid(), "other-host")
    procs.write_heartbeat(tmp_path)
    assert procs.runner_alive(tmp_path, os.getpid(), "other-host")


def start_marked(marker: str | None) -> subprocess.Popen:
    """Start a sleeping python whose own child sleeps too; the environment holds `marker`."""
    env = {**os.environ, **({procs.EXEC_ENV: marker} if marker else {})}
    code = "import subprocess, time; subprocess.Popen(['sleep', '60']); time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code], env=env)
    deadline = time.monotonic() + 5
    while not procs.descendants(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return proc


def test_kill_marked():
    marked = start_marked("s9.A")
    child_marker = procs.descendants(marked.pid)[0]
    other, longer = start_marked("s9.B"), start_marked("s9.AB")
    try:
        procs.kill_marked("s9.A")
        assert marked.wait(timeout=5) == -9
        deadline = time.monotonic() + 5
        while procs.pid_exists(child_marker) and not _zombie(child_marker) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not procs.pid_exists(child_marker) or _zombie(child_marker)  # the child inherited the marker
        assert other.poll() is None and longer.poll() is None  # exact match only
    finally:
        for proc in (marked, other, longer):
            procs.kill_tree(proc.pid)
            proc.wait()


def _zombie(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


def test_kill_marked_spares_current_process(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(procs.EXEC_ENV, "s9.C")  # os.environ changes do not reach /proc/self/environ
    procs.kill_marked("s9.C")  # must not raise or kill us
