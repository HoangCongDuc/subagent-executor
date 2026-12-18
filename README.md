# subagent-executor (`subex`)

Let your main AI agent hand work to helper agents, and talk with them while they work.

## Why

In a long session, an AI agent fills its context with file contents, search results, and command output.
When the context is full, the agent forgets early details, and the conversation must start over.

subex splits the work between two roles:

- The **orchestrator** is the main agent. It talks with you, plans, and decides. Its context stays small, so one conversation can last a long time.
- The **executors** are helper agents. They read files, run commands, and edit code. They fill their own context, and they send back only a short result.

Two features make subex different from a plain "start a subagent and wait" tool:

1. **Any agent can be the orchestrator.** subex is a command-line tool, so any agent that can run a shell command can use it: Claude Code, Codex, another harness, or you in a terminal.
2. **The conversation goes both ways.** When an executor is unsure, it stops and asks a question instead of guessing. The orchestrator answers, and the executor continues with its full context. The orchestrator can also steer or stop an executor while it works. A shared log keeps the answers, so the same question is not asked twice.

```
you  <->  orchestrator (any agent)
              |   ^
   spawn/send |   | REPORT or QUESTION
              v   |
         executor A, executor B, ...   (Claude Agent SDK)
```

## Requirements

- Python 3.10 or newer, and [uv](https://docs.astral.sh/uv/).
- Claude Code, signed in. Executors run on the Claude Agent SDK and use the same account.

## Install

```sh
uv tool install git+https://github.com/HoangCongDuc/subagent-executor
```

This installs three commands: `subex`, its long name `subagent-executor`, and `subagent-executor-claude-helper` (a debugging helper).

To upgrade later, run `uv tool upgrade subagent-executor`.

Optional: to give executors their own login, run `claude setup-token`, save the token in `~/.config/subagent-executor/oauth_token`, and run `chmod 600` on that file.

## Connect your orchestrator

- **Claude Code**: install the plugin once. Its skill tells Claude how to use subex. Inside Claude Code (version 2.1.275 or later), run:
  ```
  /plugin install subagent-executor --marketplace HoangCongDuc/subagent-executor
  ```
  Or, from a shell:
  ```sh
  claude plugin marketplace add HoangCongDuc/subagent-executor
  claude plugin install subagent-executor@subagent-executor
  ```
- **Antigravity**: install the plugin from a local copy of this repository. Its skill tells Antigravity how to use subex. From a shell, in the repository folder, run:
  ```sh
  agy plugin install adapters/antigravity
  ```
  `agy plugin install` takes a local directory, so clone this repository first if you do not have it.
- **Any other agent**: add this line to the agent's instruction file (for example `AGENTS.md`): "When you delegate work, run `subex protocol` and follow it." The command prints the full instructions for the orchestrator.

## Use

The orchestrator is not a new program that you run. It is the agent session that you already work with, for example Claude Code. subex lets that session start executors and talk with them, and "orchestrator" is only the name of its role.

So keep talking with your session as usual, and ask it to delegate, for example: "Use subex executors for this task."
To make delegation the default, say so in the orchestrator's instruction file (`CLAUDE.md`, `AGENTS.md`), for example: "Delegate tasks that need tool calls to subex executors."
Executors read the same instruction files, so mark the rules that only the orchestrator should follow, for example under a heading "If you are the orchestrator". Each executor's prompt tells it that it is a subex executor.

What happens then:

1. The orchestrator starts executors, and gives each one a short brief and a model.
2. An executor may come back with questions. The orchestrator answers them, and it asks you when a decision is yours.
3. The orchestrator can steer or stop an executor while it works.
4. Each executor ends with a short report. The orchestrator reads it and tells you the outcome.

To watch the executors yourself:

- `subex sessions` lists the sessions, newest first.
- `subex status <session>` shows one line per executor.
- `subex wait <executor-id>` waits for a running turn and prints its result.
- `subex log <executor-id> -f` follows an executor's transcript.

A turn runs in a detached worker process, so it keeps running when the orchestrator's command is killed or its harness changes.
State lives in `~/.local/state/subagent-executor/`, outside your repo.

## Learn more

- `docs/overview.md`: how the pieces fit together. Start here.
- `docs/design.md`: the full design and its reasons.
- `docs/development.md`: how to run the tests and how to add a backend.
