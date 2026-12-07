"""Claude agents (P5): the built-in names, agent files of the user and the project, SDK definitions."""

from pathlib import Path

import yaml
from claude_agent_sdk import AgentDefinition

from subagent_executor.records import AgentInfo

BUILTIN_AGENTS: dict[str, str] = {
    "general-purpose": "General-purpose agent for research, code search, and multi-step tasks",
    "Explore": "Read-only agent that searches and reads code to answer questions",
    "Plan": "Read-only software architect agent that designs implementation plans",
    "statusline-setup": "Configures the Claude Code status line setting",
    "claude-code-guide": "Answers questions about Claude Code, the Agent SDK, and the Claude API",
}


def user_agents_dir() -> Path:
    """Return `~/.claude/agents`."""
    return Path.home() / ".claude" / "agents"


def project_agents_dir(cwd: Path) -> Path:
    """Return `<cwd>/.claude/agents`."""
    return cwd / ".claude" / "agents"


def parse_agent_file(path: Path) -> tuple[dict, str]:
    """Split a markdown agent file into its YAML frontmatter dict and its body.

    Assumption: the file starts with `---`, the frontmatter ends at the next `---` line.
    A file without frontmatter has an empty dict.
    """
    text = path.read_text()
    if not text.startswith("---"):
        return {}, text.strip()
    _, front, body = text.split("---", 2)
    return yaml.safe_load(front) or {}, body.strip()


def agent_files(folder: Path) -> dict[str, tuple[dict, str]]:
    """Return name -> (frontmatter, body) for each `*.md` file; the name is the frontmatter name or the file stem."""
    parsed = {path: parse_agent_file(path) for path in sorted(folder.glob("*.md"))}
    return {front.get("name", path.stem): (front, body) for path, (front, body) in parsed.items()}


def tool_list(tools: str | list[str] | None) -> list[str] | None:
    """Normalize the frontmatter `tools` (comma-separated string or list); None means all tools."""
    if tools is None:
        return None
    return [t.strip() for t in tools.split(",")] if isinstance(tools, str) else list(tools)


def user_agent_definitions() -> dict[str, AgentDefinition]:
    """Build SDK definitions from the user agent files, without `model` and `permissionMode` (P5.2).

    These definitions override the file agents of the same name, which Claude Code also loads.
    """
    return {
        name: AgentDefinition(
            description=str(front.get("description", "")), prompt=body, tools=tool_list(front.get("tools"))
        )
        for name, (front, body) in agent_files(user_agents_dir()).items()
    }


def list_agents(cwd: Path) -> list[AgentInfo]:
    """Return the built-in agents, the user agents, and the project agents of `cwd`."""
    found = [AgentInfo(name, "built-in", description) for name, description in BUILTIN_AGENTS.items()]
    for source, folder in (("user", user_agents_dir()), ("project", project_agents_dir(cwd))):
        found += [
            AgentInfo(name, source, " ".join(str(front.get("description", "")).split()))
            for name, (front, _) in agent_files(folder).items()
        ]
    return found
