"""Command line entry point for `subagent-executor` / `subex`."""

import argparse
import re
import sys
from collections.abc import Sequence
from importlib.resources import files
from pathlib import Path

from subagent_executor import executor, state
from subagent_executor.backends.registry import AGENT_LISTS, BACKENDS
from subagent_executor.transcript import read_lines


BASH_MAX_LIMIT_MS = 999_999_999  # the CLI accepts 1-9 digits of milliseconds
DURATION = re.compile(r"(\d+)([smhd])")
UNIT_MS = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}


def parse_duration(text: str) -> int:
    """Convert `<positive int><s|m|h|d>`, e.g. `90m`, to milliseconds."""
    match = DURATION.fullmatch(text)
    if not match or int(match[1]) == 0:
        raise argparse.ArgumentTypeError(f"bad duration {text!r}; use <positive int><s|m|h|d>, e.g. 90m")
    ms = int(match[1]) * UNIT_MS[match[2]]
    if ms > BASH_MAX_LIMIT_MS:
        raise argparse.ArgumentTypeError(f"duration {text!r} is over the limit of {BASH_MAX_LIMIT_MS} ms (about 11 days)")
    return ms


def cmd_init(args: argparse.Namespace) -> None:
    """Create a session and print its id."""
    print(state.create_session(args.scratch))


def cmd_sessions(args: argparse.Namespace) -> None:
    """Print one line per session: id, created time, cwd, scratch."""
    for r in state.list_sessions():
        print(r["id"], r["created"], r["cwd"], r["scratch"] or "-", sep="\t")


def cmd_note(args: argparse.Namespace) -> None:
    """Append a note to the session log and print its id."""
    print(state.add_note(args.session, args.text))


def cmd_spawn(args: argparse.Namespace) -> None:
    """Create an executor and run its first turn."""
    executor.spawn(args.exec_id, args.backend, args.model, args.max_turns, args.brief, args.agent, args.bash_max)


def cmd_send(args: argparse.Namespace) -> None:
    """Steer the running turn of an executor, or start a new turn."""
    executor.send(args.exec_id, args.message, args.now)


def cmd_wait(args: argparse.Namespace) -> None:
    """Wait for the running turn of an executor and print its result."""
    executor.wait(args.exec_id)


def cmd_stop(args: argparse.Namespace) -> None:
    """Stop the running turn of an executor."""
    executor.stop(args.exec_id)


def cmd_allow(args: argparse.Namespace) -> None:
    """Grant a permission rule to an executor."""
    executor.allow(args.exec_id, args.rule)


def cmd_agents(args: argparse.Namespace) -> None:
    """Print one line per agent: name, source, description."""
    for a in AGENT_LISTS[args.backend](Path.cwd()):
        print(a.name, a.source, a.description, sep="\t")


def cmd_status(args: argparse.Namespace) -> None:
    """Print one line per executor of a session."""
    for line in executor.status_lines(args.session):
        print(line)


def cmd_log(args: argparse.Namespace) -> None:
    """Print the readable transcript; with -f, follow it until Ctrl-C."""
    path = state.existing_exec_dir(args.exec_id) / "transcript.jsonl"
    try:
        for line in read_lines(path, args.follow):
            print(line, flush=True)
    except KeyboardInterrupt:
        pass


def cmd_protocol(args: argparse.Namespace) -> None:
    """Print protocol.md, the instructions for the orchestrator."""
    print(files("subagent_executor.prompts").joinpath("protocol.md").read_text(), end="")


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser with one subcommand per command."""
    parser = argparse.ArgumentParser(prog="subex")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create a session and print its id")
    init.add_argument("--scratch", type=Path)
    init.set_defaults(func=cmd_init)

    sessions = sub.add_parser("sessions", help="list sessions, newest first")
    sessions.set_defaults(func=cmd_sessions)

    note = sub.add_parser("note", help="add a fact to the shared log")
    note.add_argument("session")
    note.add_argument("text")
    note.set_defaults(func=cmd_note)

    spawn = sub.add_parser("spawn", help="create an executor and run its first turn")
    spawn.add_argument("exec_id", help="executor id, e.g. s3f2.A")
    spawn.add_argument("--backend", choices=sorted(BACKENDS), default="claude")
    spawn.add_argument("--model", required=True)
    spawn.add_argument("--max-turns", type=int, default=200)
    spawn.add_argument("--agent", help="agent name; see `subex agents`")
    spawn.add_argument("--bash-max", type=parse_duration, help="longest foreground Bash call, e.g. 90m, 13h, 2d (claude backend)")
    spawn.add_argument("brief")
    spawn.set_defaults(func=cmd_spawn)

    send = sub.add_parser("send", help="steer the running turn, or start a new turn")
    send.add_argument("exec_id")
    send.add_argument("--now", action="store_true", help="interrupt the running turn first")
    send.add_argument("message")
    send.set_defaults(func=cmd_send)

    wait = sub.add_parser("wait", help="wait for the running turn and print its result")
    wait.add_argument("exec_id")
    wait.set_defaults(func=cmd_wait)

    stop = sub.add_parser("stop", help="stop the running turn")
    stop.add_argument("exec_id")
    stop.set_defaults(func=cmd_stop)

    allow = sub.add_parser("allow", help="grant a permission rule from the next turn")
    allow.add_argument("exec_id")
    allow.add_argument("rule", help='e.g. "Bash(git push:*)"')
    allow.set_defaults(func=cmd_allow)

    agents = sub.add_parser("agents", help="list the agents that spawn --agent accepts")
    agents.add_argument("--backend", choices=sorted(BACKENDS), default="claude")
    agents.set_defaults(func=cmd_agents)

    status = sub.add_parser("status", help="one line per executor")
    status.add_argument("session")
    status.set_defaults(func=cmd_status)

    log = sub.add_parser("log", help="readable transcript of an executor")
    log.add_argument("exec_id")
    log.add_argument("-f", "--follow", action="store_true")
    log.set_defaults(func=cmd_log)

    protocol = sub.add_parser("protocol", help="print the instructions for the orchestrator")
    protocol.set_defaults(func=cmd_protocol)
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Run the CLI; a known error prints one line to stderr and exits 1."""
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except state.SubexError as e:
        print(f"subex: {e}", file=sys.stderr)
        sys.exit(1)
