# Design note: a killable coding repair worker

**Status:** design only, nothing in this note is implemented. It answers the open points of [issue 22](https://github.com/ahmedjawedaj/decisionbound/issues/22) so that the code can follow. Decisions that need the owner are marked **Open**.

## The gap

`dbound workflow serve --contained` runs the offline `prepare` task in a child process that can be killed at a deadline, on cancel and after a coordinator crash ([Worker containment](worker-containment.md)). `CodingRepairWorker` still runs `run_repair_session` inside a supervisor thread. A thread cannot be killed, so a repair attempt that hangs in a model call, a Git command or a test run cannot be stopped from outside the process. The Docker test runner has its own per command timeout, which does not help while Python itself is stuck.

## Rules that stay as they are

- A started but unfinished coding run is never replayed automatically ([Repair loops](repair-loops.md)). A lease lost on a `code` task is still blocked as `unknown_write_outcome`.
- A passing test alone never reports task completion ([Agent execution](agent-execution.md)).
- Results carry no lease credentials and no worker-provided completion claim. The host decides.
- No model, network or write permission is granted by the child. The operator grants them, as today.

## What the child receives

Today the operator injects Python objects (`proposer_factory`, `runner`, `contract`, `limits`) in the `approved` mapping. Objects cannot cross a process boundary, and importing a `module:factory` path named in a file would run whatever code that file points at. So the child does not receive objects.

Proposal:

1. The operator registers a **repair profile**: a JSON document with the acceptance contract, the repair limits, the source targets, the per command timeout and `require_red_test`, a **runner spec** (the Docker image pinned by digest, memory, pids and cpu limits) and a **proposer spec** from a fixed list of kinds (the scripted proposer for tests, the read-only model planner through a named provider adapter, and the native CLI shims). There is no free form import path.
2. The host stores the profile and its SHA-256. The task assignment carries the profile id and that digest, and the child refuses to start when the stored profile does not hash to it. Approval of writes stays a separate field that the operator sets.
3. The child entrypoint is a new `decisionbound.repair_child`, started like the preparation child: a fixed `python -I -m` argv, one JSON assignment on stdin, one JSON receipt line on stdout, stderr discarded, no owner token and no generation in the assignment.
4. Credentials reach the child only through the existing `env_passthrough` allowlist, chosen by the operator. They are never in the assignment or the profile.

**Open:** whether profiles are files under the state directory written by a new `dbound code profile` command, or SDK only for the first version. SDK only is smaller and keeps the first change reviewable.

## What the child returns

The same receipt as the in process worker: a status, `repair_session_id` and `cost_usd`. The host already checks that the reported repair session was opened with this workflow and task's idempotency key and belongs to the project, then reads the final status from the repair journal. The child's word about the outcome is not used. A child that reports a session it did not open is blocked.

## How a killed attempt is recorded

The repair journal already reserves an attempt before it starts and refuses to continue past an incomplete one without an explicit `--resume`, and `reconcile` rebuilds only fully recorded attempts. The new rule is that **the host does not edit the repair journal after a kill**. The task is blocked, as it is today for a lease lost on a `code` task, and the operator decides whether to resume. This keeps one writer for the journal and means a kill cannot turn an uncertain write into a recorded one.

| Event | Task result | Replay |
|---|---|---|
| Deadline, cancel or child crash with a valid lease | Blocked, never retried | Only by an operator `--resume` |
| Containment cannot be proven | `containment_failed`, quarantined | None |
| Invalid or oversized receipt | `invalid_receipt`, quarantined | None |
| Receipt names a session that is not this task's | Blocked | None |

## Composing with the Docker runner

Killing the child kills the Docker CLI process, but a container the CLI started keeps running. `DockerTestRunner` already removes its named container when the CLI times out or Python is interrupted, but none of that runs when the Python process is killed.

Proposal: after a confirmed kill, the host removes the containers of that session. To make that exact, the runner labels each container it starts with the repair session id (a new `--label`, which means one more entry in the argument allowlist in `tests/security/test_code_sandbox.py`) and the host runs `docker rm -f` on containers carrying that label, with the same pinned daemon environment the runner uses. If removal cannot be confirmed the task is quarantined as `containment_failed`.

The child deadline has to outlast the repair loop, or the kill would pre-empt a healthy run. It is `max_wall_seconds` plus the per command timeout plus the termination grace plus a margin, and the profile is refused at registration when that exceeds an operator set cap.

## What this does not give

- It is not a sandbox. The child can reach the network and the model provider, like any process the operator starts. File, network and syscall isolation of the test run stays with the Docker runner.
- The POSIX and Windows escape cases listed under "What is not guaranteed" in [Worker containment](worker-containment.md) apply unchanged.
- A model call that was already sent when the child is killed may still be billed. The budget reservation stays charged after a kill, as it does now.

## Tests that must exist before this is called done

1. A child whose proposer sleeps past the deadline is killed, the task is blocked and the repair journal is untouched.
2. Cancel from another process kills the child and the receipt is discarded.
3. A coordinator killed with `SIGKILL` leaves the child, and the next coordinator reaps it before dispatching.
4. A fake Docker that records its argv shows the labelled container being removed after a kill, and a removal failure quarantines the task.
5. A profile whose hash does not match the assignment is refused, and an unknown proposer kind is refused.
6. A receipt naming another task's repair session is blocked.
7. The real Docker runner, on a connected runner, is killed mid test and leaves no container. This one needs a real daemon and is not covered by fakes.

## Order of work

1. The profile format and the child entrypoint, with the scripted proposer and a fake runner.
2. The kill, cancel and reap tests against real child processes.
3. The container label and the post kill cleanup, with the real Docker test.
4. Provider and native CLI proposer specs, each with its own review.

Each step is its own pull request, reviewed by someone who did not write it.
