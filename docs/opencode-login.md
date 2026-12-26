# OpenCode Go sign-in and tasks

## What it is

The owner signs the Broker in to the official OpenCode CLI with an OpenCode Go subscription. The Broker can show the sign-in status, sign out again, and run one task at a time through the CLI.

A task starts only when `AGENT_OPENCODE_RUNS_ENABLED` is on and a project with the `llm:agent` scope asks for it (see [Running a task](#running-a-task)). The PR reviews of the Office ask for it through their queue (see [PR review](#pr-review)).

OpenCode is not in `AGENT_CAPABILITIES`, `PROVIDERS`, any model chain or any project account choice. It is in `login_choices()` (`agent/account_choices.py`). No stored queue can name an OpenCode step. The one exception is the first step of the Office's PR review, which the code adds for that request only (`agent/opencode_qa.py`). A later change adds the project choices.

The feature is off by default. `AGENT_OPENCODE_ENABLED` (`config.py`, default `false`) turns on the sign-in card and the api's login loop. `AGENT_OPENCODE_RUNS_ENABLED` (default `false`) turns on tasks. It needs `AGENT_OPENCODE_ENABLED` too. With the flags off, the subscriptions page is as before.

Provider id: `opencode-sub`, account id `owner`. The models of a task are `opencode-go/<name>`.

## Parts

| Part | Where | Role |
|---|---|---|
| Box | `src/aibroker/agent/opencode_box.py`, container `agent-opencode` | Runs the CLI, owns its login home, runs one task at a time, answers the api on a Unix socket |
| Runner | `src/aibroker/agent/opencode_runner.py` | Runs in the box beside the CLI: reads its answers, checks the limits and the spend, builds the task events |
| Driver | `src/aibroker/agent/opencode_login.py` | `opencode_login_loop()` in every web worker; moves sessions between the database and the box |
| Lane | `src/aibroker/agent/opencode_cli.py` | `OpenCodeCLI`, the adapter of `agent:opencode`, and `opencode_run_loop()`, which claims the runs |
| PR review step | `src/aibroker/agent/opencode_qa.py` | Adds the OpenCode step first to the Office's PR reviews (`agent.office.qa`, `workflow` `office-qa`) |
| Image | `infra/opencode-worker/Dockerfile` | Official CLI, Python, `opencode_box.py` and `opencode_runner.py`, nothing else |
| Compose | `docker-compose.opencode.yml` | Container, network, volumes and limits |

The api sits between the database and the box because the box has no database, no secret and no Docker socket. The driver reads the session row, sends the step over the socket and writes the result back. Each step reads both sides again, and each change is a compare-and-swap. Two web workers, or a restart in the middle, do no harm.

## How a sign-in goes

1. The owner presses the sign-in button. The api stores a session in state `requested`.
2. The driver claims it and calls `POST /v1/login` with the session id.
3. The box runs `opencode --standalone auth login opencode --method device` in an empty staging home. The working login is not touched yet.
4. The CLI prints a link and a code. The box keeps them, and the driver copies them into the session (`awaiting`). The console shows the link and the code.
5. The owner opens the link on opencode.ai and confirms the code there. Nothing is pasted back.
6. The box sees the CLI exit with an OAuth login and reports `ready`. The driver calls `POST /v1/login/install`. The staging home becomes the live home; the old one is kept under `previous` until the swap is done. The driver then records the status and marks the session `done`.

Other ends:

- **Cancel**: the api calls `/v1/login/cancel`. A sign-in that was confirmed but is not wanted any more is signed out from staging, and the working login stays. Once the session is `verifying` the new login is being put in place, and a cancel is refused.
- **No link**: after 45 s without a link the sign-in fails (`no_link`).
- **Expiry**: the box gives up 15 minutes after the link appeared. The api expires the code after `AGENT_LOGIN_CODE_WAIT_S` (600 s).
- **Refused** on the OpenCode page: the sign-in fails (`denied`).
- **Task running**: a sign-in cannot start while a task runs. The box refuses it with `task_running`, and the session fails. The owner starts it again when the task has ended.
- **Container restart**: the box forgets its sign-in and removes staging at start. The api finds no matching id and, after 20 s, fails the session with "the sign-in was interrupted; start it again".

## Requests of the box

Socket `/run/aibroker-agent-opencode/box.sock`, HTTP/1.1, JSON. Bodies are at most 256 bytes, except `POST /v1/run`, which takes up to 2 MB (`TASK_LIMIT`). A body must arrive within 2 s.

| Request | Answer |
|---|---|
| `GET /v1/login` | Current sign-in: `id`, `state`, `error`, `url`, `code`, `label`. `{"id": null, "state": null}` if none |
| `POST /v1/login` `{"id": n}` | Starts sign-in `n`. A different running sign-in is cancelled first. A repeat returns the current one. Refused with `task_running` while a task runs |
| `POST /v1/login/install` `{"id": n}` | Makes a ready sign-in the live login. A repeat changes nothing |
| `POST /v1/login/cancel` `{"id": n}` | Cancels `n`. `{"state": null}` if `n` is not the current sign-in |
| `GET /v1/status` | `logged_in`, `label`, `reason` (`signed_out`, `api_key`, `needs_auth`). During a task it answers with the account found when the task started |
| `POST /v1/logout` | Revokes the token at OpenCode if the CLI can, then deletes the live home. Refused while a task or a sign-in runs |
| `GET /v1/run/check` | Checks that a task may start: sign-in, the three limits and no paid budget. Starts the CLI for it, no model is called. Answers `problem` (`null`, `balance_open` or `limit`), `reset_at` and `windows` |
| `POST /v1/run` `{"id": n, "model": "opencode-go/<name>", "prompt": "..."}` | Starts task `n`. A repeat of the current `n` changes nothing. Refused while another task or a sign-in runs |
| `POST /v1/run/poll` `{"id": n, "after": k}` | The events after number `k`: `{"events": [...], "next": m}`. Events before `k` are forgotten. At most 1 MB of events per answer |
| `POST /v1/run/cancel` `{"id": n}` | Stops task `n` and answers after the check of its spend: `{"id": n, "spend": ...}` |

Errors: `409` with a fixed code (`busy`, `policy`, `disk`, `not_ready`, `unknown_login`, `no_answer`, `cli_failed`, `not_connected`, `task_running`, `unknown_run`, `provider`, `no_limits`, `api_key`, `signed_out`, `needs_auth`), `400 bad_request` (also for an empty prompt), `404 not_found`, `500 internal`. The errors of a task are events of that task, not answers of these requests.

## Isolation

- Own user, uid 10003. Own volume `agent_opencode_auth`, mounted in this container only.
- The socket is in volume `agent_opencode_rpc`, owned by 10003 with group 10001 (the api), mode 0660.
- Network `opencode_egress`: a bridge with internet access only. No other service is on it.
- No environment variables, secrets, database or Docker socket. The CLI gets its own environment, built from nothing: a fixed PATH and locale, home and XDG paths in scratch, autoupdate and model fetching off.
- Read-only root filesystem. Scratch is a 128 MB tmpfs, emptied before and after every CLI run. All capabilities dropped, `no-new-privileges`.
- The numbers are in [Limits](#limits).
- Idle, the container is only the small Python server. The CLI runs only while a sign-in, a check or a task needs it.

## Policy

`POLICY` in `opencode_box.py` is written to `/etc/opencode/opencode.json` at image build (`--print-policy`), mode 0444, root-owned. It allows only the `opencode-go` provider and the `opencode` integration.

For a task it allows four tools only: `read`, `edit`, `glob` and `grep`. It denies every other action, including the shell, web access, subagents and any path outside the task folder. A shell could read the login. It also denies MCP servers, plugins, skills, web search and server pairing. It turns off autoupdate, sharing and snapshots. Snapshots would copy the task's files to the login volume.

`policy_in_place()` runs before every CLI start. It requires the exact policy in a root-owned file that nobody else can write, and that is the only file in its directory. If the check fails, the CLI does not start: sign-in fails with `policy`, and status answers `409`.

## Secrets

- No API key in the image, the environment or the volume. A stored API key is not a subscription login: status reports `api_key`, and a sign-in does not count.
- Sign-in output and the CLI's own errors never leave the container. The box keeps only the sign-in link and code (`parse_prompt()`), and only a `https://opencode.ai/console/` link and a short plain code pass (`clean_link()`, `clean_code()`; the api checks them again). Every other failure becomes a fixed code, and the log prints only the exception type.
- For a task, the text the model writes and its tool calls leave the container as events. The errors do not, only fixed codes.
- `parse_accounts()` and `account_status()` read the CLI's own `auth list`: a browser sign-in counts, a key does not.
- The api never reads the login volume. It gets a refusal as `BoxError` with a fixed code.

## Status and sign-out

- The api asks for status every 10 minutes (`PROBE_S`), only while no sign-in is running. Before the first sign-in the box answers without starting the CLI, because there is no login home yet.
- The answer is recorded like the other subscription accounts (`record_status`) and shows on the subscriptions page.
- The card offers **Sign out** while the account is OK (`can_sign_out`). Sign-out is refused with `409` while a sign-in or a task runs, or the container does not answer.
- Both routes, `subscription_logout` (dashboard) and `console_subscription_logout`, call `sign_out()`.
- Sign-out asks the CLI to revoke the token, then deletes the live home in any case. If the CLI did not confirm the revocation, the log says so; the token is still deleted here.

## Billing notice for the owner

Before the first sign-in and before the first task, the owner must do this in the OpenCode Console:

1. Turn off **Use balance** on the Go subscription page. See https://opencode.ai/docs/console/go/#usage-beyond-limits
2. Optional: set a **$0 budget**. It also stops every other paid call of the workspace. See https://opencode.ai/docs/console/budgets/

The CLI does not show whether Use balance is on, so the Broker cannot check it. The owner confirmed on 2026-12-27 that it is off and allowed tasks without a $0 budget. If Use balance is turned on again, the Broker does not see it before a run; it only stops a run at the first step with a cost. The Broker still refuses a task (`balance_open`) when the CLI reports any budget above 0. The card shows this notice (`notice`, `notice_url`).

## Updating the CLI

`OPENCODE_VERSION` and `OPENCODE_SHA256` are build arguments in `infra/opencode-worker/Dockerfile`. Change both together, using the release's SHA256SUMS. The build stops on a checksum mismatch.

The workflow `.github/workflows/opencode-image.yml` builds the image and runs `infra/opencode-worker/check_image.py`. The check asks for status, a sign-in link and then cancels; nobody signs in. It checks that the CLI loaded every policy and permission statement. It also starts the CLI's server and one task without a sign-in, which must be refused. Last, it prints image size and memory. The image is about 410 MB unpacked: the CLI is 271 MB, the Python base is shared with the other images. It runs on pull requests that touch these files. It is not a deploy gate.

## Turning it on

This needs the owner's OK. The deploy script does not build, start or update this container.

1. Add `docker-compose.opencode.yml` to `COMPOSE_FILE` in `.env`, after `docker-compose.yml`.
2. `docker compose --profile opencode build agent-opencode`. Build the image again from this version, even if sign-in was on before: the box needs the task requests.
3. Set `AGENT_OPENCODE_ENABLED=true` in `.env`.
4. Only for tasks: set `AGENT_OPENCODE_RUNS_ENABLED=true` in `.env`. The run loop starts only when both flags are on.
5. `docker compose --profile opencode up -d agent-opencode`
6. Recreate the api: `docker compose up -d --force-recreate api`. It needs the flags and the socket volume.

## Rollback

Set `AGENT_OPENCODE_RUNS_ENABLED=false` in `.env` to stop new tasks, or `AGENT_OPENCODE_ENABLED=false` to stop everything. Recreate the api, and stop the container with `docker compose --profile opencode stop agent-opencode`. The login volume is kept. A task in flight is stopped when the api restarts, and it fails as `worker_lost`.

## Running a task

A task is one prompt sent to an OpenCode Go model through the CLI. Only `POST /v1/agent/runs` starts one, and a PR review through its queue (see [PR review](#pr-review)). The request needs `capability` `agent:opencode`, and the project needs the `llm:agent` scope and an explicit policy entry for the model and the account `owner` (`AGENT_PROJECT_POLICY`, or the legacy policy). A PR review needs no policy entry: its grant comes from the settings. Without `AGENT_OPENCODE_RUNS_ENABLED` the api answers `503`.

### Who starts and claims it

- The api stores the run as a pending job of `agent:opencode`.
- `opencode_run_loop()` runs in the api, in every web worker. When no run is waiting, it checks again after `CLAIM_S` (2 s). It waits while a sign-in is active.
- Before it claims a run, it takes the lease `LANE` (`__opencode__`, `run`). The lease is shared by all web workers, so only one run goes at a time.
- It claims one run and executes it with `OpenCodeCLI`.

### The steps

1. The executor checks the switch. A run with the switch off ends as `route_disabled`.
2. `billing_mode()` asks the box for `GET /v1/run/check`. A refusal ends the run with its class. A used-up limit makes the run wait.
3. The box checks the sign-in and the account. Then it starts the task with `POST /v1/run`.
4. The box checks the limits again, deletes the CLI's old sessions, and runs the CLI in the task folder.
5. When the CLI ends, the box checks the spend, deletes the sessions again, reads the limits, and lists the files of the task folder.
6. The api polls `POST /v1/run/poll` and writes the events to the run. When nothing new came, it waits 0.5 s (`POLL_S`) before the next poll.

### Events

| From the CLI | Run event |
|---|---|
| The session id | `session.assigned` |
| Text | `message.delta` |
| A tool call and its result | `tool.call` and `tool.result` (outputs cut at 16 KB) |
| A step's token counts | run usage (`usage`) |
| The model that answered | `model.observed` (`opencode_session`) |
| A file left in the task folder | `file.changed`, with its content if it is within the caps |
| The end, without error | `run.completed`, with the text after the last tool call as its final text |
| The end, with an error | `run.failed` with its class, or `run.waiting_quota` for a used-up limit |
| The spend of the CLI attempt, once it has ended | `run.spend`, with `charged` `no`, `yes` or `unknown` |

The billing check that passed before the run is a `billing.attested` event. The limits are not an event. They are kept in the login status (see [Only the subscription pays](#only-the-subscription-pays)).

`run.spend` is stored by the executor when an OpenCode attempt has ended, before the run's end event. It is stored for every outcome: completed, failed, timed out, cancelled, or waiting for quota. It is not a terminal event. There is no migration.

- `yes`: the CLI's record shows a charge.
- `unknown`: the spend could not be read. For example, the container did not answer, the model came from another provider, or the check was `unverified`.
- `no`: a checked zero. Also when nothing was started.

### What a run accepts

- Only a prompt. `allowed_tools`, client tools, attachments, `session_id` and a profile other than `ephemeral` are refused: `422` at the api, `tool_invalid` in the run.
- The prompt is at most 200,000 characters at the api.
- The model must be `opencode-go/<name>`. Any other model is refused as `provider`.
- There is no resume. Each task starts a new CLI session, and the sessions are deleted after it.
- Files: when the run ends, the files of the task folder are listed. Content is sent only for the first 20 files, each at most 256 KB and at most 1 MB together. Other files are listed without content. Symbolic links are skipped. See [Limits](#limits).

### Cancel, time and loss

- **Cancel**: the api asks the box to stop the run (`cancel()`, `POST /v1/run/cancel`). The CLI gets SIGTERM and 5 s to cancel its session. Then its process group is killed. The box checks the spend, deletes the sessions and reads the limits, which takes at most 30 s. The api waits up to 60 s for the answer. The lane's own grace is at least 65 s (`CANCEL_S` + 5, in `lane_config()`), so the answer about the spend is not cut off by `AGENT_CANCEL_GRACE_S` (15 s). The run ends as `cancelled`.
- **Wall time**: the run's `wall_timeout_s` ends it as `timed_out`. The container also stops any task after 7500 s.
- **Idle**: the run's `idle_timeout_s` ends it as `timed_out` when no event comes for that long.
- **Lost api**: the container stops a task when the api has not polled for 60 s. The run is recorded as `worker_lost`.
- **Lost container**: when the api gets no answer for 20 s, the run fails as `worker_lost`. A restarted container does not know the run and answers `unknown_run`, which also fails it as `worker_lost`.
- A run lost to `worker_lost` is never run again. A CLI run has side effects.

### Quota waiting

A used-up limit before the run, or a limit reached in the middle of it, makes the run wait (`run.waiting_quota`). The run is queued again and starts later. With a reset time, it waits until that time plus a margin. Without one, it waits with backoff. This is the same wait as for the other agent runs.

## PR review

OpenCode Go is the first model that reviews the Office's pull requests. The step exists only for these reviews. The stored queue, its version and every other caller and queue stay as they are.

### Who gets it

- Queue `agent.office.qa`, project 2 (Vera), `workflow` `office-qa`: the PR review.
- The dispatcher's second look on the same queue (`workflow` `server-dispatcher`) gets no OpenCode step. It runs the stored steps only: Sonnet 5.5, then Sol 6.1.
- `lead()` adds the step per request. It applies only to a text-only request with `response_format` `json_object`, without tools, a pinned model, `key_tier` or `subscription_models`. The marker is the existing `workflow` field. No new queue is needed.

### Settings

- `AGENT_OPENCODE_QA_MODEL`: the OpenCode Go model, for example `opencode-go/glm-5.3`. `glm-5.3` also works. Empty (default) means off. Any other provider prefix is refused and logged as an error, and PR reviews then skip OpenCode.
- `AGENT_OPENCODE_QA_TIMEOUT_S` (default `300`): the time of one review. The queue's run deadline and the `wait_s` of the submit answer grow by it, so the stored steps keep their full time.
- The step also needs `AGENT_OPENCODE_ENABLED=true` and `AGENT_OPENCODE_RUNS_ENABLED=true`. `docker-compose.opencode.yml` passes all four to the api.
- The grant is only for this route. It comes from these settings. The project agent policy is not widened.

### When OpenCode is skipped

`problem()` skips OpenCode at once, so Sonnet takes the review, when:

- OpenCode or its runs are switched off, or the model setting is empty or not usable.
- The project may not use agent runs.
- The subscription account is logged out.
- A sign-in is in progress.
- Another OpenCode run is running or waiting to start.
- A known limit has not reset yet.
- The state cannot be read.
- An OpenCode run in the last 24 hours (`CHARGE_PAUSE`) has a `run.spend` of `yes` or `unknown`, or has `billing.attested` but no `run.spend`. This is logged as an error. The pause covers every OpenCode run, not only reviews, and the outcome of the run does not matter. A run with `no`, or one refused before its start, gives no pause.

A run that has `billing.attested` but no `run.spend` lost its executor (for example, an api restart) before the spend was read; its 24 hours count from the start of the run. So an api restart during a review pauses the reviews on OpenCode for 24 hours. Sonnet and Sol take them. An OpenCode run made in the last 24 hours by an older version, before `run.spend` existed, counts as unknown.

`run_problem()` repeats the grant right before the run. A refusal has the error class `opencode_not_allowed`.

### Failures

A started run that fails returns the job to the queue: Sonnet, then Sol. The failures are: balance open, limit, `quota_unknown`, `auth_failed` (not signed in), `worker_lost`, `route_disabled`, `billing_mode_refused`, `timeout`, no start within 20 s, and a wrong answer. A review never waits for a limit reset. OpenCode is asked at most once per job. All spending checks of the run stay (see [Running a task](#running-a-task)).

### Answer format

The answer must be a JSON object with a boolean `approved` and a non-blank string `reason` (`VERDICT_FORMAT`). Anything else is `invalid_json`, including JSON inside a code fence, and Sonnet answers instead. The caller gets the same answer shape as before. `route.chosen` shows provider `opencode-sub` and model `opencode-sub/<name>`.

### Reading the review

The project's policy does not list the OpenCode model. So `read_violation()` (`agent/opencode_qa.py`) opens the run by the grant it was started with: project 2, capability `agent:opencode`, workflow `office-qa`, queue `agent.office.qa`, as stored in the job. This holds for `GET /v1/jobs/{id}`, `GET /v1/deep/{id}`, `POST /v1/jobs/wait`, the job list, `GET /v1/agent/runs/{id}` and its events.

It does not depend on the switches or on `AGENT_OPENCODE_QA_MODEL`. A review that has started stays readable after they are off. The scope `llm:agent`, the agent permission of the project and a project policy are still required. Other projects and other OpenCode runs stay closed (`model_not_allowed`). Cancel needs only the scope, as before.

### Turning it on for PR reviews

The owner's OK is needed. Do these steps in this order.

1. Vera (repo muai) must accept provider `opencode-sub` in `served_by` of `vera3/shared/vera_shared/llm/subscription_route.py`. Deploy that first. Otherwise Vera rejects OpenCode verdicts as an unverified model.
2. Sign OpenCode in, set the $0 budget, and pass one trial run, as this document already describes for tasks (see [Billing notice for the owner](#billing-notice-for-the-owner)).
3. Set `AGENT_OPENCODE_ENABLED=true`, `AGENT_OPENCODE_RUNS_ENABLED=true` and `AGENT_OPENCODE_QA_MODEL` in the server `.env`. Recreate the api: `docker compose up -d --force-recreate api`.
4. Check one PR review. `route.steps` must start with `opencode-sub`.

### Rollback for PR reviews

- Empty `AGENT_OPENCODE_QA_MODEL`: only the reviews leave OpenCode.
- `AGENT_OPENCODE_RUNS_ENABLED=false`: all OpenCode runs stop.

Recreate the api after the change. Jobs already on OpenCode go to Sonnet by themselves. No database change is needed.

### Not verified

The review quality and speed of a live model are not verified. The tests use a fake CLI.

## Only the subscription pays

A task may cost only the subscription. The Broker checks this before, during and after each run. A failed check ends the run with the error class listed below.

### Before

- Browser sign-in only. Every account in the CLI's own list must be an OAuth sign-in. An API key in the CLI gives `api_key`.
- All three limit windows must be known: `5h`, `week` and `month`. If one is missing, the run fails as `quota_unknown`.
- No paid budget: if the CLI's usage limits answer shows any budget above 0, the run is refused as `balance_open`. No budget at all is accepted on the owner's word that Use balance is off.

Nothing starts before these checks pass, so no model is called.

### During

- A step with `cost` above 0 stops the run as `balance`. A step with no `cost`, or one that is not a number, stops it as `unverified`.
- An error of type `provider.budget-limit` or `provider.model-budget-limit`, an HTTP 402, or a `go_balance` text stops the run as `balance`.

### After

`audit()` reads the CLI's own session record of the run:

- The run's session must be in the record. If it is not, the result is `unverified`.
- Every session must have a cost of 0. Any cost above 0 is `balance`.
- Every model that answered must come from the provider `opencode-go`. Any other provider is `provider`.
- If the record cannot be read, the result is `unverified`.

The models that answered are sent as `model.observed` events. A finding fails the run, even when the answer was complete. No `run.completed` is sent then.

Every one of these ends with the error class `billing_mode_refused`. The message says which check failed. The error text of the CLI is not sent.

### Limits in the login status

The three windows (`5h`, `week` and `month`) are stored in `agent_login_status.quota_reading`, with the time they were measured. `store_reading()` writes them. It writes only for a logged-in account.

## Limits

- **Login home**: 256 MB (`HOME_LIMIT`). The box checks it before each CLI start, and every second while a task runs. Over the limit the run fails as `workspace_disk_full`.
- **Task folder**: 32 MB (`WORK_LIMIT`), inside the 128 MB scratch tmpfs. Over the limit the run fails as `workspace_disk_full`.
- **Container memory**: 512 MB, tmpfs included (`mem_limit`). In CI it was 14 MB idle and 317 MB at the peak with the CLI. The CLI gets `oom_score_adj` 1000, so it is the first process the kernel kills.
- **File size**: 64 MB at most for any file (`fsize`).
- **Processes**: 128 at most (`pids_limit`).
- **Request**: a task request is at most 2 MB (`TASK_LIMIT`). The api takes at most 200,000 characters of prompt.
- **Output**: a tool output or argument is cut at 16 KB (`OUTPUT_LIMIT`).
- **Answers of the CLI's server**: at most 8 MB (`ANSWER_LIMIT`). One line of CLI output: at most 8 MB (`LINE_LIMIT`).
- **Files reported**: at most 100 files are listed (`5 * FILES_MAX`). Content is sent for the first 20 (`FILES_MAX`), each at most 256 KB (`FILE_LIMIT`), at most 1 MB together (`FILES_LIMIT`).
- **Sessions**: the CLI's sessions are deleted before and after every run (`forget_sessions`).
- **Time**: a task runs at most 7500 s (`RUN_MAX_S`). Without a poll for 60 s it is stopped (`LOST_S`). The spend check after a stop takes at most 30 s (`AUDIT_S`). The CLI gets 5 s after SIGTERM (`STOP_S`). The box looks at the limits and the sizes every second (`WATCH_S`).

## Known limits

- No Telegram alert for this login. The subscription alerts do not cover it, because the monitor does not get `AGENT_OPENCODE_ENABLED`.
- Sign-out deletes the token here even when the Console did not confirm the revocation.
- The external console front end must show `user_code` and `notice`, and offer the sign-out action. The api only returns them.
- The task path has not been tried with the real subscription.
- When OpenCode reports no charge for a step, the CLI may fill in an estimate from its price list. The Broker cannot tell it from a real charge and stops the run as `balance`. A step with no `cost` at all is `unverified`.
- Files over the caps are listed without content.
- After a charge the owner sees the error on the run. A charge found when a run is cancelled is also logged as an error in the api log. No separate alert is sent.

## Console API

See [api.md](api.md#subscription-accounts): `user_code`, `can_sign_out`, `notice`, `notice_url` and `console_subscription_logout`.

## Code

| Name | Where | Role |
|---|---|---|
| `OPENCODE_CAPABILITY` | `constants.py` | The capability `agent:opencode`; not in `AGENT_CAPABILITIES` |
| `store_reading` | `quota_reading.py` | Keeps the three limit windows in the login status |
| `PROVIDER`, `MODEL` | `opencode_runner.py` | The provider `opencode-go` and the pattern of a task's model |
| `LIMITS_PATH` | `opencode_runner.py` | The CLI's usage limits route |
| `ANSWER_LIMIT`, `OUTPUT_LIMIT`, `POLL_LIMIT` | `opencode_runner.py` | Sizes of the CLI's answers, tool outputs and polled events |
| `FILES_MAX`, `FILE_LIMIT`, `FILES_LIMIT` | `opencode_runner.py` | Caps of the files sent with a run |
| `Refused` | `opencode_runner.py` | A refusal with a fixed code |
| `Server` | `opencode_runner.py` | The CLI's own server of one task; `ask()` calls it |
| `server_url` | `opencode_runner.py` | Reads the loopback address of the CLI's server |
| `Limits` | `opencode_runner.py` | The three windows, the reset time and the balance; `problem` and `view()` |
| `read_limits` | `opencode_runner.py` | Reads the limits answer of the CLI |
| `ask_limits` | `opencode_runner.py` | Asks the CLI for the limits |
| `error_code` | `opencode_runner.py` | Maps an error of the CLI to a fixed code |
| `audit` | `opencode_runner.py` | Checks the CLI's session record for any spend |
| `forget_sessions` | `opencode_runner.py` | Deletes the CLI's sessions |
| `Run` | `opencode_runner.py` | One task in the box: `add()`, `end()`, `poll()`, `set_limits()`, `feed()` |
| `work_files` | `opencode_runner.py` | Lists the files of the task folder |
| `add_files` | `opencode_runner.py` | Adds the file events of a task |
| `AWAY_S`, `POLL_S`, `CLAIM_S`, `CANCEL_S`, `LANE` | `opencode_cli.py` | Times of the api's polls, claims and stops, and the lease of the lane |
| `OpenCodeCLI` | `opencode_cli.py` | The adapter of `agent:opencode`: `billing_mode()`, `attestation()`, `list_models()`, `export_artifacts()`, `start()`, `cancel()` |
| `RunSpend` | `events.py` | The event `run.spend`, with `charged` `no`, `yes` or `unknown` |
| `_charged`, `OpenCodeCLI.spend` | `opencode_cli.py` | The spend of an attempt as a fact (a checked zero, a charge or unknown); the executor stores it as `run.spend` |
| `failure` | `opencode_cli.py` | Maps a fixed code to a run failure |
| `lane_config` | `opencode_cli.py` | The execution settings of the lane |
| `run_next` | `opencode_cli.py` | Claims and executes one run, if the lane is free |
| `opencode_run_loop` | `opencode_cli.py` | The lane's loop in the api |
| `AUDIT_S`, `LINE_LIMIT`, `LOST_S`, `RUN_MAX_S`, `STOP_S`, `TASK_LIMIT`, `WATCH_S`, `WORK_LIMIT` | `opencode_box.py` | Times and sizes of a task in the box |
| `Box.check` | `opencode_box.py` | `GET /v1/run/check` |
| `Box.start_run` | `opencode_box.py` | `POST /v1/run` |
| `Box.cancel_run` | `opencode_box.py` | `POST /v1/run/cancel` |
| `AGENT_OPENCODE_RUNS_ENABLED` | `config.py` | The switch of tasks, default `false` |
| `AGENT_OPENCODE_QA_MODEL`, `AGENT_OPENCODE_QA_TIMEOUT_S` | `config.py` | The model of the PR reviews (empty = off) and the time of one review, default 300 s |
| `lead`, `problem`, `run_problem`, `read_violation`, `_spend_doubt`, `configured_model`, `is_opencode` | `opencode_qa.py` | Add the PR review step, skip checks, grant before the run, read gate of a review, the pause check on the spend, model setting, routing id check |
| `QUEUE`, `WORKFLOW`, `PROJECT`, `CHARGE_PAUSE`, `VERDICT_FORMAT` | `opencode_qa.py` | Queue `agent.office.qa`, workflow `office-qa`, project 2, 24 h pause after a charged or unknown spend, answer format |
