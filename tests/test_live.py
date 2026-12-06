"""Live test against the real Claude backend; run with SUBEX_LIVE=1."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("SUBEX_LIVE") != "1", reason="set SUBEX_LIVE=1")

BRIEF = (
    "Your task: write one color name into the file color.txt in the current folder, then report. "
    "Before you do anything else, ask the orchestrator which color to use, as a QUESTION with one Q: line."
)


def subex(cwd: Path, *args: str) -> list[str]:
    """Run the CLI in a new process, so each turn runs in its own runner."""
    cmd = [sys.executable, "-c", "from subagent_executor.cli import main; main()", *args]
    out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True, timeout=600)
    return out.stdout.splitlines()


def test_question_answer_resume(tmp_path: Path, xdg: Path):
    work = tmp_path / "work"
    work.mkdir()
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
