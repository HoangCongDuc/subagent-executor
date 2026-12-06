import json
from pathlib import Path

from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock

from subagent_executor.backends.claude import runner
from subagent_executor.records import ExecRecord


def result(subtype: str = "success", is_error: bool = False, text: str | None = "REPORT ok", **kw) -> ResultMessage:
    return ResultMessage(subtype, 1, 1, is_error, 1, "sess-r", result=text, **kw)


def test_options(tmp_path: Path):
    rec = ExecRecord("claude", "haiku", 7, "/work", backend_session_id="sess-1")
    opts = runner.build_options(rec, tmp_path / "sc", "APPEND")
    assert opts.system_prompt == {"type": "preset", "preset": "claude_code", "append": "APPEND"}
    assert opts.setting_sources == ["project", "local"]
    assert (opts.permission_mode, opts.model, opts.max_turns, opts.cwd, opts.resume) == ("auto", "haiku", 7, "/work", "sess-1")
    assert opts.add_dirs == [tmp_path / "sc"]
    assert opts.env == {"TMPDIR": str(tmp_path / "sc")}


def test_env_with_token(tmp_path: Path):
    token = tmp_path / "config" / "subagent-executor" / "oauth_token"
    token.parent.mkdir(parents=True)
    token.write_text("tok-123\n")
    assert runner.build_env(tmp_path)["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-123"


def test_track_and_result():
    progress = runner._Progress(None)
    runner._track(SystemMessage("init", {"session_id": "sess-i"}), progress)
    runner._track(AssistantMessage([TextBlock("last words")], "m"), progress)
    assert (progress.session_id, progress.last_text) == ("sess-i", "last words")
    assert runner._turn_result(result(), progress) == runner.TurnResult("done", "REPORT ok", "sess-i")
    assert runner._turn_result(result(text=None), progress).text == "last words"


def test_error_results():
    progress = runner._Progress("sess-1")
    max_turns = runner._turn_result(result("error_max_turns", True, None, errors=["Reached max turns (3)"]), progress)
    assert (max_turns.kind, max_turns.text) == ("error", "error_max_turns: Reached max turns (3)")
    api = runner._turn_result(result("success", True, "API Error: 529"), progress)
    assert (api.kind, api.text) == ("error", "API Error: 529")


def test_jsonable_keeps_class_names():
    msg = AssistantMessage([TextBlock("hi")], "m")
    data = json.loads(json.dumps(runner._jsonable(msg), default=str))
    assert data["_type"] == "AssistantMessage"
    assert data["content"] == [{"_type": "TextBlock", "text": "hi"}]
