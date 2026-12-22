# subagent-executor: design

`subagent-executor` is a small tool that lets an orchestrator agent delegate work to executor agents.
The orchestrator and the executors talk through `subagent-executor`, and we control all of that logic.

## Goal and requirements

The built-in subagent feature of Claude Code is hard to inspect.
`subagent-executor` replaces it with a design that we write and control.

- R1. Basic features: `subagent-executor` uses mostly basic features, and it depends little on any harness. We accept the loss of some features, such as fork subagents.
- R2. Interactive executors: an executor can ask the orchestrator questions during its task. So the executor gets the orchestrator's context, and the orchestrator does not need to write every detail into the brief.
- R3. Fewer repeated answers: the orchestrator should rarely write the same answer twice in one session.
- R4. Default agents: the tool can use the agents that Claude Code already has. This requirement has a lower priority.

Roles:

- The orchestrator can run in any harness.
- In v1, the executors run Claude Code through the Agent SDK, because the only backend is `claude` (P1).
- The executor never knows who or what the orchestrator is. Executor-facing text names only the role "orchestrator", never a harness, a session, or a person.

## P1. Form

`subagent-executor` has three parts: a neutral core, backends, and adapters.
The shorthand `subex` is the same program, installed under a second command name.
The examples below use `subex`.

- Core, backend-neutral:
  - a Python CLI, `subagent-executor` (shorthand `subex`);
  - the state folder, the question log, and the executor states;
  - two prompt files:
    - `protocol.md`: the instructions for the orchestrator.
    - `executor-protocol.md`: the fixed rules for executors (the executor role, when to ask, the QUESTION and REPORT format, the report rules, the log path rule, the context line, the scratch rule). The tool ships it, and the user does not edit it.
- Backends, one module per backend, for example `subagent_executor/backends/claude/`. A backend holds everything that is specific to one executor harness:
  - the runner;
  - the permissions;
  - the agent import;
  - the helper command `subagent-executor-<backend>-helper` and its agent file (P6.3). For the `claude` backend, these are `subagent-executor-claude-helper` and `backends/claude/agents/helper.md`, in Claude Code agent format.
- Adapters, thin and optional, one per orchestrator harness. The Claude Code adapter and the Antigravity adapter are each a plugin that holds only a skill. The skill points to `protocol.md`.

`subex spawn` takes `--backend <name>`.
In v1 the only backend is `claude`, and it is the default.
A future Codex backend would add `backends/codex/` and the helper `subagent-executor-codex-helper`.

Why one command and not one tool per backend: one orchestrator session can mix executors from different backends.
They share one state folder and one question log, so P3 works across backends.

Cost: v1 keeps a clear boundary between core and backend, but it builds only one backend.
It adds no abstraction beyond that boundary.

The orchestrator needs only two capabilities:

1. A shell tool.
2. A way to wait for a command: either a background command that notifies on exit, or a plain foreground run.

Why a CLI and not an MCP server: every harness has a shell, the state stays in plain files that the user can read, and the user can run the same commands by hand.

## P2. Interaction protocol

### P2.1 One call starts one turn, and a worker runs it

`subex spawn` and `subex send` each start one executor turn.
The call exits when the turn ends, and it prints the result of that turn.
The one exception is `subex send` in steer mode (P2.7), which returns at once.

- In Claude Code, the orchestrator runs the call in the background. When the call exits, the harness wakes the orchestrator with the output.
- In a harness without background commands, the orchestrator runs the call in the foreground. The call blocks, but it works.

The turn runs in a worker, a process that is not a child of the call:

- Under the executor lock, the call writes `message.txt` and the heartbeat, starts the worker, and writes `exec.json` with the worker's pid and host. The worker is `python -m subagent_executor.worker <exec-id>`.
- `procs.detach` starts the worker with a double fork and `setsid`. The worker has the parent pid 1 and its own session, so a kill of the call's process group or process tree misses it.
- The worker's working folder is the executor folder, its stdin is `/dev/null`, its output goes to `<exec>/worker.log`, and it inherits no other file descriptor. `PYTHONPATH` makes the package importable.
- The worker first waits for the lock. It runs the turn only when `exec.json` names its own pid and host. Otherwise it exits: the call died before the handoff.
- The worker runs the turn and the loop of drained steers (P2.7). It stores the text that the call prints in `<exec>/results/<turn>.txt` first, then it stores the final state in `exec.json`.
- The call polls `exec.json` about every 0.3 s while the turn (worker pid, host, turn count at its start) runs and the worker is alive. Then it prints `results/<turn>.txt`. When the worker died, the call ends the turn as an ERROR through the crash path (P2.9).

