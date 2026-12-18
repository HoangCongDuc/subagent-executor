# How subex works: modules

This file gives the general picture of the source files: how they depend on each other, and what each one is for.
For the details, read the code.
`overview.md` explains the terms, and `flows.md` shows how the modules work together in each flow.

## Dependency picture

A core module imports only modules in the rows below it. The arrows and the notes below show the imports that cross over to the backend.

```
 entry points        cli.py   worker.py
                       |         |
                       +----+----+
                            |
 executor lifecycle  executor.py ---------------------> backends/registry.py
                       |                                  |  (the only door from
                       |                                  |   the core to a backend)
 files, processes    state.py   procs.py   transcript.py  backends/claude/runner.py   -> claude_agent_sdk
                       |                                  backends/claude/profiles.py -> claude_agent_sdk, yaml
 bottom              lock.py    records.py

 standalone          backends/claude/helper.py  (standard library only)
```

- The core reaches a backend only through `backends/registry.py`.
- A backend may use the core's `records.py`, `state.py`, and `procs.py`.
- `helper.py` imports nothing from the package, so it works when the rest is broken (design P6.3).
- `backends/__init__.py` holds no code, so importing the helper loads no runner and no SDK.

## Core

- **`cli.py`**: the entry point of `subex` and `subagent-executor`. It parses the command line, calls the core, and prints. A known error becomes one line on stderr.
- **`executor.py`**: the life of an executor: `spawn`, `send` (steer or new turn), `wait`, `stop`, `allow`, and `status`. `spawn` and `send` hand a turn to a detached worker and wait on disk for its result. The worker side (`run_worker`) runs the turn through the backend and stores the result. The module owns every state change, under the per-executor lock.
- **`state.py`**: the state folder. It owns the paths, the session and executor records, the shared log, the mailbox, and the grants.
- **`procs.py`**: processes. It decides whether a worker is alive (pid and host, or heartbeat), it kills a worker and its leftover processes, and `detach` starts a process outside the caller's session and process tree (double fork and `setsid`).
- **`worker.py`**: the entry point of the detached worker, `python -m subagent_executor.worker <exec-id>`. It calls `executor.run_worker`.
- **`transcript.py`**: turns the raw transcript into readable lines for `subex log`.
- **`lock.py`**: the file lock that the core uses for the log and for each executor.
- **`records.py`**: the types that the core and the backends share: the executor record, the turn result, the mailbox entry, and the hooks that a backend calls during a turn.

## Prompts (`subagent_executor/prompts/`)

- **`protocol.md`**: the instructions for the orchestrator. `subex protocol` prints it.
- **`executor-protocol.md`**: the fixed rules for every executor: the executor role, when to ask, the QUESTION and REPORT format, the report rules, the log, and the scratch folder.

## Backend `claude` (`subagent_executor/backends/claude/`)

- **`runner.py`**: runs one executor turn through the Agent SDK. It builds the SDK options, sends the messages, writes the transcript, reads the mailbox, and decides when the turn ends.
- **`profiles.py`**: the agents. It knows the built-in agent names, reads the user's agent files, and lists the agents for `subex agents`.
- **`helper.py`** and **`agents/helper.md`**: the helper command `subagent-executor-claude-helper` and its agent prompt.

## Adapters (`adapters/claude-code/`, `adapters/antigravity/`)

- `adapters/claude-code/` is a Claude Code plugin with one skill. The skill tells the orchestrator to run `subex protocol` and follow it.
- `adapters/antigravity/` is an Antigravity plugin with the same one skill.
