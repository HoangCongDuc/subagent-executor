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
- **Any other agent**: tell it "Run `subex protocol` and follow it". The command prints the full instructions for the orchestrator.

## Use

The orchestrator usually runs these commands, but you can run them yourself too.

```sh
subex init                                   # create a session; prints its id, e.g. s3f2
subex spawn s3f2.A --model sonnet "Find why test_parse fails and fix it"
subex send s3f2.A "1. Yes, keep the old API. 2. Use your default."
```

`spawn` and `send` each run one turn of the executor and print its result.
The result is one of four kinds:

| Result | Meaning | What to do next |
|---|---|---|
| REPORT | The executor finished. | Read the report. |
| QUESTION | The executor needs answers; each question starts with `Q:`. | Answer with `send`. |
| ERROR | The turn failed, for example on a crash. | Fix the cause, or `send` to continue. |
| STOPPED | You stopped the turn. | `send` to continue. |

Other commands:

| Command | What it does |
|---|---|
| `subex send <id> "msg"` | While a turn runs, the executor reads the message after its current step. Add `--now` to interrupt it first. |
| `subex stop <id>` | Stop the running turn. The executor can continue later. |
| `subex note <session> "fact"` | Add a fact to the shared log that every executor reads. |
| `subex allow <id> "<rule>"` | Grant a permission that the executor asked for, from its next turn. |
| `subex status <session>` | Show one line per executor. |
| `subex log <id>` | Show the executor's full transcript (`-f` to follow it). |
| `subex agents` | List the agent profiles that `spawn --agent` accepts. |
| `subex sessions` | List the sessions, newest first. |

State lives in `~/.local/state/subagent-executor/`, outside your repo.

## Learn more

- `docs/overview.md`: how the pieces fit together. Start here.
- `docs/design.md`: the full design and its reasons.
- `docs/development.md`: how to run the tests and how to add a backend.