So a turn runs to its end when the call dies: SIGKILL, SIGTERM, a harness time limit, a kill of a process group or tree, or a switch of the orchestrator harness.

`subex wait <exec-id>` reattaches to a turn:

- When a turn runs, it blocks until the turn ends, and it prints what `spawn` and `send` print.
- When the executor is idle, it prints the last result.
- When no result exists yet, it fails with an error and exit code 1.

Why: the turn must not depend on the life of one command. The orchestrator can lose a call, its context, or its harness, and `subex status` plus `subex wait` find the turn again.

Limit: the worker does not survive a kill of its whole cgroup (a systemd scope, `KillUserProcesses`), a PID-namespace sandbox that kills its members, or a subreaper that kills its descendants. The turn then ends as an ERROR (P2.9).
Executors still cannot run `subex` (P5.3).

### P2.2 Turn results

Each turn ends with exactly one result:

- QUESTION: the executor needs an answer before it can continue.
- REPORT: the executor finished its task.
- ERROR: the turn failed, for example a crash or the turn limit. `subagent-executor` writes this result, not the executor.
- STOPPED: the orchestrator ran `subex stop` (P2.8). `subagent-executor` writes this result, not the executor.

The session stays resumable after a REPORT, a STOPPED, or an ERROR, so a follow-up goes to the same executor with its context.

### P2.3 Question format

A question has four fields:

1. question
2. context: what the executor did and found, with `file:line`
3. options
4. recommended default

Why: in most cases the orchestrator can answer "use your default", so it reads less.

One turn may hold several questions, which saves round trips.
Each question gets its own log id (P3.1).

### P2.4 When an executor asks

The executor asks only in three cases:

- The facts contradict the brief.
- The next step needs a decision that the brief does not cover.
- The next step cannot be undone.

In all other cases, the executor continues and lists its assumptions in the report.

Why: every question costs orchestrator context.

### P2.5 Executor states

An executor moves through these states:

```
running -> asking -> running -> ... -> reported
```

Two more states exist:

- `stopped`: the orchestrator ran `subex stop` (P2.8).
- `error`: the turn ended with an ERROR.

`subex send` resumes an executor from `asking`, `reported`, `stopped`, or `error`.

### P2.6 Printed output

A call prints one header line, then the final message of the turn.
The header line has the format `<exec-id> <state> turn <n>`.
It prints nothing else.

Why: the full transcript stays in the state folder, so the orchestrator's context stays small.

### P2.7 Mid-turn steering

The worker watches a mailbox file while the turn runs.

1. `subex send` writes the message to the mailbox when a turn is running.
2. The worker reads the mailbox and calls `client.query(msg)`. The SDK delivers the message after the current tool calls finish.
3. With `--now`, the worker calls `client.interrupt()` first, then sends the message. Use it for a hard redirect.

`subex send` therefore has one meaning for the orchestrator: it steers the executor if a turn is running, and otherwise it starts a new turn.

The worker exits only when two conditions hold:

- the turn result has arrived;
- the mailbox is empty.

One lock per executor covers two steps:

- the worker checks the mailbox, then marks the executor not running;
- `subex send` checks the state, then writes the mailbox.

Why: without the lock, a message that arrives just after the last check of the worker stays stuck in the mailbox.

Mechanism in the worker:

- The worker passes the CLI flag `--replay-user-messages` (through `extra_args`).
  - The CLI echoes each user message, with the uuid that the worker gave it, when it consumes the message.
  - A turn ends only when every message that the worker sent has been echoed and a result has arrived after the last echo.
  - Why: a late steer gets its own result, and after a kill a resumed session can emit an extra empty result first.
- The mailbox is `<state>/<exec>/mailbox.jsonl`. Its entries have the kind `steer` (with a `now` flag) or `stop`. A poller in the worker reads it about every 0.3 s.
- After `--now`, the worker ignores the `error_during_execution` result of the interrupted turn.
- At the end of a turn, the worker holds the per-executor lock from the mailbox check, through the close of the client, until it stores the final state.
  - Why: closing the client can take seconds while the CLI flushes the session file, and a new turn must not resume the session before that.
