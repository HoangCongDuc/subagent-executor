# How subex works: overview

This file explains how the code works at the highest level.
`design.md` explains what the tool must do and why. This file explains how the code does it.

## What subex is

`subex` (full name `subagent-executor`) is a command-line tool.
An orchestrator agent uses it to run executor agents.

- The orchestrator can be any agent harness that has a shell.
- An executor is a Claude Code session that the tool drives through the Claude Agent SDK.
- An executor can stop and ask the orchestrator a question, and the orchestrator answers it with another command.

## The parts

```
  orchestrator (any harness)
      |
      |  shell commands: subex spawn / send / wait / stop / status ...
      v
  subex process  ------------------------------+
   core: cli.py, executor.py, state.py         |  reads and writes
      |                                         v
      |  starts (detached)                state folder
      v                                   ~/.local/state/subagent-executor/<session>/
  worker process (worker.py)                log.md
   core: executor.py                        <exec>/exec.json
      |                                     <exec>/transcript.jsonl
      |  run_turn(...)                      <exec>/mailbox.jsonl
      v                                     <exec>/heartbeat, <exec>/allow.json
  claude backend: runner.py                 <exec>/message.txt, <exec>/worker.log
      |                                     <exec>/results/<n>.txt
      |  ClaudeSDKClient
      v
  Agent SDK (runs Claude Code for us)
```

- The orchestrator runs `subex` commands in its shell.
- The subex process is the core. It knows nothing about Claude. It manages states, files, and printed output.
- `spawn` and `send` start a worker process and then wait on disk for its result. The worker runs the turn, and it is not a child of the subex process.
- The backend runs one turn of one executor. The only backend today is `claude`, in `subagent_executor/backends/claude/`.
- The Agent SDK runs Claude Code and hides it. The code reaches past the SDK in only two places:
  - it passes two raw CLI flags, `--agent` and `--replay-user-messages`;
  - after a crash, it kills the leftover `claude` process, which outlives its worker.
- The state folder holds every piece of state as a plain file.

### State folder vs scratch folder

Each executor uses two folders, and they have different jobs.

- The state folder holds the records and logs of subex. It sits in `~/.local/state/` on purpose (design P6.1):
  - subex can find it without an environment variable of a specific harness;
  - it survives reboots, so `subex sessions` and the helper agent can find old sessions.
- The scratch folder holds the executor's temp files (design P6.2).
  - With `subex init --scratch <path>`, the scratch folders sit inside the orchestrator's own working folder, so the orchestrator can read the files.
  - Without `--scratch`, they sit inside the state folder.

## Three key ideas

### 1. One call starts one turn, and a detached worker runs it

`subex spawn` and `subex send` each start one executor turn, wait for it to end, print its result, and exit.
There is no daemon.
The turn runs in a worker: a process that the call starts with a double fork and `setsid`.
The worker has the parent pid 1 and its own session, so a kill of the call's process group or process tree does not reach it.
`exec.json` stores the pid and host of the worker while the turn runs.

Why: the orchestrator runs the call in the background, and its harness wakes it when the call exits.
The call may die before the turn ends (a kill, a time limit, a new harness).
The turn goes on, and `subex wait <exec-id>` prints its result.

Limit: the worker does not survive a kill of its whole cgroup (a systemd scope, `KillUserProcesses`), a PID-namespace sandbox that kills its members, or a subreaper that kills its descendants. The turn then ends as CRASHED.

### 2. All state lives in plain files

Each session has one folder, and each executor has one subfolder in it.
Any command can read the state, and the user can read it too.

Why: a later command, a new orchestrator context, or the helper agent can always find the state again.

### 3. Other commands reach a running turn only through files

While a turn runs, `send` and `stop` do not talk to the worker directly.
They write an entry into the executor's mailbox file, and the worker reads it.
One file lock for each executor makes the checks and the writes safe.

Why: two separate processes need a simple and reliable channel, and a file works on any machine.

## The life of one turn

1. `subex spawn` creates the executor folder. Under the lock, it writes the message and the heartbeat, starts the worker, and writes `exec.json` with the state `running`, the worker pid, and the host name.
2. The worker waits for the lock and checks that `exec.json` names its own pid and host. Then the worker's core builds the executor's extra system prompt from `prompts/executor-protocol.md`. It fills in the paths of the log and the scratch folder.
3. The core looks up the backend in `backends/registry.py` and calls its `run_turn` function.
4. The backend runner builds the SDK options: model, permission mode `auto`, settings, the scratch folder, the grants from `allow.json`, the user agents, and the session id to resume.
5. The backend runner opens the SDK client and sends the message. It writes every message that comes back into `transcript.jsonl`.
6. While the turn runs, a poller in the worker checks the mailbox about every 0.3 s and writes a heartbeat about every 2 s. The `spawn` call polls `exec.json` about every 0.3 s.
   - A steer entry becomes a new user message in the running turn.
   - A stop entry interrupts the turn.
7. The turn ends when the CLI has used every message that the worker sent and a result has arrived after the last one.
8. The worker checks the mailbox once more under the lock.
   - If the mailbox holds a message, the worker sends it and the turn continues.
   - If the mailbox is empty, the worker keeps the lock, closes the client, and the core stores the final state.
9. The core reads the first word of the final message.
   - `QUESTION` -> state `asking`.
   - Anything else -> state `reported`.
   - A failure of the turn -> state `error`. A stop -> state `stopped`.
10. The core writes `results/<n>.txt`: one header line, `<exec-id> <state> turn <n>`, then the final message. Then it writes `exec.json`, and the worker exits.
11. The `spawn` call sees that the turn ended, prints `results/<n>.txt`, and exits. If the worker died, the call ends the turn as CRASHED and prints that result.

`subex wait <exec-id>` does steps 10 and 11 for a call that died: it waits for a running turn and prints its result, and for an idle executor it prints the last result.

After any end state, `subex send` starts the next turn and resumes the same SDK session, so the executor keeps its context.

## Three layers of code

| Layer | Where | Knows about |
|---|---|---|
| Core | `subagent_executor/*.py`, `prompts/` | sessions, states, files, the lock, printed output |
| Backend | `subagent_executor/backends/claude/` | the Agent SDK, Claude Code options, agents, the helper |
| Adapter | `adapters/claude-code/`, `adapters/antigravity/` | one orchestrator harness each; today only a skill that runs `subex protocol` |

- The core calls a backend only through the tables in `backends/registry.py`.
- A new backend, for example Codex, would add `backends/codex/` and one entry in each table.

## Where to read next

- `flows.md`: step-by-step walkthroughs of spawn, questions, steering, `--now`, stop, wait, crash recovery, and permission grants.
- `modules.md`: one section for each source file.
- `state.md`: the files in the state folder and their fields.
- `concurrency.md`: the lock, the rules that must always hold, and the races that the code handles.
- `development.md`: tests, the helper, and how to add a backend.
- `design.md`: the specification and the reasons behind it.
