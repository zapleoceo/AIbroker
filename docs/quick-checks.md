# Quick checks (run_checks)

## What it is

Quick checks let a Claude executor run give the agent one more tool, `run_checks`. The tool runs one small,
fixed check on the project as it is now: compile files, lint them, or run the unit tests named in the call.
The check runs in its own container with no network and no secrets. Its result is advice for the agent. It is
never a merge gate. Heavy tests (the whole suite, Postgres integration) stay in GitHub CI.

The feature is off by default. `AGENT_QUICK_CHECKS_ENABLED` (`config.py`) turns it on. With the setting off,
the tool list, the Claude command line and the behaviour of runs are as before. Codex runs never get the tool.

## Request

The tool takes two arguments and no others: `run_checks(profile, changed_paths)`.

| profile | command run in the copy | file names |
|---|---|---|
| `syntax` | `python -I -m py_compile <files>` | any `.py` file |
| `lint` | `python -I -m ruff check --no-fix --no-cache <files>` | any `.py` file |
| `unit` | `python -m pytest -q --color=no -p no:cacheprovider <files>` | only `test_*.py` or `*_test.py` |

`python` is the interpreter of the check image. `<files>` are the `changed_paths` with `./` in front. The
`unit` profile has no `-I`, so `PYTHONPATH` (`src` and the project root) reaches the tests.

Path rules (`checked_paths`):

- 1 to 20 paths, each at most 200 characters. Duplicates are dropped.
- Relative to the project, `/` separated. No empty part, no `.` or `..`.
- Each part uses only letters, digits, `_`, `.`, `+` and `-`, and does not start with `-`. So no blanks,
  wildcards, `::`, `@` or option-like names.
- Must end in `.py`.
- Must be a regular file of the project when the check starts (`check_request`). No symbolic link on the way,
  no directory. The path text itself must not look like a secret.

A request that breaks a rule is refused, with a reason the agent can read.

## What the copy contains

The copy is an allowlist, and it fails closed. Nothing is sent until the whole workspace has been inspected
(`inspect_workspace`, `checks_snapshot.py`).

1. The worker asks agent-git for the files of the run's base commit (the `tracked` call). The answer gives
   names, modes and object ids only, and must come within 20 s. It must be for the same commit as the check.
   A missing, late or foreign list refuses the check.
2. The workspace is walked without following any link. `.git` and `.agent-home` at the top are skipped.
3. Copied:
   - the files of the base commit (modes 100644, 100755 and 120000);
   - new `.py` or `.pyi` files at the root, or below a top-level directory of the commit;
   - new text fixtures (`.csv`, `.html`, `.ini`, `.json`, `.jsonl`, `.md`, `.sql`, `.toml`, `.txt`, `.xml`,
     `.yaml`, `.yml`) below a top-level directory of the commit, in a folder named `fixtures`, `test`,
     `testdata` or `tests`.
4. Any other untracked file stays out and is not read. The output only says how many were left out.
5. The whole check is refused before the first byte is sent when:
   - a name looks like a secret, at any depth, tracked or not. Sample files such as `.env.example`,
     `.env.sample`, `.env.template` and `.env.dist` pass only when they are committed;
   - a file that would be copied has secret-looking content;
   - a link points out of the project;
   - something cannot be judged: a nested repository, a tracked binary file that changed, a file with a second
     hard link, a file that is a link in the commit or the other way round, or a file that changed during the walk.
   The reason gives counts only. It never gives a name or a value that was found.
6. Each copied file is hashed at inspection. It is sent only if it is still the same when it is packed.
7. The output is searched too. Output with secret-looking text is withheld.

The content search is pattern based and best effort. Two consequences are certain. A project whose committed
files contain realistic fake keys, or files named like `tokens.json` or `.npmrc`, is refused until those files
change. Only the names and the allowlist are the firm nets; the content search can miss things.

Broker test fixtures generate credential-shaped dummy values at test runtime, and CI generates its
throwaway Fernet key inside each test step. This preserves redaction tests without putting matching test
credentials into the snapshot. Real or ambiguous credentials still refuse the check; the filter is unchanged.

## How a check runs