- If the poller fails, or any other exception happens, the turn ends with ERROR. The state never stays `running`.

Two cases can happen:

- Case A: `subex send` takes the lock first and sees `running`. It writes the mailbox, and the worker finds the message and continues the turn. `subex send` returns at once and prints one line: "queued into the running turn". Only the running call prints the turn result.
  - Why: the harness does not wake the orchestrator twice for one turn.
- Case B: the worker takes the lock first, finds the mailbox empty, marks the executor not running, and exits with its report. Then `subex send` sees `not running` and starts a new turn. It waits for the result of that turn, and it prints that result.

The first output line of `subex send` says which case happened: "queued into the running turn" or "started a new turn".
So the orchestrator knows whether the report that it already has saw the message.

Rule in `protocol.md`: the orchestrator always runs `subex send` in the background, because in case B `subex send` waits for a whole turn.

The user can also run `subex send` from their own terminal, to correct an executor directly.

### P2.8 Stopping an executor

`subex stop` calls `client.interrupt()`.

- The turn ends, and `subagent-executor` writes the result STOPPED and sets the state to `stopped`.
- The session stays resumable, and a later `subex send` continues it with full context.
- A `stop` entry in the mailbox makes the worker call `interrupt()`.
- `stop` waits up to 5 s for the same worker (same pid) to finish.
- Then it kills the worker's process tree (the worker and its `claude` child) and every process that carries the env marker `SUBEX_EXEC=<exec-id>`.
- If the worker runs on another host, `stop` cannot kill it. It says so and leaves the state unchanged.
- A stop wins over waiting steers.
  - Steers that were queued but never delivered (after a stop or an ERROR) are listed in the result text as dropped messages.
- When `stop` had to kill the worker, `stop` stores the result file. `stop` prints the result, and the waiting spawn or send call prints it from the file.

Why: this copies how a Claude Code subagent that the orchestrator stopped with TaskStop can be continued later with SendMessage.

### P2.9 Crash detection

- `exec.json` stores the pid and host of the worker, which runs the turn (P2.1).
- On the same host, the worker is alive if the pid exists.
- On another host, the worker is alive if its heartbeat file `<state>/<exec>/heartbeat` is younger than 15 s.
  - The worker writes the time atomically about every 2 s, and once when the turn starts.
- A record in `running` whose worker is dead shows as `error`.
- A waiting call, `wait`, or `stop` that finds a dead worker ends the turn as an ERROR with the text "the runner had crashed; the turn ended without a result". It kills the processes that carry `SUBEX_EXEC=<exec-id>` (the orphan CLI), empties the mailbox, writes the result file, and stores the state `error`.
- Before the next turn, `send` kills the marked processes too, because the `claude` child outlives a dead worker.

## Commands

```
subex init [--scratch <path>]                         # create a session, print its id, e.g. s3f2
subex sessions                                        # list recent sessions
subex spawn s3f2.A [--backend <name>] [--agent <name>] [--bash-max <duration>] --model <m> "brief"
subex send s3f2.A [--now] "msg"                       # steer if running, else start a new turn (P2.7)
subex wait s3f2.A                                     # wait for the running turn, print its result (P2.1)
subex allow s3f2.A "<permission rule>"                # grant a permission to one executor
subex note s3f2 "fact"                                # add a fact to the shared log
subex status s3f2                                     # one line per executor
subex stop s3f2.A
subex log s3f2.A [-f]                                 # full transcript
subex agents                                          # list available agents (name, source, description)
subex protocol                                        # print protocol.md (the Claude Code skill runs it)
```

- The first output line of `subex send` is "queued into the running turn", or "started a new turn". When the call answered an `asking` executor, the second form ends with "; logged Q7, Q8" (P3.1).
- `--model` is required. `subex spawn` shows an error when it is missing.
- `--backend` is optional. The default is `claude`, the only backend in v1.
- `--agent` is optional.
- `--max-turns` is optional on `spawn` (P4.5).
- `--bash-max <duration>` is optional on `spawn`, for the `claude` backend. The duration is `<positive int><s|m|h|d>`, e.g. `90m`, `13h`, `2d`, at most 999999999 ms.
  - It sets `BASH_MAX_TIMEOUT_MS` for the CLI of the executor, so a foreground Bash call (e.g. a monitor script) can block for hours.
  - `exec.json` stores it as `bash_max_ms`, so every later turn uses the same value. Without it, the runner sets nothing.
  - The monitor script must exit by itself before this limit; at the limit the CLI moves the command to the background and the executor's turn ends.

