# How subex works: concurrency

Several processes can touch one executor at the same time.
This file lists the rules that must always hold, the mechanisms that keep them, and the races that those mechanisms handle.
`flows.md` shows the steps of each flow.

## Who runs at the same time

- The worker: the detached process that runs a turn (`python -m subagent_executor.worker`). It lives for the whole turn, and `exec.json` stores its pid and host.
- The waiting call: a `spawn` or `send` call that started a turn, or a `wait` call. It reads the disk until the turn ends, and it prints the result.
- Short commands: `send`, `stop`, `note`, `allow`, `status`. They can run at any moment, also from the user's own terminal.
- A worker on another host, when the state folder is shared over NFS.

## Rules that must always hold

1. At most one process runs a turn on one SDK session at a time.
2. A message that `send` reported as "queued" reaches the running turn, or the turn's result lists it as dropped.
3. A turn always ends with a stored final state. The state never stays `running` after the worker has exited.
4. A turn runs to its end whatever happens to the call that started it. The worker has no parent in the call's process tree and no terminal.
5. The text that `spawn` and `send` print for a turn is stored in `results/<n>.txt` before `exec.json` shows the turn as ended. So any call can print it later.

## Mechanisms

- **Per-executor lock** (`<exec>/lock`, `flock`). Every check and change of the state happens under it. The worker also holds it from the last mailbox check, through the close of the SDK client, until it stores the final state.
- **Detached worker**. `procs.py:detach` starts the worker with a double fork and `setsid`. The worker has the parent pid 1 and its own session, so a kill of the call's process group or process tree misses it.
- **Handoff**. Under the lock, the call writes `message.txt` and the heartbeat, launches the worker, and writes `exec.json` with the worker's pid and host. The worker first waits for the lock, and it runs the turn only when `exec.json` names its own pid and host.
- **Result file**. The worker (or the code that ends a dead turn) writes `results/<n>.txt` first, then `exec.json`. A waiting call polls `exec.json` about every 0.3 s and then prints the file.
- **Log lock** (`<session>/log.lock`). `send` and `note` hold it while they number and append log entries.
- **Mailbox**. `send` and `stop` reach a running turn only through `<exec>/mailbox.jsonl`.
- **Echo tracking**. The worker gives each message a uuid, and the CLI echoes the uuid when it uses the message (`--replay-user-messages`). A turn ends only when every sent message was echoed and a result came after the last echo.
- **Liveness check**. On the same host: the worker pid exists. On another host: the heartbeat is younger than 15 s.
- **Process marker**. Every executor process carries `SUBEX_EXEC=<exec-id>`, so subex can find and kill a leftover `claude` process after a crash. A normal kill of the worker also leaves its `claude` child alive.
- **Atomic writes**. `exec.json`, `allow.json`, and `heartbeat` are written to a temp file and then renamed, so a reader never sees half a file.

## Races and what prevents them

| Race | What would go wrong | What prevents it |
|---|---|---|
| `send` arrives just as the turn ends | The steer stays in the mailbox, and nobody reads it. | The lock: either the worker finds the steer (case A), or `send` sees a final state and starts a new turn (case B). |
| A steer arrives after the CLI ended its turn | The CLI starts a new turn whose result the worker never reads. | Echo tracking: the worker waits for the echo of every message and for a result after it. |
| A new turn starts while the old client closes | Two `claude` processes work on one session. Closing can take seconds. | The worker holds the lock until the client has closed and the state is stored. |
| The mailbox poller fails | The worker waits forever, with the state `running`. | The reader and the poller run together; a failure in either ends the turn with ERROR. The core also catches any exception of the turn. |
| The `spawn` or `send` call dies before the handoff | A worker runs a turn that `exec.json` does not show, or two workers run one turn. | The worker runs only when `exec.json` names its own pid and host, and it checks that under the lock. Otherwise it exits. |
| The `spawn` or `send` call dies after the handoff (SIGKILL, SIGTERM, a time limit, a group or tree kill, a switch of the orchestrator harness) | The turn stops, or its result is lost. | The worker is detached, so the turn goes on. It stores the result file, and `subex wait` prints it. |
| A call waits, and a new turn starts | The call prints the result of the wrong turn. | The call remembers the worker pid, the host, and the turn count at its start, and it reads `results/<n>.txt` of its own turn. |
| `stop` and a normal end arrive together | A stop is lost, or a finished REPORT becomes STOPPED. | A stop that arrived first wins, and the result lists the waiting steers as dropped. A stop that arrives after the end keeps the REPORT. |
| `stop` waits, and a new turn starts meanwhile | `stop` kills the new turn. | `stop` remembers the pid and host that it saw first, and acts only on that worker. |
| `send --now` | The error result of the interrupted turn ends the turn too early. | The tracker skips one error result after each `--now`. |
| The worker crashes | The state stays `running`, and the old `claude` process keeps working. | A dead worker shows as `error`. A waiting call, `wait`, or `stop` ends the turn as CRASHED: it kills the processes with the marker and stores `error` and the result file. Before the next turn, `send` kills the marked processes too. |
| The worker runs on another host | The pid check cannot work, and `stop` cannot kill it. | The heartbeat decides liveness. `stop` refuses, says so, and leaves the state unchanged. |
| Two answers or notes at once | Two log entries get the same id. | The log lock. |

## Inside the worker process

- A hook that the worker calls must never take the per-executor lock while the worker already holds it. `flock` on a second file handle blocks even inside one process.
- So the worker stops the poller before the end-of-turn check takes the lock.

## Known gaps

- The worker does not survive a kill of its whole cgroup (a systemd scope, `KillUserProcesses`), a PID-namespace sandbox that kills its members, or a subreaper that kills its descendants. The turn then ends as CRASHED.
- After a crash, `send` case B empties the mailbox, and it drops the queued steers without telling anyone. This is a decision, not a bug: the case is rare, and the orchestrator can send the message again.
- `flock` and the heartbeat across hosts over NFS were never tested. Clock skew between hosts shifts the heartbeat age.
- Two executors that edit the same files are not prevented. The orchestrator must run them one at a time (design P4.6).
