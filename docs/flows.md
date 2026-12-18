# How subex works: flows

This file walks through the code for each main flow.
`overview.md` explains the parts and the terms (call, worker, core, backend, state folder, mailbox, lock, turn). `design.md` gives the reasons.

## How to read this file

- Each step names the function that does it as `file.py:function_name`.
- `executor.py`, `state.py`, `procs.py`, `records.py`, `worker.py`, and `cli.py` are in `subagent_executor/`. `runner.py` is in `subagent_executor/backends/claude/`.
- "The lock" means the per-executor file `<exec>/lock`, taken by `lock.py:file_lock`.
- Every command can fail with a `SubexError`. `cli.py:main` then prints `subex: <message>` to stderr and exits 1.
- Paths such as `exec.json` are in `<state folder>/<session>/<exec>/`.

## The states

`exec.json` stores one of `running`, `asking`, `reported`, `stopped`, `error` (`records.py:State`).

Most flows below end in a store step. It is always `executor.py:_conclude`. It calls `executor.py:_store`, which changes the record in five ways:

- it sets `state` (`executor.py:turn_state`);
- it adds 1 to `turns`;
- it sets `pid` and `host` to null;
- it sets `pending_questions` (a list when the state is `asking`, else empty);
- it saves `backend_session_id` from the turn result, when the result has one.

Then `_conclude` writes `results/<n>.txt` (the header line and the text that `spawn` and `send` print), and after it `exec.json`.
The order matters: a crash between the two writes loses no result.

---

## 1. Spawn: the first turn of a new executor

```
orchestrator   subex spawn (the call)        worker (detached)       SDK / CLI     files
    |  spawn s1.A     |                            |                      |            |
    |---------------->| mkdir; take the lock       |                      |            |
    |                 | message.txt, heartbeat --------------------------------------->|
    |                 | detach ------------------->| wait for the lock    |            |
    |                 | exec.json running (worker pid, host) ------------------------->|
    |                 | release the lock           | check exec.json      |            |
    |                 |                            | open client, query ->| init msg   |
    |                 | poll exec.json (0.3 s)     | on_session: save id  |            |
    |                 |                            |<---------------------| result     |
    |                 |                            | results/1.txt, exec.json --------->|
    |                 | read results/1.txt         |                      |            |
    |<----------------| header + text              |                      |            |
```

Steps of the call:

1. `cli.py:cmd_spawn` calls `executor.py:spawn`.
2. `spawn` checks the agent name, if `--agent` is set.
   - It asks `AGENT_LISTS[backend]` for the known agents.
   - An unknown name raises `unknown agent: <name>`.
3. `spawn` creates the executor folder with `mkdir`.
   - The mkdir is the atomic check. If the folder exists, it raises `executor exists: <exec-id>`.
4. `spawn` creates an empty `transcript.jsonl`.
5. `spawn` builds an `ExecRecord`: state `running`, `turns` 0, `cwd`, and no pid or host yet.
6. `spawn` takes the lock and calls `executor.py:_start_turn` with the brief.
7. `_start_turn` writes `message.txt` and the heartbeat (`procs.py:write_heartbeat`).
8. `_start_turn` calls `executor.py:_launch`, which calls `procs.py:detach`:
   - The command is `python -m subagent_executor.worker <exec-id>`. Its working folder is the executor folder, so no project file is on `sys.path`.
   - `PYTHONPATH` gets the parent folder of the package, so the worker can import it.
   - `detach` forks. The middle child calls `setsid`, forks again, reports the pid of the grandchild through a pipe, and exits. The grandchild sets stdin to `/dev/null`, appends stdout and stderr to `worker.log`, closes every other fd, and runs the command.
   - The worker has the parent pid 1 and its own session. A kill of the call's process group or tree does not reach it.
9. `_start_turn` writes `exec.json` (`state.py:write_exec`) with the worker's pid and the host name.
   - The order matters: the heartbeat and the worker pid exist before `exec.json` says `running`, so no reader sees a running record with a dead worker.
10. `spawn` releases the lock and calls `executor.py:_await_turn` with the worker, and with `turns` as it was at the start (0). See steps 22 to 24.

Steps of the worker:

11. `worker.py` calls `executor.py:run_worker`. It takes the lock, so it waits until the call releases it.
12. `run_worker` returns without a turn unless `exec.json` exists, says `running`, and names this process (pid and host).
    - Why: the call may have died before step 9. Then no record names the worker, and it must not run.
13. `run_worker` reads `message.txt`, releases the lock, and calls `executor.py:_run_and_store`.
14. `_run_and_store` creates the scratch folder (`state.py:scratch_dir`) and builds the system prompt text (`executor.py:system_append`).
15. `_run_and_store` calls the backend function `run_turn` from `BACKENDS`, with a `_Turn` object as the hooks.
16. `runner.py:run_turn` calls `asyncio.run(_run(...))`. Any exception becomes a `TurnResult("error", "runner error: ...")`.
17. `runner.py:_run` does the setup:
    - it writes a `Prompt` line into `transcript.jsonl`;
    - it writes the heartbeat again;
    - it builds the SDK options (`runner.py:build_options`). `resume` is null, because there is no session yet;
    - it opens `ClaudeSDKClient` and sends the brief (`runner.py:_send`).
18. `runner.py:_race` runs two tasks at once: the reader `_read` and the poller `_poll`. See flow 3 for the poller.
19. `_read` writes each SDK message into `transcript.jsonl`.
20. On the init message, `runner.py:_track` calls the hook `executor.py:_Turn.on_session`. The hook stores `backend_session_id` in `exec.json` at once, under the lock.
    - Why at once: a killed turn stays resumable.
21. When `runner.py:_Tracker.done` is true, `_read` calls `runner.py:_turn_result`, then the hook `executor.py:_Turn.finish`.
    - With no waiting steer, `finish` keeps the lock and returns an empty list.
    - `_read` returns the result, and `_race` cancels both tasks.
    - The `async with` block closes the client. The lock is still held.
    - `executor.py:_Turn.store` calls `_conclude` and releases the lock. The worker exits.

Steps of the call, while the worker runs:

22. `_await_turn` loops while `_runs_turn` is true: `exec.json` says `running`, with the same pid and host as the worker and the same `turns` as at the start, and the worker is alive (`procs.py:runner_alive`). It sleeps `WAIT_POLL` (0.3 s) between two reads.
23. After the loop, `_await_turn` takes the lock and reads `exec.json` again.
    - If the record still shows this turn as running, the worker is dead. The call ends the turn as a crash (flow 6).
24. `_await_turn` returns the content of `results/<turns + 1>.txt`, and `spawn` prints it.
    - If that file does not exist, a `send` found the dead worker first and started a new turn. The call then returns the header of the current record and the crash text.

Files that change:

| File | Change |
|---|---|
| `message.txt` | the brief |
| `worker.log` | created by `detach`; it stays empty unless the worker itself fails |
| `exec.json` | created with `state: running`, the worker's `pid` and `host`; then `backend_session_id` (step 20); at the end `state`, `turns: 1`, `pid: null`, `host: null`, `pending_questions` |
| `transcript.jsonl` | the prompt, then every SDK message |
| `heartbeat` | written at the start, then about every 2 s while the poller runs |
| `results/1.txt` | the header line and the text, written before the final `exec.json` |

Printed output (`executor.py:_header` and `_conclude` write the file, `_await_turn` returns it):

```
s1.A reported turn 1
<final message of the executor>
```

- The header line is `<exec-id> <state> turn <n>`.
- `spawn` prints nothing before the turn ends.
- If the result had dropped steers, the text ends with a `Dropped messages:` list (see flow 5).
- Killing `spawn` does not stop the turn. `subex wait s1.A` prints the same text later (flow 8).

---

## 2. Question and answer

A turn that ends in `asking`, then `send` with the answer.

```
orchestrator     subex (spawn/send)         worker            files
    |                   |                      |                 |
    |  [turn 1 ends]    |  turn_state: text starts with QUESTION |
    |                   |  _store: asking, pending_questions --->| exec.json
    |<-- "s1.A asking turn 1" + question text                    |
    |                                                            |
    |  send s1.A "answer"                                        |
    |------------------>| lock; effective_state = asking         |
    |                   | log_answers ---------------------------> log.md  (Q1, Q2)
    |                   | clear pending, state running --------->| exec.json
    |<-- "started a new turn; logged Q1, Q2"                     |
    |                   | _start_turn(message=answer) --------->| (new turn, resume)
    |<-- header + text of turn 2                                 |
```