## P3. Repeated questions

### P3.1 One shared log

Each session has one markdown file, `<state>/log.md`.
Each entry has an id (for example `Q7`), the executor that asked, the question, and the answer.
When one turn holds several questions, each question gets its own log id.

- Each question in a QUESTION result starts with a line `Q:`. Text before the first marker is dropped. With no marker, the whole message is one question.
- Ids are assigned when `send` answers from `asking`. The first output line of `send` then ends with "; logged Q7, Q8".
- Notes get the ids `N1`, `N2`, ...
- Entries are markdown headings: `## Q7 (<exec-id>)` and `## N1 (note)`.

- `subex send` appends the question and the answer each time the orchestrator answers a question. It appends an entry only when the executor was in the `asking` state.
- `subex send` does not log steering messages or follow-ups.
- `subex note` appends a fact that no question started.

Why: only answers to questions are useful to other executors. If a steering message holds a fact that other executors need, the orchestrator adds it with `subex note`.

### P3.2 Executors read the log when they choose

- The executor prompt gives the path of the log.
- Executors read the log with their normal Read tool, when they decide to.

### P3.3 References are plain text

The orchestrator can write "see Q7", "check the log for the data paths", or a full answer.
`subagent-executor` adds no special syntax.

Why: `subagent-executor` only provides a convenient environment, and the models decide how to use it.

### P3.4 Context line in the executor prompt

The executor prompt says:

> An answer given to another executor may come from a different context, which may not apply to your task.

## P4. Executor backend: `claude`

This section and P5 describe the `claude` backend, which is the only backend in v1.
The Agent SDK is the executor side of this backend.
In P4 and P5, "the runner" is the backend code in `runner.py`. It runs inside the worker (P2.1).

### P4.1 Session lifecycle

- The runner passes the `claude` found on `PATH` as `cli_path`, so executors run the same Claude Code version as the user's own sessions. If `PATH` has no `claude`, the SDK uses its bundled binary.
- Each turn opens one `ClaudeSDKClient` in streaming mode. Steering (P2.7) needs streaming mode.
- On the first turn, the runner saves the `session_id` from the init message.
- On later turns, the runner passes `resume=session_id`.
- `subagent-executor` holds one lock file per executor, so two processes never write the same session.
- The runner writes the raw SDK messages to `<state>/<exec>/transcript.jsonl`.

Why the lock: the SDK docs warn that messages can be lost when two processes resume one session.

### P4.2 Result convention

- The executor's final message starts with `QUESTION` or `REPORT`.
- The runner reads the first word. Any other start counts as a REPORT.

Why: plain text needs no structured-output feature and no custom tool.

### P4.3 System prompt and settings

The system prompt has a base, and `subagent-executor` appends its own text to the base.

The base depends on `--agent`:

- Without `--agent`, the base is the SDK's `claude_code` preset.
- With `--agent`, the prompt of the agent replaces the preset. The runner still sends the preset plus the append; the CLI does the replacement, because the runner passes `--agent` as a raw CLI flag.

In both cases, `subagent-executor` appends `executor-protocol.md`. The file holds:

- the executor role: the executor is a "subex executor", it never runs `subex`, and it may use native subagents when the user's CLAUDE.md allows them (P5.3);
- the protocol rules (P2.3, P2.4, P3), the path of the log, and the context line (P3.4);
- the report rules: under about 30 lines, evidence as file:line, the changed files one per line, what the executor did not check, and paths instead of pasted contents;
- the scratch-folder instruction (P6.2).

The runner fills in the log path and the scratch path in `executor-protocol.md` for each executor.

Settings and instructions: the executor loads them like a normal Claude Code session in its working folder.
This covers CLAUDE.md files, settings, hooks, skills, and agents. The runner passes `setting_sources = ["user", "project", "local"]`.

Why: the user keeps one set of rules for every agent, so the tool needs no second, tool-specific rules file.

`subagent-executor` sets these things on purpose, and they differ from a normal session:

