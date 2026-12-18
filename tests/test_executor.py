import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from subagent_executor import executor, procs
from subagent_executor.backends.registry import BACKENDS
from subagent_executor.cli import main
from subagent_executor.executor import split_questions
from subagent_executor.lock import file_lock
from subagent_executor.records import ExecRecord, TurnHooks, TurnResult

TWO_QUESTIONS = "QUESTION\nQ: Which path?\nContext: a.py:3\nOptions: x, y\nDefault: x\n\nQ: Delete b?\nDefault: no\n"


@pytest.fixture(autouse=True)
def inline_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each turn's worker in a thread of the test process, instead of a detached process."""

    def launch(exec_id: str, folder: Path) -> int:
        threading.Thread(target=executor.run_worker, args=(exec_id,), daemon=True).start()
        return os.getpid()

    monkeypatch.setattr(executor, "_launch", launch)
    monkeypatch.setattr(executor, "WAIT_POLL", 0.01)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace the claude backend; queue replies in `.replies`, read calls from `.calls`.

    A reply is a TurnResult, or a function of the hooks that plays a turn and returns one.
    """
    calls: list[dict] = []
    replies: list = []

    def run_turn(
        record: ExecRecord, message: str, exec_dir: Path, scratch: Path, append: str, hooks: TurnHooks
    ) -> TurnResult:
        calls.append({"record": replace(record), "message": message, "scratch": scratch, "append": append})
        reply = replies.pop(0)
        return reply(hooks) if callable(reply) else reply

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


def set_running(xdg: Path, exec_id: str, pid: int, host: str | None = None) -> None:
    session, name = exec_id.split(".")
    path = xdg / session / name / "exec.json"
    data = json.loads(path.read_text()) | {"state": "running", "pid": pid, "host": host or procs.hostname()}
    path.write_text(json.dumps(data))


def mailbox(xdg: Path, exec_id: str) -> list[dict]:
    session, name = exec_id.split(".")
    path = xdg / session / name / "mailbox.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def spawned(capsys, fake, text: str = "REPORT") -> str:
    """Create a session and an executor whose first turn reported; return the executor id."""
    sid = new_session(capsys)
    fake.replies.append(done(text))
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    return f"{sid}.A"


def test_send_while_running_queues(capsys, xdg, fake):
    """Case A: a live runner on this host gets the message through the mailbox; no new turn."""
    eid = spawned(capsys, fake)
    set_running(xdg, eid, os.getpid())
    assert run(capsys, "send", eid, "hi") == ["queued into the running turn"]
    assert run(capsys, "send", eid, "--now", "go") == ["queued into the running turn"]
    assert mailbox(xdg, eid) == [{"kind": "steer", "text": "hi", "now": False}, {"kind": "steer", "text": "go", "now": True}]
    assert len(fake.calls) == 1
    assert (xdg / eid.split(".")[0] / "log.md").read_text() == ""


def test_send_checks_state_under_lock(capsys, xdg, fake):
    """Case B: the runner holds the lock, stores its result, and releases; send then starts a new turn."""
    eid = spawned(capsys, fake)
    set_running(xdg, eid, os.getpid())
    folder = xdg / eid.split(".")[0] / "A"
    held = threading.Event()

    def runner_finishes() -> None:
        with file_lock(folder / "lock"):
            held.set()
            time.sleep(0.3)
            data = json.loads((folder / "exec.json").read_text()) | {"state": "reported", "pid": None}
            (folder / "exec.json").write_text(json.dumps(data))

    t = threading.Thread(target=runner_finishes)
    t.start()
    held.wait()
    fake.replies.append(done("REPORT\nnew turn"))
    out = run(capsys, "send", eid, "hi")
    t.join()
    assert out == ["started a new turn", f"{eid} reported turn 2", "REPORT", "new turn"]


def test_steer_drained_at_end_of_turn(capsys, xdg, fake):
    """A steer queued during the turn comes back from finish; the turn ends only with an empty mailbox."""
    sid = new_session(capsys)
    eid = f"{sid}.A"
    seen: list = []

    def turn(hooks: TurnHooks) -> TurnResult:
        main(["send", eid, "also X"])  # the spawn process itself is the live runner
        seen.append(hooks.finish(done("REPORT first")))
        seen.append(hooks.finish(done("REPORT\nwith X")))
        return done("REPORT\nwith X")

    fake.replies.append(turn)
    out = run(capsys, "spawn", eid, "--model", "m", "x")
    assert seen == [[{"kind": "steer", "text": "also X", "now": False}], []]
    assert out == ["queued into the running turn", f"{eid} reported turn 1", "REPORT", "with X"]
    assert mailbox(xdg, eid) == []


def test_session_id_saved_during_turn(capsys, xdg, fake):
    """on_session writes the backend session id while the turn still runs, so a killed turn can resume."""
    sid = new_session(capsys)
    during: list[dict] = []

    def turn(hooks: TurnHooks) -> TurnResult:
        hooks.on_session("sess-early")
        during.append(record(xdg, f"{sid}.A"))
        return TurnResult("error", "runner error: boom", None)  # the backend fails before finish

    fake.replies.append(turn)
    out = run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    assert (during[0]["state"], during[0]["backend_session_id"]) == ("running", "sess-early")
    assert out == [f"{sid}.A error turn 1", "runner error: boom"]
    assert record(xdg, f"{sid}.A")["backend_session_id"] == "sess-early"


def test_send_after_crashed_runner(capsys, xdg, fake):
    eid = spawned(capsys, fake)
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    set_running(xdg, eid, int(dead.stdout))
    (xdg / eid.split(".")[0] / "A" / "mailbox.jsonl").write_text('{"kind": "steer", "text": "stale", "now": false}\n')
    assert run(capsys, "status", eid.split(".")[0])[0].split("\t")[1] == "error"
    fake.replies.append(done("REPORT\nresumed"))
    out = run(capsys, "send", eid, "go on")
    assert out[:2] == ["started a new turn", f"{eid} reported turn 2"]
    assert mailbox(xdg, eid) == []


def test_runner_on_other_host_needs_heartbeat(capsys, xdg, fake):
    eid = spawned(capsys, fake)
    sid = eid.split(".")[0]
    set_running(xdg, eid, os.getpid(), host="some-other-host")
    (xdg / sid / "A" / "heartbeat").unlink()
    assert run(capsys, "status", sid)[0].split("\t")[1] == "error"  # no heartbeat
    procs.write_heartbeat(xdg / sid / "A")
    assert run(capsys, "status", sid)[0].split("\t")[1] == "running"
    assert run(capsys, "send", eid, "steer")[0] == "queued into the running turn"
    (xdg / sid / "A" / "heartbeat").write_text(str(time.time() - 16))
    assert run(capsys, "status", sid)[0].split("\t")[1] == "error"
    fake.replies.append(done("REPORT"))
    assert run(capsys, "send", eid, "go on")[0] == "started a new turn"


def test_send_kills_marked_after_dead_runner(capsys, xdg, fake, monkeypatch):
    eid = spawned(capsys, fake)
    killed: list[str] = []
    monkeypatch.setattr(procs, "kill_marked", killed.append)
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    set_running(xdg, eid, int(dead.stdout))
    fake.replies.extend([done("REPORT"), done("REPORT")])
    run(capsys, "send", eid, "go on")
    assert killed == [eid]
    run(capsys, "send", eid, "again")  # the previous state was reported, not running
    assert killed == [eid]


def test_allow(capsys, xdg, fake):
    eid = spawned(capsys, fake)
    out = run(capsys, "allow", eid, "Bash(git push:*)")
    assert out == [f"granted Bash(git push:*) to {eid}; applies from its next turn"]
    run(capsys, "allow", eid, "Bash(git push:*)")
    run(capsys, "allow", eid, "WebFetch")
    sid, name = eid.split(".")
    assert json.loads((xdg / sid / name / "allow.json").read_text()) == ["Bash(git push:*)", "WebFetch"]


def test_allow_unknown_executor(capsys):
    sid = new_session(capsys)
    with pytest.raises(SystemExit):
        main(["allow", f"{sid}.Z", "Read"])
    assert "unknown executor" in capsys.readouterr().err


def test_spawn_agent_stored(capsys, xdg, fake):
    sid = new_session(capsys)
    fake.replies.append(done("REPORT"))
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "--agent", "Explore", "x")
    assert record(xdg, f"{sid}.A")["agent"] == "Explore"
    assert fake.calls[0]["record"].agent == "Explore"


def test_spawn_unknown_agent(capsys, xdg, fake):
    sid = new_session(capsys)
    with pytest.raises(SystemExit) as e:
        main(["spawn", f"{sid}.A", "--model", "m", "--agent", "nope", "x"])
    assert e.value.code == 1
    assert "unknown agent: nope" in capsys.readouterr().err
    assert not (xdg / sid / "A").exists()


def test_stop_when_idle(capsys, xdg, fake):
    eid = spawned(capsys, fake)
    assert run(capsys, "stop", eid) == [f"{eid} reported turn 1"]
    assert mailbox(xdg, eid) == []


def test_stop_honored_by_runner(capsys, xdg, fake):
    """stop writes a stop entry; the runner takes it and ends the turn as STOPPED; both calls print it."""
    sid = new_session(capsys)
    eid = f"{sid}.A"
    stopper = threading.Thread(target=main, args=(["stop", eid],))
    taken: list = []

    def turn(hooks: TurnHooks) -> TurnResult:
        stopper.start()
        deadline = time.monotonic() + 3
        while not taken and time.monotonic() < deadline:
            taken.extend(hooks.take_mail())
            time.sleep(0.05)
        result = TurnResult("stopped", "STOPPED", "sess-1")
        hooks.finish(result)
        return result

    fake.replies.append(turn)
    main(["spawn", eid, "--model", "m", "x"])
    stopper.join()
    assert taken == [{"kind": "stop"}]
    out = capsys.readouterr().out.splitlines()  # two threads print, so the lines may interleave
    assert sorted(out) == sorted([f"{eid} stopped turn 1", "STOPPED"] * 2)
    assert record(xdg, eid)["state"] == "stopped"


def test_stop_entry_wins_at_finish(capsys, xdg, fake):
    """At the end of a turn, a stop entry drops the waiting steers and the result is stored."""
    sid = new_session(capsys)
    eid = f"{sid}.A"
    folder = xdg / sid / "A"
    seen: list = []

    def turn(hooks: TurnHooks) -> TurnResult:
        (folder / "mailbox.jsonl").write_text('{"kind": "steer", "text": "s", "now": false}\n{"kind": "stop"}\n')
        seen.append(hooks.finish(done("REPORT\nfinished")))
        return done("REPORT\nfinished")

    fake.replies.append(turn)
    out = run(capsys, "spawn", eid, "--model", "m", "x")
    assert seen == [[]]
    assert out == [f"{eid} reported turn 1", "REPORT", "finished", "", "Dropped messages:", "- s"]
    assert mailbox(xdg, eid) == []


def test_stop_kill_fallback(capsys, xdg, fake, monkeypatch):
    """A runner that ignores the mailbox is killed with its children after STOP_WAIT."""
    eid = spawned(capsys, fake)
    code = "import subprocess, time; subprocess.Popen(['sleep', '60']); time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code])
    deadline = time.monotonic() + 5
    while not procs.descendants(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    child = procs.descendants(proc.pid)[0]
    set_running(xdg, eid, proc.pid)
    (xdg / eid.split(".")[0] / "A" / "mailbox.jsonl").write_text('{"kind": "steer", "text": "queued", "now": false}\n')
    monkeypatch.setattr(executor, "STOP_WAIT", 0.3)
    marked: list[str] = []
    monkeypatch.setattr(procs, "kill_marked", marked.append)
    assert run(capsys, "stop", eid) == [f"{eid} stopped turn 2", "STOPPED", "", "Dropped messages:", "- queued"]
    assert marked == [eid]
    assert proc.wait(timeout=5) == -9
    assert not _alive(child)
    r = record(xdg, eid)
    assert (r["state"], r["pid"], r["host"]) == ("stopped", None, None)
    fake.replies.append(done("REPORT\nback"))
    assert run(capsys, "send", eid, "continue")[:2] == ["started a new turn", f"{eid} reported turn 3"]


def _alive(pid: int) -> bool:
    """True when the process exists and is not a zombie."""
    for _ in range(50):
        stat = Path(f"/proc/{pid}/stat")
        if not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return False
        time.sleep(0.05)
    return True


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


def dead_pid() -> int:
    out = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    return int(out.stdout)


def test_heartbeat_written_before_turn(capsys, xdg, fake):
    """spawn and send write the heartbeat (atomically) before the runner starts, so another host sees a live runner."""
    sid = new_session(capsys)
    folder = xdg / sid / "A"
    fresh: list[bool] = []

    def turn(hooks: TurnHooks) -> TurnResult:
        fresh.append(procs.heartbeat_fresh(folder))
        return done("REPORT")

    fake.replies += [turn, turn]
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    (folder / "heartbeat").unlink()
    run(capsys, "send", f"{sid}.A", "more")
    assert fresh == [True, True]
    assert not (folder / "heartbeat.tmp").exists()


def test_send_waits_while_old_turn_closes(capsys, xdg, fake):
    """Case B: the old turn holds the lock from finish through the client close; send starts only after that."""
    sid = new_session(capsys)
    eid = f"{sid}.A"
    events: list[str] = []
    sender = threading.Thread(target=main, args=(["send", eid, "next"],))

    def old_turn(hooks: TurnHooks) -> TurnResult:
        assert hooks.finish(done("REPORT\nold")) == []
        sender.start()
        time.sleep(0.3)  # the client closes; the old CLI still runs
        events.append("closed")
        return done("REPORT\nold")

    def new_turn(hooks: TurnHooks) -> TurnResult:
        events.append("new turn")
        return done("REPORT\nnew")

    fake.replies += [old_turn, new_turn]
    main(["spawn", eid, "--model", "m", "x"])
    sender.join()
    assert events == ["closed", "new turn"]
    assert fake.calls[1]["record"].turns == 1
    assert "started a new turn" in capsys.readouterr().out


def test_poller_error_stores_error(capsys, xdg, monkeypatch):
    """The real runner with a client that never answers: a take_mail failure ends the turn; the state is not running."""
    from subagent_executor.backends.claude import runner
    from tests.test_runner import SDK

    monkeypatch.setattr(runner, "ClaudeSDKClient", SDK)
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(SDK, "answer", False)

    def broken(self: executor._Turn) -> list:
        raise OSError("disk gone")

    monkeypatch.setattr(executor._Turn, "take_mail", broken)
    sid = new_session(capsys)
    out = run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    assert out == [f"{sid}.A error turn 1", "runner error: disk gone"]
    assert record(xdg, f"{sid}.A")["state"] == "error"


def test_queued_steer_listed_after_runner_error(capsys, xdg, fake):
    """A steer that send reported as queued, then dropped by a forced finish, appears in the ERROR text."""
    sid = new_session(capsys)
    eid = f"{sid}.A"

    def turn(hooks: TurnHooks) -> TurnResult:
        main(["send", eid, "also X"])
        return TurnResult("error", "runner error: boom", None)

    fake.replies.append(turn)
    out = run(capsys, "spawn", eid, "--model", "m", "x")
    assert out == ["queued into the running turn", f"{eid} error turn 1", "runner error: boom", "", "Dropped messages:", "- also X"]


def test_steer_after_stop_dropped(capsys, xdg, fake):
    """take_mail passes the stop but not a steer after it; the stopped result lists that steer."""
    sid = new_session(capsys)
    folder = xdg / sid / "A"
    taken: list = []

    def turn(hooks: TurnHooks) -> TurnResult:
        (folder / "mailbox.jsonl").write_text('{"kind": "stop"}\n{"kind": "steer", "text": "a", "now": false}\n')
        taken.extend(hooks.take_mail())
        (folder / "mailbox.jsonl").write_text('{"kind": "steer", "text": "b", "now": true}\n')
        taken.extend(hooks.take_mail())
        assert hooks.finish(done("REPORT\nfirst")) == []  # an earlier stop makes the result final
        return done("REPORT\nfirst")

    fake.replies.append(turn)
    out = run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    assert taken == [{"kind": "stop"}]
    assert out == [f"{sid}.A reported turn 1", "REPORT", "first", "", "Dropped messages:", "- a", "- b"]


def test_stop_runner_on_other_host(capsys, xdg, fake, monkeypatch):
    """A live runner on another host cannot be killed from here: stop says so, exits 1, and leaves the state."""
    eid = spawned(capsys, fake)
    set_running(xdg, eid, 12345, host="other-host")
    procs.write_heartbeat(xdg / eid.split(".")[0] / "A")
    monkeypatch.setattr(executor, "STOP_WAIT", 0.2)
    marked: list[str] = []
    monkeypatch.setattr(procs, "kill_marked", marked.append)
    with pytest.raises(SystemExit) as e:
        main(["stop", eid])
    assert e.value.code == 1
    assert capsys.readouterr().err == "subex: the runner on host other-host could not be stopped from here\n"
    assert record(xdg, eid)["state"] == "running" and marked == []


def test_stop_spares_newer_runner(capsys, xdg, fake, monkeypatch):
    """The runner that stop saw finishes, and a newer turn starts during the wait: stop must not kill it."""
    eid = spawned(capsys, fake)
    old, new = (subprocess.Popen(["sleep", "30"]) for _ in range(2))
    set_running(xdg, eid, old.pid)
    monkeypatch.setattr(executor, "STOP_WAIT", 0.5)
    marked: list[str] = []
    monkeypatch.setattr(procs, "kill_marked", marked.append)

    def newer_turn() -> None:
        time.sleep(0.1)
        set_running(xdg, eid, new.pid)

    t = threading.Thread(target=newer_turn)
    t.start()
    try:
        assert run(capsys, "stop", eid) == [f"{eid} running turn 1"]
        t.join()
        assert new.poll() is None and old.poll() is None and marked == []
        assert record(xdg, eid)["pid"] == new.pid
    finally:
        old.kill()
        new.kill()


def test_stop_crashed_runner(capsys, xdg, fake, monkeypatch):
    """stop on a dead runner: kill its marked CLI, store error, print the header and the crash text."""
    eid = spawned(capsys, fake)
    set_running(xdg, eid, dead_pid())
    (xdg / eid.split(".")[0] / "A" / "mailbox.jsonl").write_text('{"kind": "steer", "text": "lost", "now": false}\n')
    marked: list[str] = []
    monkeypatch.setattr(procs, "kill_marked", marked.append)
    out = run(capsys, "stop", eid)
    assert out == [f"{eid} error turn 2", executor.CRASHED, "", "Dropped messages:", "- lost"]
    assert marked == [eid]
    r = record(xdg, eid)
    assert (r["state"], r["pid"]) == ("error", None)
    assert mailbox(xdg, eid) == []


def test_bad_exec_id(capsys):
    with pytest.raises(SystemExit) as e:
        main(["send", "nodot", "hi"])
    assert e.value.code == 1
    assert capsys.readouterr().err.startswith("subex: bad executor id: nodot")


def test_wait_running_turn(capsys, xdg, fake):
    """A turn started by another call (its spawn died) is awaited; wait prints the same output."""
    eid = spawned(capsys, fake)
    folder = xdg / eid.split(".")[0] / "A"
    release = threading.Event()
    fake.replies.append(lambda hooks: release.wait(5) and done("REPORT\nlate"))
    with file_lock(folder / "lock"):
        rec = executor.state.read_exec(folder)
        rec.state = "running"
        executor._start_turn(eid, folder, rec, "again")
    threading.Timer(0.2, release.set).start()
    assert run(capsys, "wait", eid) == [f"{eid} reported turn 2", "REPORT", "late"]


def test_wait_idle_prints_last_result(capsys, xdg, fake):
    eid = spawned(capsys, fake, "REPORT\nfirst")
    assert run(capsys, "wait", eid) == [f"{eid} reported turn 1", "REPORT", "first"]


def test_wait_without_result(capsys, xdg, fake):
    sid = new_session(capsys)
    folder = xdg / sid / "A"
    folder.mkdir()
    executor.state.write_exec(folder, ExecRecord("claude", "m", 5, "/", state="reported"))
    with pytest.raises(SystemExit) as e:
        main(["wait", f"{sid}.A"])
    assert e.value.code == 1
    assert "no result yet" in capsys.readouterr().err


def test_detach_survives_ignored_sigchld_and_closes_fds(tmp_path: Path):
    """With SIGCHLD ignored the wait on the middle child fails; the pid must still come back. Inherited fds are closed."""
    leaked = os.open(os.devnull, os.O_RDONLY)
    os.set_inheritable(leaked, True)
    log = tmp_path / "out.log"
    code = f"import os, sys; print(os.environ['PYTHONPATH']); print(os.path.exists('/proc/self/fd/{leaked}'))"
    old = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        pid = procs.detach([sys.executable, "-c", code], tmp_path, log, {**os.environ, "PYTHONPATH": "x"})
    finally:
        signal.signal(signal.SIGCHLD, old)
        os.close(leaked)
    deadline = time.monotonic() + 10
    while log.read_text().count("\n") < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid > 0
    assert log.read_text().splitlines() == ["x", "False"]


def test_conclude_writes_result_before_exec_json(capsys, xdg, fake, monkeypatch: pytest.MonkeyPatch):
    """A worker that dies on the exec.json write leaves the result file behind."""
    sid = new_session(capsys)
    fake.replies.append(TurnResult("done", "first", "sess-1"))
    run(capsys, "spawn", f"{sid}.A", "--model", "m", "x")
    folder = xdg / sid / "A"

    def die(*args) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(executor.state, "write_exec", die)
    with pytest.raises(KeyboardInterrupt):
        executor._conclude(f"{sid}.A", folder, executor.state.read_exec(folder), TurnResult("done", "second", None), [])
    assert "second" in (folder / "results" / "2.txt").read_text()