Steps, first turn (the question):

1. The turn runs as in flow 1, up to step 21.
2. `executor.py:_store` calls `turn_state`. The state is `asking` when the text matches `\W*QUESTION\b`, which means that the first word is `QUESTION`. Otherwise it is `reported`.
3. For `asking`, `_store` calls `executor.py:split_questions` and saves the list in `pending_questions`.
   - The text splits on each line that starts with `Q:`. Every piece starts with its `Q:` marker.
   - Text before the first marker is dropped.
   - With no marker, the whole text is one question.
4. The call prints `<exec-id> asking turn <n>`, then the full text of the executor's message. It reads them from `results/<n>.txt`.

Steps, the answer (`send`):

5. `cli.py:cmd_send` calls `executor.py:send`.
6. `send` takes the lock and reads `exec.json`.
7. `executor.py:effective_state` returns `asking`. This is not `running`, so this is case B (see flow 3).
8. `send` calls `state.py:log_answers`.
   - It writes one body for each pending question: the question text, a blank line, then `Answer: <message>`. All questions get the same answer.
   - `state.py:append_log_entries` takes `log.lock` and counts the existing headings with the prefix `Q`. The new ids continue that count (`Q1`, `Q2`, ...).
   - Each entry is `## <id> (<exec-id>)`, a blank line, the body, and a blank line.
9. `send` empties the mailbox (`state.py:take_mail`).
10. `send` sets `state: running` and `pending_questions: []`, and calls `_start_turn` with the answer. `_start_turn` writes `message.txt` and the heartbeat, starts a worker, and writes `exec.json` with the worker's pid and host (flow 1, steps 7 to 9).
11. `send` releases the lock and prints one line:
    - `started a new turn; logged Q1, Q2` when ids exist;
    - `started a new turn` otherwise.
12. `send` calls `_await_turn` and prints the result of the new turn, as `spawn` does. The worker passes `resume=<backend_session_id>`, and the answer is the new user message.

Example of one log entry in `log.md`:

```
## Q1 (s1.A)

Q: which database?
options: ...

Answer: use sqlite

```

Files that change:

- `log.md`: one new `Q` entry for each pending question. Only an answer from `asking` is logged. `send` in the other states writes no entry (design P3.1).
- `exec.json`: as in the steps above, then the store step of the new turn.

---

## 3. Steering: case A and case B

`send` has one meaning: steer a running turn, or start a new turn (design P2.7).
The lock and the state decide which one.

```
orchestrator      subex send              worker (other process)       files
    | send s1.A "x"    |                        |                          |
    |----------------->| lock                   |                          |
    |                  | state == running?      |                          |
    |                  |  yes (case A):         |                          |
    |                  |   append_mail steer -------------------------> mailbox.jsonl
    |<-- "queued into the running turn"         |                          |
    |                  |                        | _poll (0.3 s): take_mail |
    |                  |                        | _apply: client.query(x)  |
    |                  |  no (case B):          |                          |
    |                  |   new turn (see flow 2)|                          |
```

### The decision in `send`

1. `executor.py:send` takes the lock, then reads `exec.json`.
2. `effective_state` returns `running` only when the record says `running` and the worker is alive (`procs.py:runner_alive`).
3. If the state is `running`, this is case A. `send` appends one line `{"kind": "steer", "text": ..., "now": false}` to `mailbox.jsonl` (`state.py:append_mail`), and prints `queued into the running turn`. The command exits at once.
4. Any other state is case B. `send` starts a new turn, as in flow 2, and prints `started a new turn`.

### Why the lock decides

The worker ends a turn under the same lock.
This makes the two cases the only two outcomes. See `concurrency.md` for the full list of races.

1. `runner.py:_read` sees that the turn is over, and calls the hook `executor.py:_Turn.finish`.
2. `finish` takes the lock, then reads and empties the mailbox (`state.py:take_mail`).
3. If it finds steers (and no stop), `finish` returns them and releases the lock. This is case A. `_read` sends each steer with `_send`, and the turn continues.
4. If the mailbox is empty, `finish` stores the result and keeps the lock (`lock.pop_all()`). The lock stays held while the backend closes the client.
5. `_Turn.store` writes the final state and releases the lock.
6. A `send` that waits on the lock now gets it. It reads a state that is not `running`, so it is case B.

