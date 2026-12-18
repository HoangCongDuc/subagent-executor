# How subex works: development

This file explains how to run subex from the source, how to test it, how to debug it, and how to add a backend.

## Run from the source

- `uv sync` installs the dependencies into `.venv/`.
- `uv run subex <command>` runs the CLI from the source.
- `uv tool install -e .` installs `subex`, `subagent-executor`, and `subagent-executor-claude-helper` for every shell. The install is editable, so code changes apply at once.
- `claude --plugin-dir adapters/claude-code` starts Claude Code with the plugin from the source, for one session.
- `claude plugin validate . --strict` checks the marketplace file and the plugin.
- `agy plugin validate adapters/antigravity --strict` checks the Antigravity plugin.
- `agy plugin install adapters/antigravity` installs the Antigravity plugin from the source.

## Tests

- `uv run pytest -q` runs the unit tests. They take a few seconds and call no model.
- The unit tests use a fake backend or a fake SDK client, and real processes where a test needs them (for example the kill tests).
- `tests/conftest.py` points `XDG_STATE_HOME` and `XDG_CONFIG_HOME` to a temp folder, so the tests never touch your real state.

| File | What it tests |
|---|---|
| `test_cli.py` | sessions, notes, and the command line |
| `test_executor.py` | states, send cases A and B, stop, crash handling, the log, grants |
| `test_runner.py` | the claude runner: options, echo tracking, the poller, result mapping |
| `test_profiles.py` | agent files and the agent list |
| `test_helper.py` | the helper's prompt, agent JSON, and command line |
| `test_live.py` | real turns with a model |

### Live tests

- `SUBEX_LIVE=1 uv run pytest -q tests/test_live.py` runs real turns on Haiku. They take about 70 s and cost a little.
- They cover a question and its answer, a steer, `--now`, a stop then resume, a crash then resume, `--agent Explore`, and a user agent.
- Run them after any change to `runner.py`, to the turn end, or to the SDK version.

## Debugging

- `subex status <session>` shows the state of each executor.
- `subex log <exec-id>` shows the readable transcript; `-f` follows a running turn.
- The raw files sit in the state folder (see `state.md`). `exec.json` and `mailbox.jsonl` show what the core believes.
- `subagent-executor-claude-helper "problem"` starts the helper agent. It reads the design doc, the source, the state folder, and the SDK source, and it returns a diagnosis and a proposed fix. It edits files only when you tell it to. `--resume <id>` continues the same helper session.

## Add a backend

A backend runs executor turns with another agent harness, for example Codex.

1. Create `subagent_executor/backends/<name>/`.
2. Write a `run_turn` function with the `RunTurn` signature in `records.py`. It must:
   - run one turn with the message, and return a `TurnResult` (`done`, `stopped`, or `error`);
   - call `hooks.on_session` as soon as it knows its session id;
   - call `hooks.take_mail` often while the turn runs, and apply the steers and stops;
   - call `hooks.finish` at the end of the turn. If `finish` returns steers, send them and continue. If it returns an empty list, stop every task that calls a hook, close the client, and return.
   - never raise: the core catches exceptions, but the backend should return `error` with a short text.
3. Write a `list_agents` function with the `ListAgents` signature, even if it returns an empty list.
4. Add both functions to the tables in `backends/registry.py`.
5. Add a helper, `subagent-executor-<name>-helper`, if the harness needs its own knowledge to debug. Keep it free of imports from the package (design P6.3), and add its entry point in `pyproject.toml`.
6. Write unit tests with a fake client, and live tests behind `SUBEX_LIVE=1`.

The core, the state folder, the log, and the prompts need no change. Executors of different backends share one session and one log.

## Rules for changes

- The core must never import a backend module directly. Use `backends/registry.py`.
- Every state change goes through the per-executor lock (see `concurrency.md`).
- Executor-facing text names only "the orchestrator", never a harness.
- Update `docs/design.md` whenever a change alters the behavior.
