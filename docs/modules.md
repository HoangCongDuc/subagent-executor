# How subex works: modules

This file has one section for each source file of `subex`.
`overview.md` explains the parts and the terms (core, backend, runner, state folder, mailbox, lock, turn).
`flows.md` walks through the main flows step by step. This file links to a flow by number, for example "flows.md, flow 3", and does not repeat it.
`design.md` gives the reasons. This file points to its sections (for example P2.7) and does not repeat them.

## How to read this file

- A function is written as `file.py:function_name`.
- Core files are in `subagent_executor/`. Backend files are in `subagent_executor/backends/claude/`.
- Each section lists: the job, the main functions, who calls the file and what it calls, the state files, and one "watch out" rule.
- "State folder" means `~/.local/state/subagent-executor/`. `<exec>` means `<state folder>/<session>/<exec>/`.

## Import graph

An arrow `A -> B` means that A imports B.

```
 cli.py ---------> executor.py ---------> procs.py
   |                 |   |   \             (stdlib only)
   |                 |   |    +---------> lock.py        (stdlib only)
   |                 |   |    +---------> records.py     (stdlib only)
   |                 |   v
   +---------------> state.py ----------> lock.py, records.py
   |                 |
   +--> transcript.py    (stdlib only)
   |                 |
   +-----------------+--------> backends/registry.py      <-- the ONLY door from
                                    |    |                     the core to a backend
                                    v    v
                       backends/claude/runner.py ----> backends/claude/profiles.py
                         |    |    |                         |
                         |    |    +--> records.py           +--> records.py
                         |    +-------> procs.py, state.py   (core, used by the backend)
                         +------------> claude_agent_sdk     (profiles.py: SDK and yaml)

 backends/claude/helper.py ---> stdlib only (no import of subagent_executor)
 backends/__init__.py      ---> empty
```

Rules that hold in the graph:

- The core imports a backend only through `backends/registry.py`. Only `cli.py` and `executor.py` do this, and only for the tables `BACKENDS` and `AGENT_LISTS`.
- A backend may import core modules: `records.py`, `state.py`, `procs.py`. The core never imports `runner.py` or `profiles.py` directly.
- `helper.py` imports only the Python standard library. It must work when the rest of the package is broken (design P6.3).
- `backends/__init__.py` is empty, so that importing the helper loads no runner and no SDK (design P6.4).
- `lock.py`, `records.py`, `procs.py`, and `transcript.py` import only the standard library. They sit at the bottom of the core.

---

## cli.py

Job: parse the command line and call the core. It holds no logic of its own.

Main functions:

- `cli.py:main` runs the parser and the command. It prints a `SubexError` as `subex: <message>` on stderr and exits 1.
- `cli.py:build_parser` defines one subcommand for each command: `init`, `sessions`, `note`, `spawn`, `send`, `stop`, `allow`, `agents`, `status`, `log`, `protocol`.
- `cli.py:cmd_spawn`, `cmd_send`, `cmd_stop`, `cmd_allow`, `cmd_status` call `executor.py`.
- `cli.py:cmd_init`, `cmd_sessions`, `cmd_note` call `state.py`.
- `cli.py:cmd_agents` calls the backend's `list_agents` through `AGENT_LISTS`.
- `cli.py:cmd_log` reads `transcript.jsonl` through `transcript.py:read_lines`. Ctrl-C ends `-f` quietly.
- `cli.py:cmd_protocol` prints `prompts/protocol.md`.

Called by: the console scripts `subex` and `subagent-executor` (see `pyproject.toml`).
Calls: `executor.py`, `state.py`, `transcript.py`, `backends/registry.py`.
State files: none directly. `cmd_log` only names the path of `transcript.jsonl`.

Watch out: the choices of `--backend` come from `sorted(BACKENDS)`. A new backend appears in the parser as soon as it is in the registry.

---

## executor.py

Job: own the life of an executor turn. It sets the states, starts the backend, handles `send` and `stop`, and prints the output.
This is the largest core module. See flows.md, flows 1 to 6.

Main functions:

- `executor.py:spawn` creates the executor folder and `exec.json`, then runs the first turn.
- `executor.py:send` either queues a steer into a running turn (case A) or starts a new turn (case B). See flows.md, flow 3.
- `executor.py:stop` asks the runner to stop, kills it after `STOP_WAIT`, and prints the result. See flows.md, flow 5.
- `executor.py:allow` stores a permission rule through `state.py:add_allow`. See flows.md, flow 7.
- `executor.py:status_lines` builds the tab-separated lines for `subex status`.
- `executor.py:effective_state` returns `error` for a record that says `running` when the runner is dead. See flows.md, flow 6.
- `executor.py:_Turn` holds the hooks that the backend calls (`on_session`, `take_mail`, `finish`, `store`). It is the core side of one turn.
- `executor.py:_run_and_print` runs the backend outside the lock, stores the outcome, and prints the header and the final message.
- `executor.py:_store` writes the final state, adds 1 to `turns`, and sets `pending_questions`. The caller holds the lock.
- `executor.py:turn_state` maps a `TurnResult` to a state (first word `QUESTION` -> `asking`).
- `executor.py:split_questions` splits a QUESTION text on lines that start with `Q:`.
- `executor.py:system_append` builds the text that the backend appends to the system prompt (see the prompts section).
- `executor.py:_kill_runner` and `_end_dead_turn` handle the kill fallback and the dead runner.

Called by: `cli.py`, and the backend, through the `_Turn` hooks.
Calls: `state.py`, `procs.py`, `lock.py`, `records.py`, and the backend through `BACKENDS[record.backend]` and `AGENT_LISTS`.

State files:

- Reads and writes `exec.json` (through `state.py`), `mailbox.jsonl`, and `heartbeat` (through `procs.py`).
- Takes `<exec>/lock`.
- Writes `log.md` entries through `state.py:log_answers`.

Watch out:

- The core must never leave the state `running`. `_run_and_print` catches every backend exception and stores `error`, and `_Turn.store` finishes with a fallback result when the backend never called `finish`.
- `_Turn.finish` keeps the lock after it returns `[]`. The lock is released only in `_Turn.store`. See flows.md, flow 3.

---

## state.py

Job: define the layout of the state folder and read and write every file in it. No other module builds a state path.

Main functions:

- `state.py:state_root` and `state.py:config_dir` return the state folder and the config folder (they follow `XDG_STATE_HOME` and `XDG_CONFIG_HOME`).
- `state.py:create_session` makes a session folder with `session.json` and an empty `log.md`. The `mkdir` is the collision check.
- `state.py:list_sessions` returns the session records, newest first.
- `state.py:split_exec_id` splits `s3f2.A` into session and name.
- `state.py:exec_dir` and `state.py:existing_exec_dir` return the folder of an executor. The second one raises `UnknownExecutor`.
- `state.py:read_exec` and `state.py:write_exec` read and write `exec.json`. `write_exec` is atomic and sets `updated`.
- `state.py:list_execs` returns the records of a session, sorted by name.
- `state.py:scratch_dir` returns the scratch folder of an executor (design P6.2).
- `state.py:append_log_entries`, `add_note`, `log_answers` write the shared log under `log.lock`. Ids continue the count of headings with the same prefix (`Q` or `N`).
- `state.py:read_allow` and `state.py:add_allow` read and write `allow.json`. `add_allow` takes the executor lock.
- `state.py:append_mail` and `state.py:take_mail` write and empty `mailbox.jsonl`.
- `SubexError`, `UnknownSession`, `UnknownExecutor`, `ExecutorExists` are the errors that the CLI prints as one line.

Called by: `cli.py`, `executor.py`, `runner.py`.
Calls: `lock.py`, `records.py`.

State files it reads or writes: `session.json`, `log.md`, `log.lock`, `exec.json`, `mailbox.jsonl`, `allow.json`. It does not write `heartbeat` (that is `procs.py`) or `transcript.jsonl` (that is `runner.py`).

Watch out: `append_mail` and `take_mail` do not take the executor lock. The caller must hold it. `add_allow` is the exception: it takes the lock itself, so never call it while you hold the lock in the same process.

---

## records.py

Job: hold the types that the core and the backends share. It has no logic and imports only the standard library.

Main types:

- `records.py:ExecRecord` is the content of `exec.json`.
- `records.py:State` is the literal type of the five states.
- `records.py:TurnResult` is what a backend returns for a turn: `kind` (`done`, `stopped`, `error`), `text`, `backend_session_id`.
- `records.py:MailEntry` is one line of `mailbox.jsonl`: a steer (`text`, `now`) or a stop.
- `records.py:AgentInfo` is one line of `subex agents`.
- `records.py:TurnHooks` is the protocol of the callbacks `on_session`, `take_mail`, and `finish`.
- `records.py:RunTurn` and `records.py:ListAgents` are the types of the two functions that a backend must provide.

Called by: every other module, except `lock.py`, `procs.py`, `transcript.py`, and `helper.py`.
Calls: nothing.
State files: none. `ExecRecord` only describes `exec.json`.