So a steer is never lost:

- if `send` gets the lock before `finish`, `finish` finds the steer in the mailbox;
- if `send` gets the lock after `finish`, the state is final, and `send` starts a new turn.

### Case A in the worker (a steer that arrives mid-turn)

1. `runner.py:_poll` wakes every 0.3 s (`POLL_SECONDS`).
2. About every 2 s, `_poll` also writes the heartbeat.
3. `_poll` calls the hook `executor.py:_Turn.take_mail`, which reads and empties the mailbox under the lock.
4. For each entry, `runner.py:_apply` registers the message in the tracker (`_Tracker.expect`) before the first `await`.
   - Why before: `_read` must not end the turn between the take and the send.
5. `_apply` calls `_send`, which calls `client.query` with a message uuid.
6. The CLI echoes the message (flag `--replay-user-messages`). `_Tracker.observe` removes the uuid from `unechoed`.
7. The turn ends only when every sent message was echoed and a result came after the last echo (`_Tracker.done`).

### Output of the two commands in case A

- The `send` command prints `queued into the running turn` and exits.
- The original `spawn` or `send` call still waits, and it prints the header and the final result. This `send` does not wait for the turn.
- `subex wait` prints the same result, from `results/<n>.txt` (flow 8).

### Case B output

- The `send` command prints `started a new turn` (with `; logged ...` when it answered questions). When the new turn ends, it prints the header and the result.

Files that change:

