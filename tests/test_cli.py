import argparse
import json
import re
from pathlib import Path

import pytest

from subagent_executor.cli import main, parse_duration


def init(capsys, *args: str) -> str:
    main(["init", *args])
    return capsys.readouterr().out.strip()


def test_init(capsys, xdg, tmp_path):
    sid = init(capsys, "--scratch", str(tmp_path / "sc"))
    assert re.fullmatch(r"s[0-9a-f]{3}", sid)
    record = json.loads((xdg / sid / "session.json").read_text())
    assert record["id"] == sid
    assert record["scratch"] == str(tmp_path / "sc")
    assert record["cwd"] == str(Path.cwd())
    assert (xdg / sid / "log.md").read_text() == ""


def test_init_without_scratch(capsys, xdg):
    sid = init(capsys)
    assert json.loads((xdg / sid / "session.json").read_text())["scratch"] is None


def test_init_retries_on_collision(capsys, xdg, monkeypatch):
    first = init(capsys)
    picks = iter([first[1:] + "0", "abcd"])
    monkeypatch.setattr("secrets.token_hex", lambda n: next(picks))
    assert init(capsys) == "sabc"


def test_sessions_newest_first(capsys):
    a, b = init(capsys), init(capsys)
    main(["sessions"])
    lines = capsys.readouterr().out.splitlines()
    assert [ln.split("\t")[0] for ln in lines] == [b, a]
    assert lines[0].split("\t")[2:] == [str(Path.cwd()), "-"]


def test_note_numbering(capsys, xdg):
    sid = init(capsys)
    ids = []
    for text in ("one", "two"):
        main(["note", sid, text])
        ids.append(capsys.readouterr().out.strip())
    assert ids == ["N1", "N2"]
    assert (xdg / sid / "log.md").read_text() == "## N1 (note)\n\none\n\n## N2 (note)\n\ntwo\n\n"


def test_unknown_session(capsys):
    with pytest.raises(SystemExit) as e:
        main(["note", "sffff", "x"])
    assert e.value.code == 1
    assert "unknown session" in capsys.readouterr().err


@pytest.mark.parametrize("text, ms", [("45s", 45_000), ("90m", 5_400_000), ("13h", 46_800_000), ("2d", 172_800_000)])
def test_parse_duration(text, ms):
    assert parse_duration(text) == ms


@pytest.mark.parametrize("text", ["", "90", "0m", "-1h", "1.5h", "2w", "h", "12d"])
def test_parse_duration_rejects(text):
    with pytest.raises(argparse.ArgumentTypeError):
        parse_duration(text)
