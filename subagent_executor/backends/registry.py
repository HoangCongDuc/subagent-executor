"""Backend tables: the core picks a backend's `run_turn` and `list_agents` by name."""

from subagent_executor.backends.claude.profiles import list_agents as claude_list_agents
from subagent_executor.backends.claude.runner import run_turn as claude_run_turn
from subagent_executor.records import ListAgents, RunTurn

BACKENDS: dict[str, RunTurn] = {"claude": claude_run_turn}
AGENT_LISTS: dict[str, ListAgents] = {"claude": claude_list_agents}
