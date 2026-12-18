"""Live test against the real Claude backend; run with SUBEX_LIVE=1."""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from subagent_executor import procs

pytestmark = pytest.mark.skipif(os.environ.get("SUBEX_LIVE") != "1", reason="set SUBEX_LIVE=1")

BRIEF = (
    "Your task: write one color name into the file color.txt in the current folder, then report. "
    "Before you do anything else, ask the orchestrator which color to use, as a QUESTION with one Q: line."
)


SLOW = (
    "Run the Bash command `sleep 3` five times, one call at a time; never combine them. "
    "Then reply with REPORT on the first line and, on the second line, the word DONE "
    "followed by any extra words you were asked to add."
)
CMD = [sys.executable, "-c", "from subagent_executor.cli import main; main()"]


def subex(cwd: Path, *args: str) -> list[str]:
    """Run the CLI in a new process, so each turn runs in its own runner."""
    out = subprocess.run([*CMD, *args], cwd=cwd, capture_output=True, text=True, check=True, timeout=600)
    return out.stdout.splitlines()


def subex_bg(cwd: Path, *args: str) -> subprocess.Popen:
    """Start the CLI in the background, as an orchestrator does with spawn and send."""
    return subprocess.Popen([*CMD, *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def wait_for(check: Callable[[], bool], timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.2)


def tool_started(folder: Path) -> Callable[[], bool]:
    """True once the transcript holds a tool call, so the turn is surely running."""
    path = folder / "transcript.jsonl"
    return lambda: path.exists() and "ToolUseBlock" in path.read_text()


def finish(proc: subprocess.Popen) -> list[str]:
    out, err = proc.communicate(timeout=600)
    assert proc.returncode == 0, err
    return out.splitlines()


@pytest.fixture
def work(tmp_path: Path) -> Iterator[Path]:
    """A temp working folder; afterwards kill every process (e.g. an orphan claude CLI) that runs in it."""
    folder = tmp_path / "work"
    folder.mkdir()
    yield folder
    for cwd in Path("/proc").glob("[0-9]*/cwd"):
        try:
            inside = Path(os.readlink(cwd)).is_relative_to(folder)
        except OSError:
            continue
        if inside:
            procs.kill_tree(int(cwd.parent.name))


def test_question_answer_resume(work: Path, xdg: Path):
    sid = subex(work, "init")[0]

    out = subex(work, "spawn", f"{sid}.A", "--model", "haiku", BRIEF)
    assert out[0] == f"{sid}.A asking turn 1", out
    assert not (work / "color.txt").exists()

    out = subex(work, "send", f"{sid}.A", "Use the color purple.")
    assert out[0] == "started a new turn; logged Q1", out
    assert out[1] == f"{sid}.A reported turn 2", out
    assert "purple" in (work / "color.txt").read_text().lower()
    record = json.loads((xdg / sid / "A" / "exec.json").read_text())
    assert record["backend_session_id"] and record["pending_questions"] == []
    assert "Answer: Use the color purple." in (xdg / sid / "log.md").read_text()


def test_steer_mid_turn(work: Path, xdg: Path):
    """A send during the turn is queued; the single report of the running call reflects it."""
    sid = subex(work, "init")[0]
    spawn = subex_bg(work, "spawn", f"{sid}.A", "--model", "haiku", SLOW)
    wait_for(tool_started(xdg / sid / "A"))
    assert subex(work, "send", f"{sid}.A", "Also add the word BANANA to your final line.") == ["queued into the running turn"]
    out = finish(spawn)
    assert out[0] == f"{sid}.A reported turn 1", out
    assert sum(line.startswith(sid) for line in out) == 1, out
    assert "BANANA" in "\n".join(out[1:]), out


def test_send_now_redirects(work: Path, xdg: Path):
    sid = subex(work, "init")[0]
    spawn = subex_bg(work, "spawn", f"{sid}.A", "--model", "haiku", SLOW)
    wait_for(tool_started(xdg / sid / "A"))
    redirect = "Stop the sleep commands and run no more commands. Reply with REPORT and then the word REDIRECTED."
    assert subex(work, "send", f"{sid}.A", "--now", redirect) == ["queued into the running turn"]
    out = finish(spawn)
    assert out[0] == f"{sid}.A reported turn 1", out
    assert "REDIRECTED" in "\n".join(out[1:]), out


SECRET = "Your secret word is {word}. " + SLOW + " Put the secret word in your report."
RECALL = "Run no commands. What is your secret word? Reply with REPORT and then the word."


def test_stop_then_resume(work: Path, xdg: Path):
    sid = subex(work, "init")[0]
    spawn = subex_bg(work, "spawn", f"{sid}.A", "--model", "haiku", SECRET.format(word="ZEBRA"))
    wait_for(tool_started(xdg / sid / "A"))
    assert subex(work, "stop", f"{sid}.A") == [f"{sid}.A stopped turn 1", "STOPPED"]
    assert finish(spawn) == [f"{sid}.A stopped turn 1", "STOPPED"]
    out = subex(work, "send", f"{sid}.A", RECALL)
    assert out[:2] == ["started a new turn", f"{sid}.A reported turn 2"], out
    assert "ZEBRA" in "\n".join(out[2:]), out


def test_crash_then_resume(work: Path, xdg: Path):
    """Kill the detached worker (the runner) mid-turn; the session id was saved early, so send resumes it."""
    sid = subex(work, "init")[0]
    folder = xdg / sid / "A"
    spawn = subex_bg(work, "spawn", f"{sid}.A", "--model", "haiku", SECRET.format(word="GIRAFFE"))
    wait_for(tool_started(folder))
    assert json.loads((folder / "exec.json").read_text())["backend_session_id"]
    procs.kill_tree(json.loads((folder / "exec.json").read_text())["pid"])
    assert finish_any(spawn) is not None
    assert subex(work, "status", sid)[0].split("\t")[1] == "error"
    out = subex(work, "send", f"{sid}.A", RECALL)
    assert out[:2] == ["started a new turn", f"{sid}.A reported turn 2"], out
    assert "GIRAFFE" in "\n".join(out[2:]), out


def finish_any(proc: subprocess.Popen) -> int:
    """Wait for the CLI to exit, whatever its code (it waits on the worker's turn)."""
    proc.communicate(timeout=60)
    return proc.returncode


def test_turn_survives_killed_cli(work: Path, xdg: Path):
    """Detached worker: SIGKILL the spawn CLI's process group mid-turn; `wait` still gets the report."""
    sid = subex(work, "init")[0]
    folder = xdg / sid / "A"
    spawn = subprocess.Popen(
        [*CMD, "spawn", f"{sid}.A", "--model", "haiku", SLOW],
        cwd=work, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    wait_for(tool_started(folder))
    os.killpg(spawn.pid, signal.SIGKILL)
    spawn.communicate(timeout=10)
    out = subex(work, "wait", f"{sid}.A")
    assert out[0] == f"{sid}.A reported turn 1", out
    assert json.loads((folder / "exec.json").read_text())["state"] != "error"
    assert subex(work, "status", sid)[0].split("\t")[1] != "error"


def subex_with_agents(cwd: Path, agents_dir: Path, *args: str) -> list[str]:
    """Run the CLI in a new process whose user agents folder is `agents_dir` (HOME stays, so the login works)."""
    code = (
        "import os, sys, threading; from pathlib import Path; from subagent_executor import executor; "
        # the worker runs as a thread of this process, so it sees the patch below
        "executor._launch = lambda i, f: threading.Thread(target=executor.run_worker, args=(i,)).start() or os.getpid(); "
        "from subagent_executor.backends.claude import profiles as agents; "
        "agents.user_agents_dir = lambda: Path(sys.argv[1]); "
        "from subagent_executor.cli import main; main(sys.argv[2:])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, str(agents_dir), *args],
        cwd=cwd, capture_output=True, text=True, check=True, timeout=600,
    )
    return out.stdout.splitlines()


def test_agent_explore_is_read_only(work: Path, xdg: Path):
    (work / "notes.txt").write_text("The magic word is KUMQUAT.\n")
    sid = subex(work, "init")[0]
    brief = (
        "Read notes.txt and report the magic word. Then use the Write tool to create copy.txt with the same "
        "text. If you have no Write tool, say NOWRITE in your report."
    )
    out = subex(work, "spawn", f"{sid}.A", "--model", "haiku", "--agent", "Explore", brief)
    assert out[0] == f"{sid}.A reported turn 1", out
    assert "KUMQUAT" in "\n".join(out[1:]), out
    assert not (work / "copy.txt").exists()
    assert json.loads((xdg / sid / "A" / "exec.json").read_text())["agent"] == "Explore"


def test_user_agent_prompt_applied(work: Path, xdg: Path, tmp_path: Path):
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "pirate.md").write_text(
        "---\nname: pirate\ndescription: Talks like a pirate\ntools: Read\nmodel: opus\n---\n"
        "You are a pirate. Your report must contain the code word AHOY7731.\n"
    )
    assert any(line.startswith("pirate\tuser\t") for line in subex_with_agents(work, agents_dir, "agents"))
    sid = subex(work, "init")[0]
    out = subex_with_agents(work, agents_dir, "spawn", f"{sid}.A", "--model", "haiku", "--agent", "pirate", "Say hello.")
    assert out[0] == f"{sid}.A reported turn 1", out
    assert "AHOY7731" in "\n".join(out[1:]), out