- Case A: `mailbox.jsonl` only. The worker empties it within about 0.3 s.
- Case B: `exec.json` (running, the new worker's pid and host), `message.txt`, `heartbeat`, `mailbox.jsonl` (emptied).

---

## 4. `send --now`

`--now` interrupts the running turn first, then delivers the message (design P2.7).

```
orchestrator     subex send --now        worker                 SDK / CLI
    | send --now "x"    |                    |                       |
    |------------------>| lock, running      |                       |
    |                   | mail: steer,now=true                       |
    |<-- "queued into the running turn"      |                       |
    |                   |                    | _poll -> _apply       |
    |                   |                    | tracker.redirect      |
    |                   |                    | client.interrupt() -->| ends turn: error result
    |                   |                    | _send(x) ------------>| new turn
    |                   |                    |<----------------------| echo of x, result
```

Steps:

1. `executor.py:send` runs the same decision as in flow 3. It writes `{"kind": "steer", "text": ..., "now": true}` into the mailbox.
2. The command prints the same line as case A: `queued into the running turn`.
3. `runner.py:_poll` takes the entry. `runner.py:_apply` sees `now` is true.
4. `_apply` calls `_Tracker.redirect`:
   - it forgets every message that was not echoed yet (`supersede`);
   - it adds 1 to `interrupted`, because the interrupted turn will give one error result;
   - it registers the new message.
5. `_apply` calls `client.interrupt()`, then `_send` with the new message.
6. The interrupted turn ends with a result of subtype `error_during_execution`. `_Tracker._superseded` skips it and subtracts 1 from `interrupted`.
   - Any other result (for example `success`) resets `interrupted` to 0, because the interrupted turn ended by itself.
7. The turn continues with the new message. It ends as in flow 1.

If the state is not `running`, `--now` has no effect: `send` starts a new turn (case B).
If the turn is over while the steer is in the mailbox, `_read` sends the steer with no interrupt (the code comment says that `now` has nothing to interrupt then).

Files that change: `mailbox.jsonl`, `transcript.jsonl`. No other file differs from case A.

---

## 5. Stop

`cli.py:cmd_stop` calls `executor.py:stop`. `stop` calls `executor.py:_stop`, then prints.

```
orchestrator     subex stop                worker                   files
    | stop s1.A      |                         |                        |
    |--------------->| lock; state running?    |                        |
    |                |  append_mail stop ------------------------> mailbox.jsonl
    |                | _wait_not_running       | _poll: take_mail       |
    |                | (poll exec.json, 5 s)   | _apply: interrupt      |
    |                |                         | result -> finish       |
    |                |                         | _store: stopped ---> exec.json
    |                |<-- state is stopped ----|                        |
    |<---------------| header + "STOPPED"      | prints header + STOPPED|
```

### 5a. Normal path (the worker sees the stop entry)

1. `_stop` takes the lock and reads `exec.json`.
   - If the state is not `running`, `_stop` returns nothing. `stop` prints only the header (for example `s1.A reported turn 2`).
2. The worker is alive, so `_stop` appends `{"kind": "stop"}` to the mailbox and releases the lock.
3. `_stop` calls `_wait_not_running`. It polls `exec.json` every `STOP_POLL` (0.1 s), for at most `STOP_WAIT` (5 s), while the same worker (same pid and host) still runs the turn.
4. In the worker, `runner.py:_poll` takes the entry. `_Turn._admit` sets `stopping` in the core object.
5. `runner.py:_apply` sets `tracker.stopping`, calls `supersede`, and calls `client.interrupt()`.
   - Later steers are ignored in the worker. The core lists them as dropped.
6. The interrupted turn gives an error result. `runner.py:_turn_result` maps it to `TurnResult("stopped", "STOPPED", ...)`, because `stopping` is true and the subtype is not `success`.
7. `_read` calls `_Turn.finish` with `force=True`. The result is final, and the waiting steers move to `dropped`.
8. `_Turn.store` calls `_conclude`. It writes `results/<n>.txt` (the header and `STOPPED`, plus the dropped list) and `state: stopped`. The waiting `spawn` or `send` call prints that file.
9. `_wait_not_running` sees that the turn is over. `_stop` calls `_kill_runner`, which finds the state not `running` and returns nothing.
10. `_stop` returns `STOPPED` because the state is `stopped`. `stop` prints:

```
s1.A stopped turn 1
STOPPED
```

If the turn ended in another way during the wait (for example the executor reported first), the state is not `stopped`, and `stop` prints only the header.

### 5b. Kill fallback (the worker does not stop in 5 s)

1. `_wait_not_running` times out.
2. `executor.py:_kill_runner` takes the lock and reads `exec.json` again.
   - If the state is not `running`, or the pid or host changed (a newer turn), it returns nothing.
3. The worker is alive on this host, so `_kill_runner` calls `procs.py:kill_tree(pid)`. It sends SIGKILL to the worker and all its descendants.
4. `_kill_runner` calls `executor.py:_end_dead_turn` with `TurnResult("stopped", "STOPPED", None)`:
   - `procs.py:kill_marked` kills every process whose environment holds `SUBEX_EXEC=<exec-id>`. This reaches the CLI, which outlives its worker (`kill_tree` already hits the CLI, as a child of the worker, and the marker catches what it missed);
   - `state.py:take_mail` empties the mailbox, and the steers in it become the dropped list;
   - `_conclude` writes `results/<n>.txt` and then `state: stopped`.
5. `stop` prints the header, then `STOPPED` and the `Dropped messages:` list, if any.
6. The killed worker prints nothing. The waiting `spawn` or `send` call sees the end of the turn, and it prints `results/<n>.txt`. So `stop` and that call print the same result (design P2.8).

### 5c. A worker on another host

`stop` cannot send a signal across hosts.

1. `_stop` writes the stop entry. A live worker on the other host reads the mailbox through the shared folder, so it can still stop by itself (flow 5a).
2. If the worker does not stop in 5 s, `_kill_runner` finds that it is alive (`runner_alive` checks that the heartbeat is younger than 15 s) and that `host` differs from this host.
3. `_kill_runner` raises `the runner on host <host> could not be stopped from here`.
4. `cli.py:main` prints `subex: the runner on host <host> could not be stopped from here` to stderr and exits 1. Nothing prints on stdout.
5. The state does not change. The stop entry stays in the mailbox.

If the heartbeat goes stale during the wait, `_kill_runner` treats the worker as dead. It skips the kill and stores `stopped` through `_end_dead_turn`.

### 5d. A crashed worker

1. In step 1, `_stop` sees `state: running` but `procs.py:runner_alive` is false.
2. `_stop` calls `_end_dead_turn` with `TurnResult("error", CRASHED, None)` at once, under the lock. It writes no stop entry and does not wait.
3. `_end_dead_turn` kills the marked processes, empties the mailbox, and stores `state: error` and `results/<n>.txt`.
4. `stop` prints:

```
s1.A error turn 1
the runner had crashed; the turn ended without a result
```

The dropped steers, if any, follow in a `Dropped messages:` list.

Files that change in flow 5:

- `mailbox.jsonl`: gets the stop entry in 5a, 5b, and 5c. It is emptied in 5a, 5b, and 5d.
- `exec.json`: `state` is `stopped` (5a, 5b) or `error` (5d); `turns` +1; `pid` and `host` null. The state does not change in 5c.
- `results/<n>.txt`: written in 5a, 5b, and 5d.

---

## 6. Crash and resume

A worker can die without a store step, for example after SIGKILL, a cgroup kill, or a power loss.
Then `exec.json` still says `running`, and the `pid` and `host` of the dead worker.
A worker that cannot start (for example, it cannot import the package) dies at once, and its `worker.log` holds the error.
A death of the `spawn` or `send` call is not a crash: the worker goes on (flow 1).

### How the code detects a dead worker

`executor.py:effective_state` runs on each read of the state (`send`, `status`, and the header line). The call that waits for a turn, `wait`, and `stop` check it too.
It returns `error` when the record says `running` and `procs.py:runner_alive` is false.

- `runner_alive` returns false when `pid` is null.
- Same host: it returns whether the pid exists (`procs.py:pid_exists`, which uses `os.kill(pid, 0)`).
- Other host: it returns whether `heartbeat` holds a time that is younger than 15 s (`procs.py:heartbeat_fresh`). It reads the file content, not the mtime, because NFS caches attributes.

`effective_state` does not change `exec.json`. Only the printed state changes:

```
$ subex status s1
s1.A	error	0	sonnet	2026-01-01T10:00:00+00:00
```

(Columns are separated by a tab: id, state, turns, model, updated. See `executor.py:status_lines`.)

### Who ends a dead turn

The first of these takes the lock and finds the dead worker:

- the waiting `spawn` or `send` call, in `_await_turn` (flow 1, step 23);
- `subex wait` (flow 8), which uses `_await_turn` too;
- `subex stop` (flow 5d).

Each of them calls `executor.py:_end_dead_turn` with `TurnResult("error", CRASHED, None)`. It kills the marked processes, empties the mailbox, writes `results/<n>.txt`, and stores `state: error`.
The result text is `the runner had crashed; the turn ended without a result`, followed by a `Dropped messages:` list when the mailbox held steers.
The later callers find the stored result and print it.

### What `send` does

```
orchestrator     subex send               files / processes
    | send s1.A "go on"  |
    |------------------->| lock
    |                    | effective_state -> error (record.state is running)
    |                    | kill_marked --------> kills the orphan CLI
    |                    | take_mail ----------> mailbox emptied, entries lost
    |                    | _start_turn: new worker, exec.json running, new pid and host
    |<-- "started a new turn"
    |                    | _await_turn: wait for the new worker
```

1. `executor.py:send` takes the lock. `effective_state` returns `error`.
2. The record still says `running`, so `send` calls `procs.py:kill_marked(exec-id)`.
   - It scans `/proc/<pid>/environ` and sends SIGKILL to each process of this user that has `SUBEX_EXEC=<exec-id>`.
   - Why: the CLI outlives its worker, and it must not write to the session while the new turn resumes it.
   - `kill_marked` skips its own pid.
3. `send` calls `state.py:take_mail`. The entries that the dead worker left belong to no turn, so `send` drops them. It does not list them.
4. `send` sets `state: running` and calls `_start_turn`: a new heartbeat, a new worker, and `exec.json` with the new worker's pid and host.
   - It does not log answers, because the state was `error`, not `asking`.
5. `send` prints `started a new turn`, then waits for the turn and prints its result.
6. A call that still waited for the dead turn finds a new turn in `exec.json`, and no result file for its own turn. It prints the header of the current record and the crash text.

If the stored state is `error` (the worker stored an error), `kill_marked` is not called. The CLI is already gone because the worker closed it.

### How the session resumes

1. The record keeps `backend_session_id`. The worker stored it at the init message (flow 1, step 20), so it exists even after a crash in the first turn that got past the init.
2. `runner.py:build_options` passes `resume=record.backend_session_id`.
3. If the session id is null (the crash came before the init message), the new turn starts a new session. This is the same code path as a first turn.
4. `_Tracker` counts the user message echo and the result as in flow 1. The resumed CLI can emit an extra result first. The tracker needs a result after the echo, so it ignores that one (design P2.7).
5. The turn ends, and `_store` adds 1 to `turns`. The crashed turn did not add 1 to `turns`.

Other crash causes that end in `error` without a crash of the process:

- `runner.py:run_turn` catches an exception and returns `TurnResult("error", "runner error: <e>", session_id)`.
- `executor.py:_run_and_store` catches an exception from the backend with the same text.
- `_Turn.store` calls `finish(fallback, force=True)` when the backend never called `finish`.
- If `_read` finds no result, it returns `the turn ended without a result`.

In these cases the worker stores the state `error` and `results/<n>.txt`, the waiting call prints `<exec-id> error turn <n>` and the error text, and the next `send` starts a new turn with no kill step.

---

## 7. Permission grant

A blocked call -> QUESTION -> `subex allow` -> `send` (design P4.4).

```
executor(CLI)     worker/SDK              orchestrator           subex allow / send
    | tool call blocked |                       |                       |
    |------------------>| deny_call: DENY_MESSAGE                       |
    |<------------------|  (or auto classifier blocks)                  |
    | ends turn with QUESTION (tool + rule)     |                       |
    |------------------>| asking, prints question                       |
    |                   |---------------------->| decides               |
    |                   |                       | allow s1.A "Bash(git push:*)"
    |                   |                       |---------------------->| allow.json
    |                   |                       | send s1.A "go ahead"  |
    |                   |                       |---------------------->| new turn
    |  call passes      |<- allowed_tools from allow.json               |
```

Steps:

1. The CLI runs in permission mode `auto` (`runner.py:build_options`).
2. A call that the rules and the mode do not decide reaches the callback `runner.py:deny_call`.
   - It returns `PermissionResultDeny` with `DENY_MESSAGE`, and `interrupt=False`.
   - The message tells the executor not to retry, and to end its turn with a QUESTION that names the tool and the exact rule, for example `Bash(git push:*)`.
   - A call that the auto-mode classifier blocks follows the same path from the executor's side.
3. The executor ends its turn with a QUESTION. The turn ends in `asking` (flow 2).
4. The orchestrator runs `subex allow s1.A "Bash(git push:*)"`.
   - `cli.py:cmd_allow` calls `executor.py:allow`.
   - `allow` calls `state.py:add_allow`. It takes the lock, reads `allow.json`, and writes the list again with the new rule (atomic, through `allow.json.tmp`). A rule that is in the list already stays once.
   - `allow` does not read the state of the executor. It prints:

```
granted Bash(git push:*) to s1.A; applies from its next turn
```

   - An unknown executor gives `subex: unknown executor: s1.A` on stderr, exit 1.
5. The orchestrator runs `subex send s1.A "go ahead"`. This logs the answer and starts a new turn (flow 2).
6. In the new turn, `runner.py:_run` calls `state.py:read_allow`, and `build_options` passes the rules as `allowed_tools`.
7. The CLI now allows the call, so the executor can retry it.

Files that change: `allow.json` (a JSON list of rule strings), then the files of flow 2.

Why a grant does not apply to a running turn: the worker reads `allow.json` once, when it builds the options at the start of the turn (design P4.4).

---

## 8. Wait: read the result of a turn from disk

`subex wait <exec-id>` prints what `spawn` and `send` print for a turn (design P2.1).
Use it after the call that started the turn died, after a loss of context, or after a switch of the orchestrator harness.

Steps (`cli.py:cmd_wait` calls `executor.py:wait`):

1. `wait` takes the lock, reads `exec.json`, and releases the lock. An unknown executor gives `subex: unknown executor: <exec-id>`.
2. The record says `running` (also when the worker is dead):
   - `wait` calls `_await_turn` with the pid and host in the record and with `turns` of the record, as in flow 1, steps 22 to 24.
   - A dead worker ends the turn as a crash (flow 6).
   - `wait` prints the content of `results/<turns + 1>.txt`.
3. The record says anything else (`asking`, `reported`, `stopped`, `error`): `wait` prints `results/<turns>.txt`, the last result.
4. If that file does not exist (a new executor has no turn yet), `wait` raises `<exec-id> has no result yet`. `cli.py:main` prints it as `subex: <message>` on stderr and exits 1.

Files that change: none, except the crash path in step 2.