- The protocol text is appended to the system prompt (above).
- The runner blocks some tools and the `subex` CLI rules (P5.3).
- The permission mode is `auto`, and a `can_use_tool` callback denies the calls that no rule decided (P4.4).
- `--model` is always passed, and it wins over any `model` setting (P4.5).
- User agents are passed through the SDK, without `model` and `permissionMode` (P5.2).
- `TMPDIR` points to the scratch folder (P6.2).

### P4.4 Permissions

- The permission mode is always `auto`. `subagent-executor` has no flag to change it.
- The user's own allow and deny rules apply as in a normal session. The CLI checks them before it calls the callback. So a call that an allow rule covers runs without a `subex allow` grant, and a deny rule blocks a call even after a grant.
- A `can_use_tool` callback denies any call that the rules and the mode did not decide. Its message tells the executor to ask the orchestrator for the permission, and to name the tool and the exact rule it needs (for example `Bash(git push:*)`).
- When a tool call is blocked, by the auto-mode classifier or by the `can_use_tool` callback, the executor asks the orchestrator in a QUESTION.
- The orchestrator decides, or escalates to the user.
- The orchestrator grants with `subex allow s3f2.A "<rule>"`.
- `subex allow` stores the grants in `<state>/<exec>/allow.json`.
- The runner passes the grants as allowed tools (or settings) on each resume.
- A grant applies from the executor's next turn. `subex allow` prints this.

Why this delay is acceptable: a grant almost always answers a QUESTION, and a QUESTION ends the turn.
Applying a grant inside a running turn would need our own copy of Claude Code's permission-rule matching.

Why `allow` is a separate command: an allow rule such as `Bash(subex send:*)` must never cover a grant. So each grant passes the orchestrator harness's own permission check, if the harness has one.

### P4.5 Model and limits

- `--model` is required on `spawn`.
- `max_turns` defaults to 200 model round trips for each executor turn. `--max-turns` on `spawn` can change it. When the limit is hit, the turn ends with an ERROR.
- The SDK's "turns" are model round trips. They differ from an executor turn in this doc, which is one CLI call.
- There is no cost limit, because the user uses a subscription.

### P4.6 Parallel edits

`subagent-executor` does not stop two executors from editing the same folder.
Running editing executors one at a time is the orchestrator's job.

## P5. Agents

### P5.1 Pass the agent name to the CLI

`subex spawn ... --agent <name>` passes the name to the `claude` CLI's `--agent` flag.

- The SDK has no first-class option for `--agent <name>`. `subagent-executor` passes it with `extra_args={"agent": name}` (evidence: SDK source `subprocess_cli.py:787-795`).
- A test showed that `claude --agent Explore` applies Explore's tool limits.
- The docs say that a non-empty agent prompt replaces the default system prompt. So an agent such as Explore runs with its own prompt and its own tool limits (P4.3).
- `subagent-executor` assumes that the full Claude Code package is installed on the machine.

### P5.2 Where agents come from

- Built-in agents (for example Explore, general-purpose): Claude Code provides them.
- Project agents: Claude Code loads them from `.claude/agents/` in the working folder.
- User agents in `~/.claude/agents/`: `subagent-executor` reads these files and passes them through the SDK option `ClaudeAgentOptions.agents`, a dict of `AgentDefinition`. The SDK sends the dict to the CLI in its initialize request, so `subagent-executor` uses no `--agents` flag.
  - Before `subagent-executor` passes the agents, it removes their `model` and `permissionMode` fields.
  - Why: `--model` is always required (P4.5), and the mode is always `auto` (P4.4).
  - Claude Code also loads these files. A programmatic agent overrides a file agent of the same name (Agent SDK docs, "Subagents"), so the stripped copy wins.

`subex agents` prints the name, the source (built-in, user, project), and the description of each agent.
It lists the built-in agents from a list that the tool keeps, plus the agent files from the search folders.

- `subagent-executor` parses the frontmatter of user agents with PyYAML.
- `tools` can be a list or a comma-separated string.
- `subex spawn --agent` rejects an unknown name.

### P5.3 Fields of an agent profile

- `tools`: decides the executor's tools.
- `model`: `subagent-executor` removes it from user agents (P5.2), because `--model` is required.
- `permissionMode`: `subagent-executor` removes it from user agents (P5.2), because the mode is always `auto`.