Watch out: `RunTurn` and `TurnHooks` are the contract between the core and any backend. Change them in both places at once. The docstring of `TurnHooks.finish` states the rule for the lock.

---

## procs.py

Job: answer "is the runner alive?" and kill processes. It assumes Linux, because it reads `/proc`.

Main functions:

- `procs.py:runner_alive` checks the pid on the same host, or the heartbeat on another host.
- `procs.py:write_heartbeat` writes the current time into `<exec>/heartbeat`, atomically.
- `procs.py:heartbeat_fresh` returns true when the heartbeat is younger than `HEARTBEAT_MAX_AGE` (15 s). It reads the content, not the mtime.
- `procs.py:pid_exists` checks a pid with signal 0.
- `procs.py:descendants` finds the child tree of a pid through `/proc/<pid>/stat`.
- `procs.py:kill_tree` sends SIGKILL to a pid and its descendants.
- `procs.py:kill_marked` sends SIGKILL to every process of this user whose environment holds `SUBEX_EXEC=<exec-id>`.
- `procs.py:hostname` returns the host name stored next to each runner pid.

Called by: `executor.py` (liveness, kill, heartbeat), `runner.py` (heartbeat, and the constants `EXEC_ENV` and `HEARTBEAT_EVERY`).
Calls: the standard library only.
State files: writes and reads `heartbeat`.

Watch out: `kill_marked` is the only way to reach the CLI after a runner crash, because the CLI outlives its runner. `runner.py:build_env` sets the marker `SUBEX_EXEC`. If you rename the variable, change it in `procs.py:EXEC_ENV` only. See flows.md, flows 5 and 6.

---

## lock.py

Job: give one exclusive file lock as a context manager.

Main function:

- `lock.py:file_lock` holds `flock(LOCK_EX)` on a path for the block. It creates the file if it is missing.

Called by: `state.py` (`log.lock`, and the lock in `add_allow`), `executor.py` (`<exec>/lock`).
Calls: the standard library only.
State files: `<exec>/lock` and `<session>/log.lock`. The files stay empty. Only the lock matters.

Watch out: a second `flock` on the same path in the same process blocks forever, because each call opens a new file description. So a hook must not take the lock in a process that already holds it. This is why `runner.py:_race` stops both tasks before the client closes. The docstring of the module still says "per-executor lock later". The code already uses it for both locks.

---

## transcript.py

Job: turn the raw `transcript.jsonl` into readable lines for `subex log`.

Main functions:

- `transcript.py:read_lines` yields readable lines of a transcript. With `follow`, it waits for new entries without end.
- `transcript.py:format_entry` formats one entry: prompt, assistant message, user message, result, or system message.
- `transcript.py:_raw_lines` yields only complete lines, so `log -f` never reads a half-written line.

Called by: `cli.py:cmd_log`.
Calls: the standard library only.
State files: reads `transcript.jsonl`. The writer is `runner.py:_write`.

Watch out: the format depends on the `_type` field that `runner.py:_jsonable` writes. If you change one side, change the other. Each line is cut to `WIDTH` (200) characters.

---

## prompts/

Job: three plain markdown files in `subagent_executor/prompts/`. The code reads them as package data.

| File | Reader | Audience | Content |
|---|---|---|---|
| `protocol.md` | `cli.py:cmd_protocol` | the orchestrator | how to run `subex`: background calls, results, questions, steering, permissions |
| `executor-protocol.md` | `executor.py:system_append` | the executor | final message rules (QUESTION or REPORT), question format, shared log, scratch folder |
| `executor.md` | `executor.py:system_append` | the executor | the user's own rules; today the report format |

How the prompts are used:

- `system_append` reads `executor-protocol.md` and fills in two placeholders: `{log_path}` and `{scratch}`.
- `system_append` then appends `executor.md`. A file `~/.config/subagent-executor/executor.md` replaces the built-in one, when it exists.
- The runner passes the result as the `append` part of the system prompt (see `runner.py:build_options`).
- The adapter skill runs `subex protocol` and so reads `protocol.md` (see the adapters section).

State files: none. The `{log_path}` placeholder names `log.md`.

Watch out:

- `executor-protocol.md` must keep the `Q:` rule. `executor.py:split_questions` and the QUESTION check in `turn_state` depend on that text.
- Keep the placeholder names `{log_path}` and `{scratch}` exact. `system_append` replaces them by plain text search.
- `protocol.md` uses `{...}` only as examples; `cmd_protocol` prints it without any filling.

---

## backends/__init__.py and backends/registry.py

Job: `__init__.py` is empty on purpose. `registry.py` holds the two tables that map a backend name to its functions.

Main objects:

