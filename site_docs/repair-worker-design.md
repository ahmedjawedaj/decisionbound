# Design note: a killable coding repair worker

**Status:** design only, nothing in this note is implemented. It proposes answers to the open points of [issue 22](https://github.com/ahmedjawedaj/decisionbound/issues/22) so that the code can follow. Decisions that need the owner are marked **Open**. Statements about current behaviour were checked against the source and an independent review found gaps in the first version, which are fixed here.

## The gap

`dbound workflow serve --contained` runs the offline `prepare` task in a child process that can be killed at a deadline, on cancel and after a coordinator crash ([Worker containment](worker-containment.md)). `CodingRepairWorker` still runs `run_repair_session` inside a supervisor thread. A thread cannot be killed, so a repair attempt that hangs in a model call, a Git command or a test run cannot be stopped from outside the process. The Docker test runner has its own per command timeout, which does not help while Python itself is stuck.

`dbound workflow serve` registers only the prepare worker today, so a repair child would be reachable from the SDK only, whatever is decided about profile storage below.

## Rules that stay as they are

- A started but unfinished coding run is never replayed automatically ([Repair loops](repair-loops.md)). A lease lost on a `code` task is still blocked as `unknown_write_outcome`.
- A passing test alone never reports task completion ([Agent execution](agent-execution.md)).
- Results carry no lease credentials and no worker-provided completion claim. The host decides.
- No model, network or write permission is granted by the child. The operator grants them, as today.
- The host-side budget check and write-approval check stay in the host and run before the child is started.

## What the child receives

Today the operator injects Python objects in the `approved` mapping (keys `factory`, `runner`, `contract`, `limits`, `source_targets`, `timeout_seconds`, `require_red_test` and `approved_writes`). Objects cannot cross a process boundary, and importing a `module:factory` path named in a file would run whatever code that file points at. So the child does not receive objects.

Proposal:

1. The operator registers a **repair profile**: a JSON document with the acceptance contract, the repair limits, the source targets, the per command timeout, `require_red_test`, a **runner spec** (the Docker binary, the image pinned by digest, memory, pids and cpu limits) and a **proposer spec** from a fixed list of kinds (the scripted proposer for tests, the read-only model planner through a named provider adapter, and later the native CLI shims). There is no free form import path.
2. The profile content travels **inline in the assignment**, and the host checks its SHA-256 against the digest the operator registered immediately before dispatch. The child does not verify itself, because the child is the party being constrained. Inline content also leaves no window for the file to be swapped between the check and the use. The registered digest must live where the process that could swap the profile cannot write it, which on one user account means an operator step and not a file in the state directory. This is not solved by the digest alone.
3. Write approval is not part of the profile. It is a separate operator record keyed by workflow id and task id. Today the in memory mapping is keyed by task id only, which is a weakness to fix and not to copy.
4. The child entrypoint is a new `decisionbound.repair_child`, started like the preparation child: a fixed `python -I -m` argv, one JSON assignment on stdin, one JSON receipt line on stdout, stderr discarded. The host passes the state root as a fixed argument, as the child has no other way to learn it.
5. Credentials reach the child only through the existing `env_passthrough` allowlist, chosen by the operator. They are never in the assignment or the profile.

Carrying a profile id and digest needs code changes the note does not hide: the workflow task format accepts only a fixed set of fields today and the child assignment demands an exact field set, so the workflow spec, its fingerprint, the assignment and the API schema all change.

**Open:** whether profiles are files under the state directory written by a new `dbound code profile` command, or SDK only for the first version. SDK only is smaller and keeps the first change reviewable.

## What the child can and cannot reach

The child opens the same SQLite state file as the host, so it can read lease owner tokens and write repair journal rows. The preparation child already has this and it is acceptable there because preparation is trusted offline code. A repair child runs proposer output, so "no owner token in the assignment" is not a barrier. Two ways forward, to be decided before step 1:

- Accept it and say so: containment here means killable, not isolated from the state file.
- Give the child its own database for the repair journal and events, and let the host read it after the child exits. This keeps owner tokens away from proposer code. It has not been checked against how the origin check reads the journal today.

## What the child returns

The same receipt as the in process worker: a status, `repair_session_id` and `cost_usd`. The host already checks that the reported repair session was opened with this workflow and task's idempotency key and belongs to the project, then reads the final status from the repair journal. The child's word about the outcome is not used. A child that reports a session it did not open is blocked.

## What a kill leaves behind

This part of the first version of the note was wrong, so it is stated carefully.

If the child is killed while an attempt is in flight, then today:

- The task is blocked and stays blocked. There is no workflow command that unblocks it.
- The repair session stays `running` with an `in_flight` attempt. A new attempt cannot be reserved, the session cannot be closed, and `--resume` calls `reconcile`, which refuses unless the attempt already recorded its finish, patch and workspace cleanup events. A kill in the middle of an attempt has not recorded them.
- `dbound code cleanup` removes the worktree and records an event. It does not finish the attempt.
- The model budget reserved for the attempt stays charged.

So an operator `--resume` is available only when the child died after fully recording the attempt, which is the minority case. The path that exists today is to start a new workflow, which has a new idempotency key and so a new session. The old session is left as a record.

**Open:** whether to add an explicit operator command that, only after the child is confirmed dead, records the in flight attempt as abandoned, keeps its reservation charged and closes the session as blocked. It never replays and never turns an uncertain write into a recorded success. It does mean the host writes to the journal after a kill, so the rule becomes "one writer at a time, and the host writes only after the child is confirmed dead" and no longer "the host never edits the journal". This note does not decide it.

| Event | Task result | Replay |
|---|---|---|
| Deadline or child crash with a valid lease | Blocked, never retried | None. New workflow, or the Open command above |
| Cancel | Cancelled, the late receipt is discarded | None |
| Containment cannot be proven | `containment_failed`, quarantined | None |
| Invalid or oversized receipt | `invalid_receipt`, quarantined | None |
| Receipt names a session that is not this task's | Blocked | None |

A kill can also leave a Git worktree and test side effects. Those stay an operator job through `dbound code pending` and `dbound code cleanup`, as in [Repair loops](repair-loops.md).

## Composing with the Docker runner

Killing the child kills the Docker CLI process, but a container the CLI started may keep running. `DockerTestRunner` already removes its named container when the CLI times out or Python is interrupted, but none of that runs when the Python process is killed. With `--rm`, a container that exits on its own is removed by the daemon, so only a still running container leaks.

The container name is already deterministic: it is built from the attempt run id and a hash of the command. So the proposal is to avoid a runner change. After a confirmed kill, the host reads the attempt run ids from the repair journal (a read) and removes containers whose name starts with `dbound-` and the attempt id with `docker rm -f`. A label would need a port change, because the runner receives only a workspace and not the session, and it would need two edits to the argument allowlist in `tests/security/test_code_sandbox.py`.

Three details to get right:

- The runner builds its pinned daemon environment inline. It has to be pulled out into a function that the host cleanup shares, so both talk to the same daemon.
- The child environment is an allowlist, so `DOCKER_HOST` reaches the child only if the operator passes it through. The host cleanup must use the same value.
- The runner spec must carry the binary (`docker` or `podman`) as well as the image and limits.

If removal cannot be confirmed the task is quarantined as `containment_failed`.

## The child deadline

`max_wall_seconds` is checked only between attempts. An attempt that starts just before it still runs a whole cycle, so it cannot be the kill bound.

One attempt can run one proposer call, one baseline test run when `require_red_test` is set, and then every contract test command (one to five). Each Docker run can take its timeout plus 5 seconds, and its cleanup up to 15 seconds more. The proposer call has no timeout in the loop today, so the profile needs one first.

The child deadline is therefore `max_wall_seconds` plus the proposer timeout plus one attempt's worst case, `(commands + baseline) * (per command timeout + 20)`, plus the termination grace and a margin. With the defaults of 600 and 120 seconds and three commands that attempt alone is about 420 seconds. The profile is refused at registration when the total exceeds an operator set cap. A kill at this deadline can still land mid attempt, which is the case in the section above.

## Other failure modes to design for

- A SQLite write timeout in the child (the busy timeout is 10 seconds) can fire after tests ran, and the exception handler needs a write too. The child dies with the attempt in flight, the same stuck state, with no kill involved. The in process write queue no longer serializes the child's writes.
- Windows: the child environment is `PATH`, `SYSTEMROOT`, `TEMP` and `TMP`, and the Docker runner reads the home directory. That probably fails there. Not run.
- `RLIMIT_AS` and `RLIMIT_CPU` apply per process and could break the Docker CLI or Git inside the child. Not tested.
- Native CLI shims would run third party CLIs inside the child with every `env_passthrough` credential. This is a real exposure and is why they come last.
- The child must run the contract preflight against the checkout again and not trust the host's earlier run.

## What this does not give

- It is not a sandbox. The child can reach the network and the model provider, like any process the operator starts, and it shares the host's state file and checkout authority. File, network and syscall isolation of the test run stays with the Docker runner.
- The POSIX and Windows escape cases listed under "What is not guaranteed" in [Worker containment](worker-containment.md) apply unchanged.
- A model call that was already sent when the child is killed may still be billed. The budget reservation stays charged after a kill, as it does now.

## Tests that must exist before this is called done

1. A child whose proposer sleeps past the deadline is killed, the task is blocked and the repair journal is untouched.
2. A child killed mid attempt leaves exactly the stuck state described above, and the chosen operator path (new workflow, or the abandon command if adopted) then works.
3. Cancel from another process kills the child and the receipt is discarded.
4. A coordinator killed with `SIGKILL` leaves the child, and the next coordinator reaps it before dispatching.
5. A fake Docker that records its argv shows the named container being removed after a kill, and a removal failure quarantines the task.
6. A profile whose hash does not match the registered digest is refused by the host before dispatch, a profile swapped after registration is refused, and an unknown proposer kind is refused.
7. A deadline test with several contract commands and a red test run, showing a healthy attempt that starts near `max_wall_seconds` is not killed.
8. A receipt naming another task's repair session is blocked.
9. The real Docker runner, on a connected runner, is killed mid test and leaves no container. This one needs a real daemon and is not covered by fakes.

## Order of work

1. The profile format, the host digest check, the proposer timeout and the child entrypoint, with the scripted proposer and a fake runner. The shared database decision is made here.
2. The kill, cancel and reap tests against real child processes.
3. The post kill container cleanup by name, with the real Docker test.
4. Provider and native CLI proposer specs, each with its own review.

Each step is its own pull request, reviewed by someone who did not write it.
