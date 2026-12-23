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
- Must be a regular file of the project when the check starts. No symbolic link on the way, no directory.

A request that breaks a rule is refused, with a reason the agent can read.

## How a check runs

1. The worker checks the request (profile, path rules). A bad request is refused at once.
2. The worker waits up to 20 s for the check runner to connect to its socket. The runner is the one-shot
   container described under Isolation.
3. The worker reads the server's memory and refuses the check if there is not enough room (see the capacity rules).
4. The worker streams a copy of the project to the runner, as a tar file, over the Unix socket. The copy skips
   `.git` and `.agent-home` at the top and skips sockets and pipes. A link is copied only if it stays inside the
   project. The worker computes a SHA-256 digest of the stream while it sends.
5. The runner checks the protocol version and the command again, then unpacks the copy into `/work`, a tmpfs.
   Extraction uses tar's `data` filter.
6. The runner runs the command with an empty environment (`PATH`, `HOME=/tmp`, `TMPDIR`, `LANG`,
   `PYTHONDONTWRITEBYTECODE`, `PYTHONPATH`). The command gets its own session, core dumps off, a 64 MiB limit
   per file and a higher out-of-memory score, so the check dies first and not the runner.
7. The command ends, the time is up, or the worker hangs up. The runner then kills every process of the
   container, reads the container's numbers and sends its answer.
8. The runner exits after at least 10.5 s of life. Docker restarts it with an empty `/work`. The next check
   needs a new runner connection.

The worker then writes the record (see Record) and returns the outcome, exit code, base commit and output to the model.

The workspace is only read. The copy is made with directory descriptors that never follow a link. Nothing in
the workspace is written, and the runner never sees the workspace itself. Each check is bound to the commit the
workspace was ready at (`head_sha` of `workspace.ready`, passed as `checks_base_sha` on `AgentRunSpec`) and to
the digest of the copy (`snapshot_sha256`). Only one check runs at a time; a second request is refused.

## Limits and capacity

| limit | value | constant |
|---|---|---|
| time of one check | 90 s | `RUN_SECONDS` |
| whole call, including the wait for a runner | 180 s | `CALL_LIMIT_S` |
| wait for a runner | 20 s | `RUNNER_WAIT_S` |
| time added for the copy and the answer | 30 s | `TRANSFER_S` |
| pause after a check before a runner is accepted again | 1 s | `SETTLE_S` |
| size of the copy, counted against the memory limit | 128 MiB | `SNAPSHOT_BYTES` |
| entries in the copy | 20,000 | `SNAPSHOT_ENTRIES` |
| directory nesting | 100 | `MAX_DEPTH` (`executor_publish.py`) |
| output kept | last 16 KiB; control characters removed; known secrets redacted | `OUTPUT_BYTES` |
| largest file a check may write | 64 MiB | `FILE_BYTES` |
| shortest life of a runner | 10.5 s | `MIN_LIFE_S` |

Container limits (`docker-compose.executor-checks.yml`): 1 CPU, 768 MB of memory, no swap, 128 processes,
`/work` tmpfs 192 MB, `/tmp` tmpfs 64 MB, shared memory 16 MB, read-only root file system.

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
| `snapshot_sha256` | digest of the copy that was checked; null when refused before the copy |
| `profile` | `syntax`, `lint`, `unit`, or `invalid` for an unknown profile |
| `paths` | the requested files; empty when the request itself was refused |
| `outcome` | `finished`, `timed_out`, `failed` or `refused` |
| `started_at`, `finished_at` | ISO 8601 times |
| `exit_code` | exit code of the command; null unless the command ended |
| `peak_memory_bytes` | peak memory of the container's cgroup v2 during the call; includes the copy; null when unreadable |
| `cpu_seconds` | CPU used by the container during the run; the copy is not included; null when unreadable |
| `reason` | why the check did not finish, or the memory-limit note; at most 300 characters |

Outcomes: `refused` means nothing started. `timed_out` means the time limit was reached and everything was killed.
`failed` means the runner stopped without an answer, or its answer could not be used. `finished` means the command
ended; the exit code says whether its checks passed. A check stopped at the memory limit is `finished` with a `reason`.

The runner's numbers are not trusted: a value that is not a plain non-negative number becomes null.
The runner's CPU figure covers the run only, and its memory peak covers the container, copy included.

## Isolation

Options considered for running code that an agent wrote:

- Bubblewrap or namespaces inside `agent-worker-claude2`. Not done. That container holds the CLI login and the
  database URL. A namespace sandbox there needs a wider seccomp and AppArmor profile, which is a new privilege.
- One container per check, started by the worker. Not done. It needs the Docker socket, which is forbidden.
- A rootless container engine. Stronger, but it needs host setup. Possible later.
- Chosen: one separate one-shot container, `agent-checks`, with no secret, no network and one socket shared with the worker.