The runner blocks harness tools that act outside the executor's task, with `disallowed_tools`: schedules (`CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup`, `RemoteTrigger`), other sessions (`SendMessage`, `ListAgents`, `Workflow`), notifications (`PushNotification`), publishing (`PublishPlugin`, `ShareOnboardingGuide`), and the tools that the orchestrator owns (`AskUserQuestion`, because the executor asks with a QUESTION result; `EnterPlanMode` and `ExitPlanMode`). It also blocks the Bash rules `Bash(subex:*)`, `Bash(subagent-executor:*)` and `Bash(subagent-executor-claude-helper:*)`, so an executor cannot start nested executors. `disallowed_tools` takes permission rules, not only tool names. The rules match the command name, so `uv run subex ...` does not match. That is fine for work on this repo. In SDK sessions the subagent tool is named `Task`, and it stays. The list is `BLOCKED_TOOLS` in `runner.py`.

`subagent-executor` does not remove the `Agent` tool.
An executor may spawn its own native subagents when the user's CLAUDE.md allows them.
An executor never runs `subex`, so it never starts a nested subex executor. `executor-protocol.md` states both rules.

- Such a subagent cannot ask the orchestrator anything. It runs from start to finish.
- `subex log` shows only its final result. Its own transcript is a separate file, and it is rarely needed.

## P6. Session, scratch, helper, packaging

### P6.1 Session identity

- `subex init` creates a session and prints a short id, for example `s3f2`.
- Executor ids carry the session: `s3f2.A`.
- The state folder is `~/.local/state/subagent-executor/<session-id>/`. This doc writes `<state>` for it.
- `subex sessions` lists recent sessions with their start time, working folder, and scratch path.

Why explicit ids: no environment variable of a specific harness is needed. After a context compaction, the orchestrator finds its id again with `subex sessions`.

Why this location: the logs survive reboots and stay outside the repo, so the helper agent can read old logs.

### P6.2 Scratch folder

- With `--scratch`, executor A uses `<scratch>/A/`.
- Without `--scratch`, executor A uses `<state>/scratch/A/`.

For each executor, the runner:

1. adds the folder to the executor's allowed folders;
2. sets `TMPDIR=<scratch>` in the environment of the executor's processes, so tools such as Python `tempfile` use it (the runner also sets `SUBEX_EXEC=<exec-id>`, P2.8, P2.9);
3. tells the executor in its prompt to use the folder instead of its default scratchpad.

Why: the executor's temp files then sit where the orchestrator can read them. The link between the two exists only through `subagent-executor`, so the harness does not do this by itself.

### P6.3 Helper agent

The helper is an agent that fixes problems with `subagent-executor` itself.

Its knowledge is about `subagent-executor` and the Agent SDK.
The Agent SDK part is specific to the `claude` backend.
So the helper belongs to that backend, not to the core and not to an orchestrator adapter.
Each backend ships its own helper, named `subagent-executor-<backend>-helper` (P1).

- The `claude` backend ships `backends/claude/agents/helper.md`, in Claude Code agent format. Its agent name is `subagent-executor-claude-helper`.
- The `claude` backend ships a separate command, `subagent-executor-claude-helper "problem"`.
- Claude Code looks for agent files only in `.claude/agents/` and `~/.claude/agents/`. So the command reads `backends/claude/agents/helper.md`, converts it to JSON, and passes it inline. It runs `claude -p --permission-mode auto --agents '<json>' --agent subagent-executor-claude-helper`.
- The command runs the `claude` that ships with the SDK, so the helper works when the `claude` on `PATH` is broken. If the SDK has no such file, it runs the `claude` on `PATH`.
- Why inline: installation copies nothing into the user's `~/.claude`, and the helper stays inside the tool's own folder.
- `subagent-executor-claude-helper` does not import the runner code of `subagent-executor`, so it works when `subagent-executor` is broken.
- Any orchestrator that has a shell can call `subagent-executor-claude-helper`.
- The helper command fills placeholders in `helper.md` (design doc, source folder, state root, config folder, SDK folder).
- It runs with `--add-dir` for the source folder and the state root.
- The helper is told not to run `subex spawn` or `subex send`.
- The helper command prints the helper session id in a header line.
- `subagent-executor-claude-helper --resume <id> "msg"` continues the same helper session.

The helper:

