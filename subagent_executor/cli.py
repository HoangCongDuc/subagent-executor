"""Command line entry point for `subagent-executor` / `subex`."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from subagent_executor import state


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
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Run the CLI; an unknown session prints one line to stderr and exits 1."""
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except state.UnknownSession as e:
        print(f"subex: {e}", file=sys.stderr)
        sys.exit(1)
