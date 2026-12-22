import json
import os
import subprocess
from pathlib import Path

import pytest

from subagent_executor.backends.claude import helper


def test_fill_replaces_placeholders_only() -> None:
    assert helper.fill("a {x} b {y} {z}", {"x": "1", "y": "2"}) == "a 1 b 2 {z}"


def test_agents_json_has_name_description_prompt_no_model() -> None:
    agents = json.loads(helper.agents_json())
    assert list(agents) == [helper.AGENT_NAME]
    agent = agents[helper.AGENT_NAME]
    assert set(agent) == {"description", "prompt"}
    assert "{design_doc}" not in agent["prompt"]
    assert str(helper.PACKAGE_DIR) in agent["prompt"]
    assert "https://code.claude.com/docs/en/agent-sdk/python" in agent["prompt"]


def test_design_doc_exists() -> None:
    assert helper.design_doc().is_file()


def test_state_root_uses_xdg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", "/x")
    assert helper.state_root() == Path("/x/subagent-executor")


def test_command_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", "/x")
    cmd = helper.build_command("why?", "abc")
    assert cmd[:4] == [helper.claude_path(), "-p", "--permission-mode", "auto"]
    assert "--model" not in cmd
    assert cmd[cmd.index("--agent") + 1] == helper.AGENT_NAME
    assert cmd[cmd.index("--resume") + 1] == "abc"
    assert cmd.count("--add-dir") == 2 and "/x/subagent-executor" in cmd
    assert cmd[-1] == "why?"
    assert "--resume" not in helper.build_command("why?", None)


def test_claude_path_prefers_bundled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(helper, "sdk_dir", lambda: None)
    assert helper.claude_path() == "claude"
    monkeypatch.setattr(helper, "sdk_dir", lambda: tmp_path)
    assert helper.claude_path() == "claude"
    bundled = tmp_path / "_bundled" / "claude"
    bundled.parent.mkdir()
    bundled.touch()
    assert helper.claude_path() == str(bundled)


def test_main_prints_header(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        out = json.dumps({"session_id": "sid1", "result": "the answer"})
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert helper.main(["problem"]) == 0
    assert capsys.readouterr().out == f"{helper.AGENT_NAME} session sid1\nthe answer\n"
    assert seen[0][-1] == "problem"


@pytest.mark.skipif(os.environ.get("SUBEX_LIVE") != "1", reason="live test")
def test_live_helper(capsys: pytest.CaptureFixture[str]) -> None:
    helper.main(["Which file implements subex stop? Answer in one line."])
    first = capsys.readouterr().out.splitlines()[0]
    assert first.startswith(f"{helper.AGENT_NAME} session ") and len(first.split()) == 3
