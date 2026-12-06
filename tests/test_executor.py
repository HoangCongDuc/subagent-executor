import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from subagent_executor.backends import BACKENDS
from subagent_executor.cli import main
from subagent_executor.executor import split_questions
from subagent_executor.records import ExecRecord, TurnResult

TWO_QUESTIONS = "QUESTION\nQ: Which path?\nContext: a.py:3\nOptions: x, y\nDefault: x\n\nQ: Delete b?\nDefault: no\n"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace the claude backend; queue replies in `.replies`, read calls from `.calls`."""
    calls: list[dict] = []
    replies: list[TurnResult] = []

    def run_turn(record: ExecRecord, message: str, exec_dir: Path, scratch: Path, append: str) -> TurnResult:
        calls.append({"record": replace(record), "message": message, "scratch": scratch, "append": append})
        return replies.pop(0)

    monkeypatch.setitem(BACKENDS, "claude", run_turn)
    return SimpleNamespace(calls=calls, replies=replies)


def done(text: str, sid: str = "sess-1") -> TurnResult:
    return TurnResult("done", text, sid)


def run(capsys: pytest.CaptureFixture, *args: str) -> list[str]:
    main(list(args))
    return capsys.readouterr().out.splitlines()


def new_session(capsys: pytest.CaptureFixture, *args: str) -> str:
    return run(capsys, "init", *args)[0]


def record(xdg: Path, exec_id: str) -> dict:
    session, name = exec_id.split(".")
    return json.loads((xdg / session / name / "exec.json").read_text())


def test_spawn_reported(capsys, xdg, fake):
    sid = new_session(capsys)
    fake.replies.append(done("REPORT\nall good"))
    out = run(capsys, "spawn", f"{sid}.A", "--model", "haiku", "do it")
    assert out == [f"{sid}.A reported turn 1", "REPORT", "all good"]
    r = record(xdg, f"{sid}.A")
    assert (r["state"], r["turns"], r["pid"], r["backend_session_id"]) == ("reported", 1, None, "sess-1")
    assert (r["model"], r["max_turns"], r["cwd"], r["backend"]) == ("haiku", 200, str(Path.cwd()), "claude")
    call = fake.calls[0]
    assert call["record"].state == "running" and call["message"] == "do it"
    assert call["scratch"] == xdg / sid / "scratch" / "A" and call["scratch"].is_dir()
    assert str(xdg / sid / "log.md") in call["append"] and str(call["scratch"]) in call["append"]
    assert "{log_path}" not in call["append"] and "under about 30 lines" in call["append"]


def test_spawn_max_turns_and_session_scratch(capsys, xdg, fake, tmp_path):
    sid = new_session(capsys, "--scratch", str(tmp_path / "sc"))
    fake.replies.append(done("REPORT"))
    run(capsys, "spawn", f"{sid}.B", "--model", "m", "--max-turns", "5", "x")
    assert fake.calls[0]["record"].max_turns == 5
    assert fake.calls[0]["scratch"] == tmp_path / "sc" / "B"


def test_spawn_requires_model(capsys):
    with pytest.raises(SystemExit) as e:
        main(["spawn", "sabc.A", "brief"])
    assert e.value.code == 2
    assert "--model" in capsys.readouterr().err


def test_spawn_existing_executor(capsys, fake):
    sid = new_session(capsys)
    fake.replies.append(done("REPORT"))
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    with pytest.raises(SystemExit) as e:
        main(["spawn", f"{sid}.A", "--model", "m", "x"])
    assert e.value.code == 1
    assert "executor exists" in capsys.readouterr().err


def test_question_then_answer_logs_each_question(capsys, xdg, fake):
    sid = new_session(capsys)
    run(capsys, "note", sid, "a fact")
    fake.replies += [done(TWO_QUESTIONS), done("REPORT\nused x", "sess-1")]
    out = run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    assert out[0] == f"{sid}.A asking turn 1"
    assert record(xdg, f"{sid}.A")["pending_questions"] == split_questions(TWO_QUESTIONS)

    out = run(capsys, "send", f"{sid}.A", "use your default")
    assert out == ["started a new turn; logged Q1, Q2", f"{sid}.A reported turn 2", "REPORT", "used x"]
    assert fake.calls[1]["record"].backend_session_id == "sess-1"
    assert record(xdg, f"{sid}.A")["pending_questions"] == []
    log = (xdg / sid / "log.md").read_text()
    assert log == (
        "## N1 (note)\n\na fact\n\n"
        f"## Q1 ({sid}.A)\n\nQ: Which path?\nContext: a.py:3\nOptions: x, y\nDefault: x\n\nAnswer: use your default\n\n"
        f"## Q2 ({sid}.A)\n\nQ: Delete b?\nDefault: no\n\nAnswer: use your default\n\n"
    )


def test_send_from_reported_logs_nothing(capsys, xdg, fake):
    sid = new_session(capsys)
    fake.replies += [done("REPORT"), done("REPORT\nagain")]
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    out = run(capsys, "send", f"{sid}.A", "follow up")
    assert out[:2] == ["started a new turn", f"{sid}.A reported turn 2"]
    assert (xdg / sid / "log.md").read_text() == ""


def test_error_result(capsys, xdg, fake):
    sid = new_session(capsys)
    fake.replies.append(TurnResult("error", "error_max_turns: limit", "sess-1"))
    out = run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    assert out == [f"{sid}.A error turn 1", "error_max_turns: limit"]
    assert record(xdg, f"{sid}.A")["state"] == "error"


def set_running(xdg: Path, exec_id: str, pid: int) -> None:
    session, name = exec_id.split(".")
    path = xdg / session / name / "exec.json"
    data = json.loads(path.read_text()) | {"state": "running", "pid": pid}
    path.write_text(json.dumps(data))


def test_send_while_running(capsys, xdg, fake):
    sid = new_session(capsys)
    fake.replies.append(done("REPORT"))
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    set_running(xdg, f"{sid}.A", 1)  # pid 1 always exists
    with pytest.raises(SystemExit) as e:
        main(["send", f"{sid}.A", "hi"])
    assert e.value.code == 1
    assert "turn running" in capsys.readouterr().err
    assert len(fake.calls) == 1


def test_send_after_crashed_runner(capsys, xdg, fake):
    sid = new_session(capsys)
    fake.replies += [done("REPORT"), done("REPORT\nresumed")]
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    set_running(xdg, f"{sid}.A", int(dead.stdout))
    assert run(capsys, "status", sid)[0].split("\t")[1] == "error"
    out = run(capsys, "send", f"{sid}.A", "go on")
    assert out[:2] == ["started a new turn", f"{sid}.A reported turn 2"]


def test_send_unknown_executor(capsys):
    sid = new_session(capsys)
    with pytest.raises(SystemExit) as e:
        main(["send", f"{sid}.Z", "hi"])
    assert e.value.code == 1
    assert "unknown executor" in capsys.readouterr().err


def test_status(capsys, fake):
    sid = new_session(capsys)
    fake.replies += [done("REPORT"), done("QUESTION what?")]
    run(capsys, "spawn", f"{sid}.A", "--model", "haiku", "x")
    run(capsys, "spawn", f"{sid}.B", "--model", "sonnet", "y")
    lines = [ln.split("\t") for ln in run(capsys, "status", sid)]
    assert [ln[:4] for ln in lines] == [[f"{sid}.A", "reported", "1", "haiku"], [f"{sid}.B", "asking", "1", "sonnet"]]


def test_split_questions():
    assert split_questions(TWO_QUESTIONS) == [
        "Q: Which path?\nContext: a.py:3\nOptions: x, y\nDefault: x",
        "Q: Delete b?\nDefault: no",
    ]
    assert split_questions("QUESTION\nwhich one?\n") == ["QUESTION\nwhich one?"]


def test_question_word_variants(capsys, fake):
    sid = new_session(capsys)
    fake.replies += [done("**QUESTION**\nQ: a?"), done("Questions are fun")]
    assert run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")[0].endswith("asking turn 1")
    assert run(capsys, "spawn", f"{sid}.B", "--model", "m", "x")[0].endswith("reported turn 1")


def test_user_executor_md_replaces_default(capsys, xdg, fake, tmp_path):
    (tmp_path / "config" / "subagent-executor").mkdir(parents=True)
    (tmp_path / "config" / "subagent-executor" / "executor.md").write_text("MY RULES\n")
    sid = new_session(capsys)
    fake.replies.append(done("REPORT"))
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    append = fake.calls[0]["append"]
    assert append.endswith("MY RULES\n") and "under about 30 lines" not in append


def test_log(capsys, xdg, fake):
    sid = new_session(capsys)
    fake.replies.append(done("REPORT"))
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    entries = [
        {"_type": "Prompt", "content": "do\nit"},
        {"_type": "SystemMessage", "subtype": "init", "data": {}},
        {"_type": "AssistantMessage", "content": [
            {"_type": "TextBlock", "text": "hello"},
            {"_type": "ToolUseBlock", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
        ]},
        {"_type": "UserMessage", "content": [{"_type": "ToolResultBlock", "tool_use_id": "t1", "content": "a.py"}]},
        {"_type": "ResultMessage", "subtype": "success", "result": "REPORT ok"},
    ]
    (xdg / sid / "A" / "transcript.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))
    assert run(capsys, "log", f"{sid}.A") == [
        "prompt: do it",
        "system: init",
        "assistant: hello",
        'tool Bash: {"command": "ls"}',
        "tool result: a.py",
        "result success: REPORT ok",
    ]