- `registry.py:BACKENDS` maps a name to `run_turn` (type `RunTurn`). Today: `claude` -> `runner.py:run_turn`.
- `registry.py:AGENT_LISTS` maps a name to `list_agents` (type `ListAgents`). Today: `claude` -> `profiles.py:list_agents`.

Called by: `cli.py` (parser choices and `cmd_agents`), `executor.py` (`spawn` and `_run_and_print`).
Calls: `runner.py`, `profiles.py`, `records.py` (for the types only).
State files: none.

Watch out:

- This is the only place where the core meets a backend. Importing `registry.py` loads the runner and the SDK, so import it only where you need a backend.
- `backends/__init__.py` must stay empty. If it imported the registry, the helper would load the SDK and the runner.

---

## backends/claude/runner.py

Job: run one executor turn through the Claude Agent SDK. It sends messages, writes the transcript, polls the mailbox, and decides when the turn is over (design P4.1 to P4.3, P2.7, P2.8).
See flows.md, flows 1, 3, 4, 5, and 7.

Main functions:

- `runner.py:run_turn` is the public entry. It calls `asyncio.run` and turns any exception into `TurnResult("error", "runner error: ...")`.
- `runner.py:_run` opens `ClaudeSDKClient`, sends the message, and starts the reader and the poller.
- `runner.py:_race` runs `_read` and `_poll` together. When it returns, both tasks are over.
- `runner.py:_read` writes each SDK message to the transcript. When the tracker says the turn is over, it calls `hooks.finish`.
- `runner.py:_poll` wakes every `POLL_SECONDS` (0.3 s), writes the heartbeat every 2 s, and applies each mailbox entry.
- `runner.py:_apply` acts on one mailbox entry: stop -> interrupt, steer -> send, steer with `now` -> interrupt and send.
- `runner.py:_Tracker` decides when the turn is over. A turn is over when every sent message was echoed and a result came after the last echo. It also skips the error result of a turn that `--now` interrupted.
- `runner.py:build_options` builds the `ClaudeAgentOptions`: preset system prompt plus the appended text, setting sources `project` and `local`, permission mode `auto`, model, max turns, `resume`, scratch folder, grants, agents, and the raw flags `--replay-user-messages` and `--agent`.
- `runner.py:build_env` sets `TMPDIR`, the `SUBEX_EXEC` marker, and the OAuth token from `~/.config/subagent-executor/oauth_token`, if the file exists.
- `runner.py:deny_call` is the `can_use_tool` callback. It denies the call and tells the executor to ask with a QUESTION (see flows.md, flow 7).
- `runner.py:_track` saves the session id from the init message and calls `hooks.on_session` when the id is new. It also keeps the last top-level assistant text.
- `runner.py:_turn_result` maps the SDK `ResultMessage` to a `TurnResult`.
- `runner.py:_jsonable` and `runner.py:_write` write SDK messages as JSON lines, and flush at once.

Called by: `executor.py:_run_and_print`, through `registry.py:BACKENDS`.
Calls: `state.py` (`read_allow`, `config_dir`), `procs.py` (heartbeat, `EXEC_ENV`), `profiles.py:user_agent_definitions`, the hooks of `records.py:TurnHooks`, and `claude_agent_sdk`.

State files:

- Writes `transcript.jsonl` (append) and `heartbeat`.
- Reads `allow.json` (once, at the start of the turn) and `~/.config/subagent-executor/oauth_token`.
- Reads and empties `mailbox.jsonl` only through the hook `take_mail`. It never takes the lock itself.

Watch out:

- The runner must not call a hook while the core holds the lock. After `finish` returns `[]`, the core keeps the lock until `store`. So `_race` cancels both tasks before the client closes.
- `_apply` updates the tracker before its first `await`. Otherwise `_read` could end the turn between the take and the send of a steer.
- A grant in `allow.json` applies only from the next turn, because `build_options` reads it once.

---

## backends/claude/profiles.py

Job: find and read Claude agents (design P5). It lists the agents that `spawn --agent` accepts, and it builds the SDK definitions of the user's agents.

Main functions:

- `profiles.py:list_agents` returns the built-in agents, the user agents, and the project agents of a folder, as `AgentInfo`.
- `profiles.py:user_agent_definitions` builds SDK `AgentDefinition` objects from `~/.claude/agents/*.md`, without `model` and `permissionMode`.
- `profiles.py:agent_files` returns name -> (frontmatter, body) for each `*.md` file in a folder.
- `profiles.py:parse_agent_file` splits the YAML frontmatter from the body.
- `profiles.py:tool_list` turns the `tools` field (string or list) into a list, or `None` for all tools.
- `profiles.py:BUILTIN_AGENTS` is the fixed list of built-in agent names and descriptions.