| threat | what stops it |
|---|---|
| the check reads secrets, the database or the CLI login | the container has no environment, no secret, no database URL, no CLI login and no workspace; the check's environment is rebuilt from nothing |
| the check reaches the network or another host | `network_mode: none`; only a loopback interface |
| the check gains privileges | all capabilities dropped, `no-new-privileges`, Docker's default seccomp profile, uid 10001 |
| the check changes the image or the host | read-only root file system; `/work` and `/tmp` are tmpfs |
| the check writes outside the project | extraction in `/work` with the `data` filter; links that leave the project are refused by the worker |
| the check reads or stops the runner | the runner is PID 1 and not dumpable (no same-uid `/proc` access, no ptrace); the check cannot kill it |
| processes left alive after the check | the runner kills every process of the container before it answers; then the container exits |
| fork bomb | `pids_limit` 128 |
| memory hog | 768 MB limit with no swap; the check has the higher out-of-memory score, so the check dies, not the runner |
| disk fill | tmpfs sizes; 64 MiB per file |
| huge project | 128 MiB and 20,000 entries, checked by the worker and the runner |
| hang or long run | 90 s limit, then kill; a hang-up of the worker also kills it |
| option or shell injection | fixed command lines, strict file-name pattern, no shell |
| leftovers reach the next check | one check per container life; restart empties the tmpfs |
| a fake runner feeds results | the worker accepts a runner only with the right protocol, only when no check runs and after the pause; the answer is checked |
| the workspace changes during a check | the copy is read only; the workspace is never written |

## What it does NOT protect against

- The container shares the host kernel. A kernel exploit can get out of it.
- The Docker daemon runs as root. Without user-namespace remapping, an escape from a container reaches root on the host.
- The check runs as uid 10001, the same number the other containers use. A file or volume that uid can read in the
  host is reachable after an escape.
- The code under test can forge the result of its own check, for example print "1 passed" while failing elsewhere.
  The result is advice, never a merge gate.
- The code under test can reach the worker's socket and talk to it. The worker hangs up during a check, so this
  gives little, but the socket is reachable.
- The check output is text the model reads. It can carry instructions. Only known secrets are redacted.
- Within its limits a check may use its CPU share for 90 s and fill its tmpfs. There is no disk I/O rate limit.
- The worker side is unchanged. The Claude CLI still runs with the worker's uid and its file tools can still escape
  (see the remaining risk in [agent-runs.md](agent-runs.md#profile-agent-executor)). Quick checks do not change that risk.

## Before switching on

Owner decision, and work on the server. Nothing was done on the server for this change. Check first:

- the Claude executor is already on;
- cgroup v2 is in use and `/proc/pressure/memory` exists;
- Docker's default seccomp and AppArmor profiles are active for containers;
- an image with the project's locked dependencies and Python 3.12 is built and named in `AGENT_CHECKS_BASE_IMAGE`,
  without secrets. Without it, the `unit` profile works only for tests that need nothing but pytest;
- the owner agrees to the extra container and its limits.

This change gives no new privilege to an existing container and makes no host change. `agent-worker-claude2`
gets one more named volume, `agent_checks`, for the socket.

## Switch on

1. In the server's `.env`, add `docker-compose.executor-checks.yml` to `COMPOSE_FILE` (the chain is in the
   compose file's header), and set `AGENT_QUICK_CHECKS_ENABLED=true`.
2. Build the image: `docker compose --profile agent-checks build agent-checks`.
3. Recreate the worker first, when no run is active: `docker compose --profile agent up -d --no-deps agent-worker-claude2`.
   This creates the `agent_checks` volume; Docker copies the owner of the socket directory from the worker image (uid 10001).
4. Start the runner: `docker compose --profile agent-checks up -d --no-deps agent-checks`.
5. Run a supervised trial: one Claude run that calls the tool. Look for a `check.finished` event and the worker's log line.

The deploy script does not build, start or update this container. After any change to `checks_runner.py`,
rebuild and recreate it by hand. The protocol number is shared by the two files. If they differ, the worker logs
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
  It covers the path and profile rules, the command lines, the copy and its digest, the capacity rules, the time
  limit and the kill of children, a cancelled run, a runner that lies or has another protocol, the tool call, and
  the settings and file list of the compose file and image.
- Only the workflow `quick-checks.yml` runs `tests/test_quick_checks_container.py`, in real Docker. It runs on
  pull requests that touch the related files and on manual dispatch. It is not a deploy gate. In other runs the file
  is skipped. It starts the service from the compose file, with a socket bind mount and a base image from a mirror,
  and checks: no network, no secret, no privilege, read-only paths, no new namespace, the runner cannot be
  killed or read, the process limit stops a fork bomb, a process that left its session is killed by the time limit
  and the next check is clean, and a memory hog dies while the runner still answers.
- The container tests passed on a GitHub runner on 2026-12-24. That says nothing about the server's own setup.
- Tested nowhere: the server's kernel, Docker version and AppArmor profile; the real Claude CLI calling
  `run_checks` from start to end; the ownership of the named volume on the server; a kernel exploit; the deploy path.

## Code map

- `src/aibroker/agent/checks_runner.py` (the runner, PID 1 of `agent-checks`): `checked_paths`, `check_command`,
  `check_env`, `read_frame`, `frame`, `run_command`, `main`.
- `src/aibroker/agent/quick_checks.py` (the worker): `CheckRefused`, `CapacityReading`, `CheckReport`,
  `checks_enabled`, `read_capacity`, `capacity_problem`, `check_request`, `pack_workspace`, `QuickChecks`,
  `start_quick_checks`.
- `src/aibroker/agent/claude_checks_turn.py` (the Claude run with the tool): `build_checks_argv`, `report_text`,
  `run_checks_turn`.
- `src/aibroker/agent/events.py`: `CheckFinished`.
- `src/aibroker/agent/rpc.py`: `claim_private_path`, shared by the worker's socket.
- `src/aibroker/agent/adapter.py`: `checks_base_sha` on `AgentRunSpec`.
- Wiring: `executor.py` sets `checks_base_sha`; `real_cli.py` picks `run_checks_turn`; `run_worker.py` starts the listener.
- Image: `infra/agent-checks/Dockerfile`, one file of the broker plus pytest, pytest-asyncio and ruff at the versions in `uv.lock`.
