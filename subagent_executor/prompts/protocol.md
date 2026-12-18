# Delegating work with subex

`subex` (full name `subagent-executor`) runs executor agents for you.
You are the orchestrator: you plan, decide, and talk with the user, and executors do the work that fills context.
Executors can ask you questions, and you answer them with one short message.

## Run commands in the background

`spawn` and `send` each start one executor turn, wait for it, and exit when the turn ends.
Always run them in the background if your harness can notify you when a command exits.
If it cannot, run them in the foreground and wait.

The turn runs in its own process, not in the call.
If the call dies, the turn keeps running. See "Recover after a lost call".

## Start

1. Run `subex init` once per session. It prints a session id, for example `s3f2`. Keep it.
2. After you lose your context, run `subex sessions` to find the id again.
3. Spawn an executor. You choose its id: the session id, a dot, and a letter.
   `subex spawn s3f2.A --model <model> "brief"`
4. `--model` is required. Choose the cheapest model that can do the task.
5. The brief can be short. The executor asks you when it needs more.
6. Add `--agent <name>` to use an agent profile. `subex agents` lists the names, their source, and their descriptions.
7. For an executor that must watch a long job, such as an experiment, add `--bash-max <duration>`, for example `--bash-max 13h`.
   The format is `<positive int><s|m|h|d>`. The limit is about 11.5 days.
   Brief the executor to run its monitor script in the foreground, as a blocking Bash call, in a loop.
   You then sleep until the executor ends its turn with a REPORT or QUESTION.
   - The monitor script must exit by itself before the `--bash-max` limit.
     Brief the executor to set the Bash call's timeout above the script's longest wait.
     At the limit, the CLI moves the command to the background and the executor's turn ends, which wakes you.
   - Do not let the executor run the monitor in the background. Waiting for a background command ends its turn and wakes you.

## Read the result

Each call prints one header line, `<exec-id> <state> turn <n>`, then the final message.
The message is one of four results:

- REPORT: the executor finished. Read the report and its assumptions.
- QUESTION: the executor needs an answer. Each question starts with a line `Q:`.
- ERROR: the turn failed, for example a crash or the turn limit. Read the message, then decide: `send` to continue, or fix the cause.
- STOPPED: you stopped the turn. The executor stays resumable.

After any result, `send` continues the same executor with its full context.

## Answer questions

Reply with `subex send s3f2.A "answer"`.

- Answer every Q in one message, and number your answers to match.
- "Use your default" is a valid answer. Each question has a recommended default.
- `send` logs each question and its answer in the shared log with an id, for example Q7.
- Executors read the log. So you can write "see Q7" instead of repeating an answer.
- If you learn a fact that other executors need, run `subex note s3f2 "fact"`.
  `send` does not log steering messages or follow-ups, so `note` is the way to share such facts.
- The log is plain text. An answer written for one executor may not fit another, so refer to it only when the context matches.

## Steer a running executor

`subex send s3f2.A "msg"` works in any state. The executor sees the message after its current tool calls finish.
Add `--now` to interrupt the current work first. Use it only for a hard change of direction.

The first output line says what happened:

- "queued into the running turn": the running turn got your message. `send` returns at once. The report of the running call will cover the message.
- "started a new turn": the executor was idle, and `send` started a new turn and prints its result when the turn ends. When it answered questions, the line adds "; logged Q7, Q8".

With "queued", wait for the running call to exit; its result covers your message.
One exception: when the turn ends with ERROR or STOPPED, a queued message may never reach the executor.
The result then ends with "Dropped messages:" and lists them. Send them again if you still need them.
With "started a new turn", a report that you got earlier did not see your message; the new result does.

## Recover after a lost call

Do this after a `spawn` or `send` call died, after you lost your context, or after you switched harness.

1. Run `subex status s3f2`. It shows one line per executor.
2. For each executor with the state `running`, run `subex wait s3f2.A` in the background.
   It blocks until the turn ends, then prints what `spawn` and `send` print.
3. `subex wait` on an idle executor prints its last result.
   Use this to read a result that you missed.
4. `subex wait` exits with an error when the executor has no result yet.

## Permissions

A blocked tool call comes back as a QUESTION that names the rule.

1. Decide whether the rule is safe, or ask the user when it is not clear.
2. Run `subex allow s3f2.A "<rule>"`. Run it yourself, as a separate command, so that your own permission check can see it.
3. The grant applies from the next turn. So run `send` after it, to continue the executor.

## Other commands

- `subex status s3f2`: one line per executor. Use it to see who is running.
- `subex wait s3f2.A`: wait for the running turn and print its result. See "Recover after a lost call".
- `subex stop s3f2.A`: stop the running turn. The executor stays resumable.
  When the turn does not stop within a few seconds, `stop` kills its process.
  `stop` prints the result, and the waiting `spawn` or `send` call prints it too.
- `subex log s3f2.A`: the full transcript. It is large. Read it only when you need it, for example to debug a bad result.

## Parallel executors

`subex` does not stop two executors from editing the same files.
You must run editing executors one at a time, or give them separate files.
Read-only executors can run in parallel.

## When subex misbehaves

Run `subagent-executor-claude-helper "problem"` with a short description of what you ran and what you saw.
It prints a header line with a session id, then a diagnosis and a proposed fix.
Continue the same helper session with `subagent-executor-claude-helper --resume <id> "message"`.
The helper edits files only when you tell it to.