Called by: `registry.py` (`list_agents`), `runner.py` (`user_agent_definitions`), and through the registry by `executor.py:spawn` and `cli.py:cmd_agents`.
Calls: `records.py` (for `AgentInfo`), `yaml`, and `claude_agent_sdk.AgentDefinition`.
State files: none of subex. It reads agent files in `~/.claude/agents/` and `<cwd>/.claude/agents/`.

Watch out:

- User agents go to the SDK in `agents=`, because the `user` setting source does not load (design P5.2). Project agents load by themselves through the `project` source.
- `BUILTIN_AGENTS` is a copy. If Claude Code adds or renames a built-in agent, update it by hand.

---

## backends/claude/helper.py and agents/helper.md

Job: run the helper agent that diagnoses problems with `subex` (design P6.3). The command is `subagent-executor-claude-helper "problem"`.
`helper.py` builds a `claude -p` call. `agents/helper.md` is the agent file: YAML frontmatter, then the prompt.

Main functions in `helper.py`:

- `helper.py:main` parses `--resume` and the problem, runs `claude -p`, and prints the result.
- `helper.py:build_command` builds the `claude` command: `--permission-mode auto`, `--agents <json>`, `--agent`, two `--add-dir` options (source folder and state root), `--output-format json`, and `--resume` when given.
- `helper.py:agents_json` reads `helper.md` and returns the agent as inline JSON.
- `helper.py:split_frontmatter` splits the simple `key: value` frontmatter from the body.
- `helper.py:placeholders` and `helper.py:fill` fill `{design_doc}`, `{source_dir}`, `{state_root}`, `{config_dir}`, and `{sdk_dir}` in the prompt.
- `helper.py:format_output` prints the header `subagent-executor-claude-helper session <id>`, then the result.

Called by: the console script `subagent-executor-claude-helper`, run by an orchestrator.
Calls: the standard library and the `claude` program. It does not import `subagent_executor`.
State files: reads none itself. The helper agent reads `<state folder>` and the source, through `--add-dir`.

Watch out:

- Stdlib only. For this reason `state_root` is written again here, instead of imported from `state.py`. If the state folder rule changes, change both.
- `helper.py` assumes an editable install. It finds `docs/design.md` next to the package folder.
- `helper.md` tells the helper not to run `subex spawn` or `subex send`, because they start paid turns.
- `split_frontmatter` accepts only simple `key: value` lines. A multi-line value in `helper.md` would break it.

---

## adapters/claude-code/

Job: connect `subex` to one orchestrator harness, Claude Code. It holds no Python and no logic.

Files:

- `adapters/claude-code/.claude-plugin/plugin.json` names the plugin (`subagent-executor`) and gives its version and description.
- `adapters/claude-code/skills/subagent-executor/SKILL.md` is the skill. Its body has one instruction: run `subex protocol`, read the output, and follow it.

Called by: Claude Code, when the user installs the plugin and the skill matches the task.
Calls: the `subex protocol` command (`cli.py:cmd_protocol`).
State files: none.

Watch out: the skill holds no copy of the protocol. All instructions live in `prompts/protocol.md`, so the text cannot differ between harnesses. Change the protocol there, not in `SKILL.md`. The `description` in `SKILL.md` decides when Claude Code loads the skill.

---

## Where to make common changes

- Add a command: add `cmd_<name>` and a subparser in `cli.py`, put the logic in `executor.py` (or `state.py` for file work), and add the command to `prompts/protocol.md`.
- Change the rules for executors (question format, report format): edit `prompts/executor-protocol.md` or `prompts/executor.md`. Keep the `Q:` rule in step with `executor.py:split_questions`.
- Change the instructions for the orchestrator: edit `prompts/protocol.md`. The adapter skill picks it up through `subex protocol`.
- Add a backend: create `backends/<name>/` with its own `run_turn` and `list_agents`, and add one entry to each table in `backends/registry.py`. Follow the `TurnHooks` rules in `records.py`.
- Change an SDK option (model, permission mode, settings, environment): edit `runner.py:build_options` or `runner.py:build_env`.
- Change when a turn ends, or how steering and `--now` work: edit `runner.py:_Tracker` and `runner.py:_apply`, and the `finish` hook in `executor.py:_Turn`.
- Change a state field or a state file: edit `records.py:ExecRecord` and `state.py`, and check `executor.py:_store`.
- Change how a dead runner is detected or killed: edit `procs.py` and `executor.py:effective_state`, `_kill_runner`, `_end_dead_turn`.
