# How subex works: state files

This file lists the files that subex keeps, and what each file holds.
For the exact fields, read `records.py` and `state.py`.
`overview.md` explains why the state folder and the scratch folder are separate.

## State folder

The root is `${XDG_STATE_HOME:-~/.local/state}/subagent-executor/`.

```
<root>/
  <session>/                  one folder per `subex init`, e.g. s3f2/
    session.json
    log.md
    log.lock
    scratch/<name>/           only when the session has no --scratch
    <name>/                   one folder per executor, e.g. A/ for s3f2.A
      exec.json
      transcript.jsonl
      mailbox.jsonl
      allow.json
      heartbeat
      lock
```

### Session files

- **`session.json`**: the session id, the start time, the working folder, and the scratch path.
- **`log.md`**: the shared log of the session. It holds answered questions (`## Q7 (s3f2.A)`) and notes (`## N1 (note)`). Executors read it; `send` and `note` append to it.
- **`log.lock`**: the lock file that `send` and `note` hold while they number and append log entries.

### Executor files

- **`exec.json`**: the executor record: backend, model, agent, working folder, SDK session id, state, turn count, runner pid and host, and the questions that wait for an answer. The core rewrites it whole (through a temp file) under the lock.
- **`transcript.jsonl`**: every raw SDK message, one JSON object per line, plus one `Prompt` line with the message that starts each turn. Steers appear through the CLI's echo of each user message. `subex log` reads it.
- **`mailbox.jsonl`**: the entries that `send` and `stop` leave for a running turn: steers and stops. The runner empties it.
- **`allow.json`**: the permission rules that `subex allow` granted. The runner passes them at the start of every turn.
- **`heartbeat`**: the time of the runner's last sign of life, written about every 2 s. Only a reader on another host uses it.
- **`lock`**: the per-executor lock file. See `concurrency.md`.

## Scratch folder

- Each executor gets one scratch folder for its temp files. The runner sets `TMPDIR` to it.
- With `subex init --scratch <path>`, it is `<path>/<name>/`, inside the orchestrator's own working folder.
- Without `--scratch`, it is `<session>/scratch/<name>/`.

## Config folder

The root is `${XDG_CONFIG_HOME:-~/.config}/subagent-executor/`. Both files are optional.

- **`executor.md`**: the user's rules for executors. It replaces the default `prompts/executor.md`.
- **`oauth_token`**: a long-lived token from `claude setup-token`, with `chmod 600`. The runner passes it only to executor processes.

## Files outside subex

- The SDK and Claude Code keep their own session files in `~/.claude/projects/`. subex does not read or write them; it only passes the session id to resume.
- Project and local Claude Code settings in the executor's working folder load as usual (design P4.3).
