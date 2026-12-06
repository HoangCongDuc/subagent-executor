# How subex works: concurrency

Several processes can touch one executor at the same time.
This file lists the rules that must always hold, the mechanisms that keep them, and the races that those mechanisms handle.
`flows.md` shows the steps of each flow.

## Who runs at the same time

- The runner: the `spawn` or `send` process that runs a turn. It lives for the whole turn.
- Short commands: `send`, `stop`, `note`, `allow`, `status`. They can run at any moment, also from the user's own terminal.
- A runner on another host, when the state folder is shared over NFS.

## Rules that must always hold

1. At most one process runs a turn on one SDK session at a time.
2. A message that `send` reported as "queued" reaches the running turn, or the turn's result lists it as dropped.
3. A turn always ends with a stored final state. The state never stays `running` after the runner has exited.
4. One call prints each turn's result: the runner. The one exception is a runner that `stop` killed; then `stop` prints the result.

## Mechanisms

- **Per-executor lock** (`<exec>/lock`, `flock`). Every check and change of the state happens under it. The runner also holds it from the last mailbox check, through the close of the SDK client, until it stores the final state.
- **Log lock** (`<session>/log.lock`). `send` and `note` hold it while they number and append log entries.
- **Mailbox**. `send` and `stop` reach a running turn only through `<exec>/mailbox.jsonl`.
- **Echo tracking**. The runner gives each message a uuid, and the CLI echoes the uuid when it uses the message (`--replay-user-messages`). A turn ends only when every sent message was echoed and a result came after the last echo.
- **Liveness check**. On the same host: the runner pid exists. On another host: the heartbeat is younger than 15 s.
- **Process marker**. Every executor process carries `SUBEX_EXEC=<exec-id>`, so subex can find and kill a leftover `claude` process after a crash.
- **Atomic writes**. `exec.json`, `allow.json`, and `heartbeat` are written to a temp file and then renamed, so a reader never sees half a file.

## Races and what prevents them

| Race | What would go wrong | What prevents it |
|---|---|---|
| `send` arrives just as the turn ends | The steer stays in the mailbox, and nobody reads it. | The lock: either the runner finds the steer (case A), or `send` sees a final state and starts a new turn (case B). |
| A steer arrives after the CLI ended its turn | The CLI starts a new turn whose result the runner never reads. | Echo tracking: the runner waits for the echo of every message and for a result after it. |
| A new turn starts while the old client closes | Two `claude` processes work on one session. Closing can take seconds. | The runner holds the lock until the client has closed and the state is stored. |
| The mailbox poller fails | The runner waits forever, with the state `running`. | The reader and the poller run together; a failure in either ends the turn with ERROR. The core also catches any runner exception. |
| `stop` and a normal end arrive together | A stop is lost, or a finished REPORT becomes STOPPED. | A stop that arrived first wins, and the result lists the waiting steers as dropped. A stop that arrives after the end keeps the REPORT. |
| `stop` waits, and a new turn starts meanwhile | `stop` kills the new turn. | `stop` remembers the pid and host that it saw first, and acts only on that runner. |
| `send --now` | The error result of the interrupted turn ends the turn too early. | The tracker skips one error result after each `--now`. |
| The runner crashes | The state stays `running`, and the old `claude` process keeps working. | A dead runner shows as `error`. Before the next turn, `send` kills the processes with the marker. `stop` does the same and stores `error`. |
| The runner runs on another host | The pid check cannot work, and `stop` cannot kill it. | The heartbeat decides liveness. `stop` refuses, says so, and leaves the state unchanged. |
| Two answers or notes at once | Two log entries get the same id. | The log lock. |

## Inside the runner process

- A hook that the runner calls must never take the per-executor lock while the runner already holds it. `flock` on a second file handle blocks even inside one process.
- So the runner stops the poller before the end-of-turn check takes the lock.

## Known gaps

- After a crash, `send` case B empties the mailbox, and it drops the queued steers without telling anyone. This is a decision, not a bug: the case is rare, and the orchestrator can send the message again.
- `flock` and the heartbeat across hosts over NFS were never tested. Clock skew between hosts shifts the heartbeat age.
- Two executors that edit the same files are not prevented. The orchestrator must run them one at a time (design P4.6).
