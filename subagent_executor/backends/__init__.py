"""Backend table: the core picks a backend's `run_turn` by name."""

from subagent_executor.backends.claude.runner import run_turn as claude_run_turn
from subagent_executor.records import RunTurn

BACKENDS: dict[str, RunTurn] = {"claude": claude_run_turn}
