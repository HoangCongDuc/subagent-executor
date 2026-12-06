"""Command line entry point for `subagent-executor` / `subex`."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from subagent_executor import executor, state
from subagent_executor.backends import BACKENDS
from subagent_executor.transcript import read_lines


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
    executor.spawn(args.exec_id, args.backend, args.model, args.max_turns, args.brief)


def cmd_send(args: argparse.Namespace) -> None:
    """Steer the running turn of an executor, or start a new turn."""
    executor.send(args.exec_id, args.message, args.now)


def cmd_stop(args: argparse.Namespace) -> None:
    """Stop the running turn of an executor."""
    executor.stop(args.exec_id)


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
    spawn.add_argument("brief")
    spawn.set_defaults(func=cmd_spawn)

    send = sub.add_parser("send", help="steer the running turn, or start a new turn")
    send.add_argument("exec_id")
    send.add_argument("--now", action="store_true", help="interrupt the running turn first")
    send.add_argument("message")
    send.set_defaults(func=cmd_send)

    stop = sub.add_parser("stop", help="stop the running turn")
    stop.add_argument("exec_id")
    stop.set_defaults(func=cmd_stop)

    status = sub.add_parser("status", help="one line per executor")
    status.add_argument("session")
    status.set_defaults(func=cmd_status)

    log = sub.add_parser("log", help="readable transcript of an executor")
    log.add_argument("exec_id")
    log.add_argument("-f", "--follow", action="store_true")
    log.set_defaults(func=cmd_log)
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Run the CLI; a known error prints one line to stderr and exits 1."""
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except state.SubexError as e:
        print(f"subex: {e}", file=sys.stderr)
        sys.exit(1)