- knows this design doc, the `subagent-executor` source, the layout of the state folder, and the Agent SDK docs and source;
- returns a diagnosis and a proposed fix, either a temporary workaround or a patch;
- edits files only when the orchestrator tells it to;
- runs on the default model, because the orchestrator trusts its diagnosis without checking.

Why: the helper must work when `subagent-executor` or the SDK is broken.

### P6.4 Packaging

- The CLI is installed with `uv tool install -e .`, so the `subagent-executor` and `subex` commands exist in every shell, together with the helper command `subagent-executor-claude-helper`.
- The core and the backends ship in one Python package. The `claude` backend lives in `subagent_executor/backends/claude/` and holds its own helper agent file (P1, P6.3).
- The wheel includes this design doc as `subagent_executor/docs/design.md`, so the helper can read it in an installed copy (P6.3).
- `subagent_executor/backends/__init__.py` holds no code, and the backend tables live in `backends/registry.py`. So importing the helper loads neither the runner nor the SDK.
- The Claude Code adapter is a plugin that holds only the skill (P1). It lives in `adapters/claude-code/`: `.claude-plugin/plugin.json` and `skills/subagent-executor/SKILL.md`.
- The Antigravity adapter has the same shape. It lives in `adapters/antigravity/`: `plugin.json` and `skills/subagent-executor/SKILL.md`. It is installed with `agy plugin install adapters/antigravity`.
- Other harnesses load `protocol.md` as plain instructions.

## Credentials

By default, executors use the normal Claude Code sign-in.

For long unattended runs, the user can create a long-lived token with `claude setup-token`:

- Store it in `~/.config/subagent-executor/oauth_token`, with `chmod 600`.
- `subagent-executor` reads the file and puts `CLAUDE_CODE_OAUTH_TOKEN` only into the environment of executor processes.
- Never put the token in rc files. An export there reaches every process, including every agent's shell.

## Out of v1

- Non-blocking questions ("I assume X and continue").
- Auto-answer: a Haiku call that matches a new question against the log and answers it from a past entry.
- Plugin agents as executor profiles.
- Git worktrees for parallel editing executors.

## Code layout

- `cli.py`: the commands.
- `executor.py`: turns, states, send, wait and stop. It holds both sides of a turn: the call (`spawn`, `send`) and the worker (`run_worker`).
- `worker.py`: the entry point of the detached worker (P2.1).
- `state.py`: folders, `exec.json`, the log, the mailbox, `allow.json`.
- `records.py`: shared types.
- `procs.py`: liveness, heartbeat, kill, detach.
- `lock.py`: the per-executor lock.
- `transcript.py`: the transcript file.
- `prompts/`: `protocol.md`, `executor-protocol.md`.
- `backends/registry.py`: the backend tables.
- `backends/claude/runner.py`: the runner.
- `backends/claude/profiles.py`: agents.
- `backends/claude/helper.py`: the helper command (P6.3).
- `backends/claude/agents/helper.md`: the helper agent file.

## Verified facts

Measured live with Claude Code CLI 2.1.337 and Agent SDK 0.2.190, with haiku.

- `--append-system-prompt` works together with `--agent`: the agent prompt is the base, the append is added, and the agent's tool limits apply.
- In auto mode, no tested call reached `can_use_tool` (WebFetch, curl, writes outside the folder, git push, sudo). The callback stays as a fallback. Whether a classifier block reaches it is still unknown.
- A session resumes from a new process, with its context, after a normal end, after `interrupt()`, and after a kill.
- SDK option names confirmed: `system_prompt` (preset + append), `setting_sources`, `permission_mode` ("auto"), `resume`, `max_turns`, `model`, `cwd`, `add_dirs`, `env`, `extra_args`, `can_use_tool`, `agents`, `allowed_tools`.
- `--agent` can select an agent that `ClaudeAgentOptions.agents` defines in the same session.
- `--model` wins over the model that an agent sets for itself.
- `claude agents` manages background sessions and does not list agent definitions. So `subex agents` keeps its own list of built-in names.
- A mid-turn `query()` merges into the running turn and gives one result. A message sent after the turn ended gets its own result.
- `interrupt()` ends the turn with a result of subtype `error_during_execution` in about 0.1 s, and the connection accepts a new query.
- A SIGKILL of the Python runner leaves the `claude` child process alive.