1. The worker checks the request (profile, path rules, regular project files). A bad request is refused at once.
2. The worker inspects the workspace as described in What the copy contains. A refusal stops here, before any byte is sent.
3. The worker waits up to 20 s for the check runner to connect to its socket. The runner is the one-shot
   container described under Isolation.
4. The worker reads the server's memory and refuses the check if there is not enough room (see the capacity rules).
5. The worker streams the copy to the runner, as a tar file, over the Unix socket. It computes a SHA-256 digest
   of the stream while it sends.
6. The runner checks the protocol version (2) and the command again, then unpacks the copy into `/work`, a tmpfs,
   as uid 10002. Extraction uses tar's `data` filter.
7. The runner runs the command with an empty environment (`PATH`, `HOME=/tmp`, `TMPDIR`, `LANG`,
   `PYTHONDONTWRITEBYTECODE`, `PYTHONPATH`). The command gets its own session, core dumps off, a 64 MiB limit
   per file and a higher out-of-memory score, so the check dies first and not the runner.
8. The command ends, the time is up, or the worker hangs up. The runner then kills every process of the check,
   reads the container's numbers and sends its answer.
9. The runner exits after at least 10.5 s of life. Docker restarts it with an empty `/work`. The next check
   needs a new runner connection.

The worker then writes the record (see Record) and returns the outcome, exit code, base commit and output to the model.

The workspace is only read. The copy is made with directory descriptors that never follow a link. Nothing in
the workspace is written, and the runner never sees the workspace itself. Each check is bound to the commit the
workspace was ready at (`head_sha` of `workspace.ready`, passed as `checks_base_sha` on `AgentRunSpec`), to the
list of tracked files for that same commit, and to the digest of the copy (`snapshot_sha256`). Only one check
runs at a time; a second request is refused.

## Limits and capacity

| limit | value | constant |
|---|---|---|
| time of one check | 90 s | `RUN_SECONDS` |
| whole call, including the wait for a runner | 180 s | `CALL_LIMIT_S` |
| wait for agent-git's list of tracked files | 20 s | `TRACKED_WAIT_S` |
| wait for a runner | 20 s | `RUNNER_WAIT_S` |
| time added for the copy and the answer | 30 s | `TRANSFER_S` |
| size of the copy, counted against the memory limit | 128 MiB | `SNAPSHOT_BYTES` |
| largest file that is inspected and copied (read whole) | 16 MiB | `COPY_FILE_BYTES` |
| entries in the copy | 20,000 | `SNAPSHOT_ENTRIES` |
| directory nesting | 100 | `MAX_DEPTH` (`executor_publish.py`) |
| output kept | last 16 KiB; control characters removed; known secrets redacted | `OUTPUT_BYTES` |
| largest file a check may write | 64 MiB | `FILE_BYTES` |
| shortest life of a runner | 10.5 s | `MIN_LIFE_S` |

Container limits (`docker-compose.executor-checks.yml`): 1 CPU, 768 MB of memory, no swap, 128 processes,
`/work` tmpfs 192 MB and `/tmp` tmpfs 64 MB (both owned by uid 10002), shared memory 16 MB, read-only root file system.

Capacity rules (`capacity_problem`). The worker reads `/proc`, which shows the host's numbers in a container.
A check is refused unless all of these hold:

- the reading is at most 5 s old;
- available memory minus 768 MB (the check's limit) is at least 2048 MB, so available memory must be at least 2816 MB;
- swap in use is below 60%;
- memory pressure (the `some avg10` figure of `/proc/pressure/memory`) is below 10%.

A missing reading refuses the check too.

## Record

Each call leaves one event, `check.finished` (`CheckFinished` in `agent/events.py`), in the run's events. The
worker also logs one INFO line, `quick check {...}`, with the same fields.

| field | meaning |
|---|---|
| `base_sha` | commit the workspace was ready at |
| `snapshot_sha256` | digest of the copy that was checked; null when refused before the copy was sent |
| `profile` | `syntax`, `lint`, `unit`, or `invalid` for an unknown profile |
| `paths` | the requested files once the request is valid; empty when the request was refused before that |
| `outcome` | `finished`, `timed_out`, `failed` or `refused` |
| `started_at`, `finished_at` | ISO 8601 times |
| `exit_code` | exit code of the command; null unless the command ended |
| `peak_memory_bytes` | peak memory of the container's cgroup v2 during the call; includes the copy; null when unreadable |
| `cpu_seconds` | CPU used by the container during the run; the copy is not included; null when unreadable |
| `reason` | why the check did not finish, or the memory-limit note; at most 300 characters |

Outcomes: `refused` means nothing started. The reason gives counts for inspection refusals, never a name or a value.
`timed_out` means the time limit was reached and everything was killed. If the check also hit the memory limit,
`reason` names both. `failed` means the runner stopped without an answer, its answer could not be used, a
process of the check survived the kill (the runner then answers with an error and no exit code), or another
connection reached the control channel during the check. `finished` means the command ended; the exit code says
whether its checks passed. A check stopped at the memory limit is `finished` with a `reason`.

The runner's numbers are not trusted: a value that is not a plain non-negative number becomes null.
The runner's CPU figure covers the run only, and its memory peak covers the container, copy included.

## Isolation

Options considered for running code that an agent wrote:

- Bubblewrap or namespaces inside `agent-worker-claude2`. Not done. That container holds the CLI login and the
  database URL. A namespace sandbox there needs a wider seccomp and AppArmor profile, which is a new privilege.
- One container per check, started by the worker. Not done. It needs the Docker socket, which is forbidden.
- A rootless container engine. Stronger, but it needs host setup. Possible later.
- Chosen: one separate one-shot container, `agent-checks`, with no secret, no network, one socket shared with the
  worker, and a kernel boundary between the runner and the check.

### The control channel

Why the earlier design was not enough: the runner and the check shared one uid, and a read-only mount does not
stop a connect. The check could reach the socket and call the worker.

Now:

- The runner is PID 1, uid 0, with exactly two capabilities: SETUID and SETGID. Both are added to the new
  `agent-checks` container only. No existing container gets any capability. The runner has no DAC_OVERRIDE and
  no KILL.
- The runner takes the uid of the owner of the socket directory (10001 on the server) only to connect. It takes
  the check's uid 10002 to unpack the copy and to kill the check's processes.
- The socket directory is mode 0700 and owned by the worker's uid. The check runs as uid 10002, so it cannot
  enter that directory, and its connect fails with permission denied.
- The check runs with real, effective and saved uid and gid 10002, no supplementary groups, no capability,
  `no-new-privileges`, and every descriptor above 2 closed. Before it execs, the child itself proves that it
  cannot stat the socket. If it can, nothing starts.
- The worker accepts only a peer whose kernel-recorded uid (SO_PEERCRED) is its own, and only one connection at a
  time. A second connection while one waits drops both. A connection during a check ends the check at once, with
  no result (`failed`). A dead connection is not used. A runner with another protocol version is not used.
- Without the two capabilities, or with a socket directory that others may enter, the runner stops before it
  serves anything.
- If a process of the check survives the kill, the runner gives no exit code and the outcome is `failed`.

Options compared:

- Two containers: the one that runs the code still needs a channel that code of the same uid can reach, so the
  problem only moves.
- A nonce or token: readable or replayable where both sides share a uid. It is not needed when the kernel
  separates them.
- A seccomp filter in the child: it also blocks AF_UNIX for the tests, it is architecture specific, and the
  same uid remains.
- A non-root PID 1: Docker gives added capabilities only to uid 0, and `no-new-privileges` blocks file
  capabilities.

| threat | what stops it |
|---|---|
| the check reads secrets, the database or the CLI login | the container has no environment, no secret, no database URL, no CLI login and no workspace; the check's environment is rebuilt from nothing |
| the check reaches the network or another host | `network_mode: none`; only a loopback interface |
| the check gains privileges | all capabilities dropped in the check, `no-new-privileges`, Docker's default seccomp profile, uid 10002 with no groups; the runner holds only SETUID and SETGID |
| the check changes the image or the host | read-only root file system; `/work` and `/tmp` are tmpfs |
| the check writes outside the project | extraction in `/work` with the `data` filter; links that leave the project refuse the check in the worker |
| the check reaches the runner's socket | the socket directory is mode 0700 and owned by another uid, so connect is denied; a connection during a check ends it |
| the check stops or reads the runner | a different uid; the runner is not dumpable; the check has no SETUID, SETGID or KILL, so it cannot signal or trace PID 1 |
| processes left alive after the check | the runner kills every process of the check before it answers; then the container exits |
| fork bomb | `pids_limit` 128 |
| memory hog | 768 MB limit with no swap; the check has the higher out-of-memory score, so the check dies, not the runner |
| disk fill | tmpfs sizes; 64 MiB per file |
| huge project | 128 MiB and 20,000 entries, checked by the worker and the runner |
| hang or long run | 90 s limit, then kill; a hang-up of the worker also kills it |
| option or shell injection | fixed command lines, strict file-name pattern, no shell |
| leftovers reach the next check | one check per container life; restart empties the tmpfs |
| a fake runner feeds results | the worker accepts a runner only with the right protocol, only when no check runs and only when its uid is the worker's own; the answer is checked |
| secrets in the copy | only the allowlist is sent; secret-looking names or content refuse the whole check |
| the workspace changes during a check | the copy is read only; each file is hashed at inspection and not sent if it changed |

## What it does NOT protect against

- The container shares the host kernel. A kernel exploit can get out of it.
- The Docker daemon runs as root. Without user-namespace remapping, an escape from a container reaches root on the host.
- PID 1 is uid 0 in the container, with no user-namespace remapping. A bug in the runner before the check starts is
  therefore worth more than an escape from the check. Unpacking the copy runs as effective uid 10002, but it is
  still runner code.
- The check runs as uid 10002. Nothing else of ours should use that number (not yet checked on the server). A file
  or volume that uid 10002 can read on the host is reachable after an escape.
- The code under test can forge the result of its own check, for example print "1 passed" while failing elsewhere.
  The result is advice, never a merge gate.
- A process with the worker's uid inside the worker container (for example the Claude CLI) can still connect to
  the socket. It can spoil a check, or pose as a runner while none is connected and be sent the copy meant for
  the runner.
- The check output is text the model reads. It can carry instructions. Only known secrets are redacted.
- Within its limits a check may use its CPU share for 90 s and fill its tmpfs. There is no disk I/O rate limit.
- The content search for secrets is best effort (see What the copy contains).
- The worker side is unchanged. The Claude CLI still runs with the worker's uid and its file tools can still escape
  (see the remaining risk in [agent-runs.md](agent-runs.md#profile-agent-executor)). Quick checks do not change that risk.
- Codex support is a second stage and is NOT done.

## Before switching on

Owner decision, and work on the server. Nothing was done on the server for this change. Check first:

- the Claude executor is already on;
- cgroup v2 is in use and `/proc/pressure/memory` exists;
- Docker's default seccomp and AppArmor profiles are active for containers;
- uid 10002 is not used by any other file or volume of ours (not checked yet);
- the named volume `agent_checks` gets the owner of the socket directory (uid 10001) on the server (not tested);
- an image with the project's locked dependencies and Python 3.12 is built and named in `AGENT_CHECKS_BASE_IMAGE`,
  without secrets. Without it, the `unit` profile works only for tests that need nothing but pytest;
- the owner agrees to the extra container, its limits, and the two added capabilities.

This change gives no new privilege to an existing container and makes no host change. `agent-worker-claude2`
gets one more named volume, `agent_checks`, for the socket. The added capabilities (SETUID, SETGID) belong to the
new `agent-checks` container only.

## Switch on

1. In the server's `.env`, add `docker-compose.executor-checks.yml` to `COMPOSE_FILE` (the chain is in the
   compose file's header), and set `AGENT_QUICK_CHECKS_ENABLED=true`.
2. Build the image: `docker compose --profile agent-checks build agent-checks`.
3. Recreate agent-git and the worker first, when no run is active:
   `docker compose --profile agent up -d --no-deps agent-git agent-worker-claude2`.
   agent-git has to run the new image too: it answers the `tracked` call, and without it every check is refused.
   The worker's start creates the `agent_checks` volume; Docker copies the owner of the socket directory from the
   worker image (uid 10001).
4. Start the runner: `docker compose --profile agent-checks up -d --no-deps agent-checks`.
5. Run a supervised trial: one Claude run that calls the tool. Look for a `check.finished` event and the worker's log line.

The deploy script does not build, start or update this container. After any change to `checks_runner.py`,
rebuild and recreate it by hand. The protocol number (2) is shared by the two files. If they differ, the worker logs
"another version" and refuses checks.

## Roll back

1. Set `AGENT_QUICK_CHECKS_ENABLED=false` and recreate the worker:
   `docker compose --profile agent up -d --no-deps agent-worker-claude2`.
2. Stop and remove the runner: `docker compose --profile agent-checks rm -sf agent-checks`.
3. Remove `docker-compose.executor-checks.yml` from `COMPOSE_FILE`.
4. Optional: after the worker is recreated without the file, remove the project's `agent_checks` volume.

## Tests

- Every pytest run (the `unit` and `integration` jobs of `ci.yml`, and the test steps of `deploy.yml`) runs
  `tests/test_quick_checks.py`. It runs the real runner code, with real pytest and ruff, as ordinary processes.
  It covers the path and profile rules, the command lines, the allowlist of the copy (commit files, new source
  and fixtures, untracked files left out and counted), secret-looking names, content and output, links, the
  refusals (nested repository, changed binary, second hard link, missing or foreign list), the copy and its
  digest, files that change during the copy, the capacity rules, the time limit and the kill of children, a
  cancelled run, two requests at once, a runner that lies or has another protocol, a second connection during a
  check, two waiting connections, a dead connection, another user turned away, the tool call, and the settings
  and file list of the compose file and image.
- Only the workflow `quick-checks.yml` runs `tests/test_quick_checks_container.py`, in real Docker. It runs on
  pull requests that touch the related files and on manual dispatch. It is not a deploy gate. In other runs the file
  is skipped. It starts the service with the settings of the compose file, with three differences: the base image
  comes from a mirror, the socket directory is a read-only bind mount instead of a named volume, and the worker's
  uid is the one these tests run with.
  It checks: no network, no secret, no privilege, read-only paths, no new namespace, the runner cannot be killed,
  stopped or read, and the process limit stops a fork bomb. For the channel it checks: the check's uid is denied
  at the socket while the runner waits and during a check; a child that keeps calling is denied and is gone after
  the time limit; a second connection with the worker's uid ends the check without a result; two waiting
  connections are both dropped; a restart while idle and a restart during a check both end the old connection.
  It also checks that a process which left its session is killed by the time limit, that the next check is clean,
  and that a memory hog dies while the runner still answers.
- The container tests run on a GitHub runner. That says nothing about the server's own setup.
- Not proven anywhere: the server's kernel, Docker version and AppArmor profile; the ownership of the named volume
  on the server; the real Claude CLI calling `run_checks` from start to end; the secret patterns against the real
  project; a kernel exploit; the deploy path.

## Code map

- `src/aibroker/agent/checks_runner.py` (the runner, PID 1 of `agent-checks`): `CHECK_UID`, `PROTOCOL`,
  `checked_paths`, `check_command`, `check_env`, `read_frame`, `frame`, `run_command`, `main`.
- `src/aibroker/agent/checks_snapshot.py` (what the copy may contain): `CheckRefused`, `TrackedFile`, `Snapshot`,
  `secret_name`, `secret_content`, `inspect_workspace`, `pack_snapshot`.
- `src/aibroker/agent/quick_checks.py` (the worker): `CapacityReading`, `CheckReport`, `checks_enabled`,
  `read_capacity`, `capacity_problem`, `check_request`, `QuickChecks`, `start_quick_checks`.
- `src/aibroker/agent/git_service.py` (agent-git): `_tracked`, which answers the `tracked` call.
- `src/aibroker/agent/git_client.py` (the worker's client of agent-git): `tracked_files`.
- `src/aibroker/agent/claude_checks_turn.py` (the Claude run with the tool): `build_checks_argv`, `report_text`,
  `run_checks_turn`.
- `src/aibroker/agent/events.py`: `CheckFinished`.
- `src/aibroker/agent/rpc.py`: `claim_private_path`, shared by the worker's socket.
- `src/aibroker/agent/adapter.py`: `checks_base_sha` on `AgentRunSpec`.
- Wiring: `executor.py` sets `checks_base_sha`; `real_cli.py` picks `run_checks_turn`; `run_worker.py` starts the listener.
- Image: `infra/agent-checks/Dockerfile`, one file of the broker plus pytest, pytest-asyncio and ruff at the versions in `uv.lock`.
