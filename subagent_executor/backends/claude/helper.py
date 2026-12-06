"""Command `subagent-executor-claude-helper`: run the helper agent through `claude -p`.

Stdlib only: it must work when the rest of subagent_executor is broken.
Assumption: an editable install, so the design doc sits next to the package.
"""
import argparse
import json
import os
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

AGENT_NAME = "subagent-executor-claude-helper"
PACKAGE_DIR = Path(__file__).resolve().parents[2]
AGENT_FILE = Path(__file__).resolve().parent / "agents" / "helper.md"


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split an agent file into simple `key: value` frontmatter and the body."""
    _, head, body = text.split("---\n", 2)
    meta = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
    return meta, body.strip()


def state_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "subagent-executor"


def sdk_dir() -> Path | None:
    spec = find_spec("claude_agent_sdk")
    return Path(spec.origin).parent if spec and spec.origin else None


def placeholders() -> dict[str, str]:
    return {
        "design_doc": str(PACKAGE_DIR.parent / "docs" / "design.md"),
        "source_dir": str(PACKAGE_DIR),
        "state_root": str(state_root()),
        "config_dir": str(Path.home() / ".config" / "subagent-executor"),
        "sdk_dir": str(sdk_dir() or "(claude_agent_sdk not found)"),
    }


def fill(body: str, values: dict[str, str]) -> str:
    """Replace each `{name}` placeholder; other braces stay untouched."""
    for key, value in values.items():
        body = body.replace("{" + key + "}", value)
    return body


def agents_json() -> str:
    meta, body = split_frontmatter(AGENT_FILE.read_text())
    agent = {"description": meta["description"], "prompt": fill(body, placeholders())}
    return json.dumps({meta["name"]: agent})


def build_command(problem: str, resume: str | None) -> list[str]:
    cmd = [
        "claude", "-p", "--permission-mode", "auto",
        "--agents", agents_json(), "--agent", AGENT_NAME,
        "--add-dir", str(PACKAGE_DIR), "--add-dir", str(state_root()),
        "--output-format", "json",
    ]
    if resume:
        cmd += ["--resume", resume]
    return cmd + [problem]


def format_output(raw: str) -> str:
    data = json.loads(raw)
    return f"{AGENT_NAME} session {data['session_id']}\n{data['result']}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=AGENT_NAME, description=__doc__)
    parser.add_argument("--resume", metavar="ID", help="continue a helper session")
    parser.add_argument("problem")
    args = parser.parse_args(argv)
    proc = subprocess.run(build_command(args.problem, args.resume), capture_output=True, text=True)
    if proc.returncode:
        print(proc.stderr or proc.stdout, file=sys.stderr)
        return proc.returncode
    print(format_output(proc.stdout))
    return 0


if __name__ == "__main__":
    sys.exit(main())
