# OpenCode Go sign-in and tasks

## What it is

The owner signs the Broker in to the official OpenCode CLI with an OpenCode Go subscription. The Broker can show the sign-in status, sign out again, and run up to three tasks at a time through the CLI, with the tools of the client (see [Tools of the client](#tools-of-the-client)).

A task starts only when `AGENT_OPENCODE_RUNS_ENABLED` is on and a project with the `llm:agent` scope asks for it (see [Running a task](#running-a-task)). The Broker's jobs and chains can use the subscription's models too (see [Models](#models)).

OpenCode Go is a subscription provider of the Broker, like `claude-sub` and `codex-sub`: provider `opencode-sub` in `PROVIDERS` (`providers/subscriptions.py`), capability `agent:opencode`. It is not in `AGENT_CAPABILITIES`, which are the lanes of the worker containers; the api runs this lane itself. Its one login is `owner`, so it is not a project account choice (`agent/account_choices.py`). The rules of its models, chains and pins are in [Models](#models).

The feature is off by default. `AGENT_OPENCODE_ENABLED` (`config.py`, default `false`) turns on the sign-in card and the api's login loop. `AGENT_OPENCODE_RUNS_ENABLED` (default `false`) turns on tasks. It needs `AGENT_OPENCODE_ENABLED` too. With the flags off, the subscriptions page is as before.

Provider id: `opencode-sub`, account id `owner`. The models of a task are `opencode-go/<name>`.

## Parts

| Part | Where | Role |
|---|---|---|
| Box | `src/aibroker/agent/opencode_box.py`, container `agent-opencode` | Runs the CLI, owns its login home, runs up to `RUNS_MAX` (3) tasks at a time, answers the api on a Unix socket |
| Runner | `src/aibroker/agent/opencode_runner.py` | Runs in the box beside the CLI: reads its answers, checks the limits, builds the task events |
| Tools | `src/aibroker/agent/opencode_tools.py` | `ToolServer`: the MCP server of a task that offers the client's tools to the CLI, on the loopback of the box |
| Driver | `src/aibroker/agent/opencode_login.py` | `opencode_login_loop()` in every web worker; moves sessions between the database and the box, and reads the list of models into the model table |
| Lanes | `src/aibroker/agent/opencode_cli.py` | `OpenCodeCLI`, the adapter of `agent:opencode`, and `opencode_run_loop()`, which runs `AGENT_CONCURRENCY_OPENCODE` lanes that claim the runs |
| Models | `src/aibroker/agent/opencode_qa.py` | The OpenCode rules of the queues: list checks, the image rule, the answer format of a PR review (`workflow` `office-qa`) |
| Image | `infra/opencode-worker/Dockerfile` | Official CLI, Python, `opencode_box.py`, `opencode_runner.py` and `opencode_tools.py`, nothing else |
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

Socket `/run/aibroker-agent-opencode/box.sock`, HTTP/1.1, JSON. Bodies are at most 256 bytes, except `POST /v1/run` and `POST /v1/run/answer`, which take up to 2 MB (`TASK_LIMIT`). A body must arrive within 2 s.

| Request | Answer |
|---|---|
| `GET /v1/login` | Current sign-in: `id`, `state`, `error`, `url`, `code`, `label`. `{"id": null, "state": null}` if none |
| `POST /v1/login` `{"id": n}` | Starts sign-in `n`. A different running sign-in is cancelled first. A repeat returns the current one. Refused with `task_running` while a task runs |
| `POST /v1/login/install` `{"id": n}` | Makes a ready sign-in the live login. A repeat changes nothing |
| `POST /v1/login/cancel` `{"id": n}` | Cancels `n`. `{"state": null}` if `n` is not the current sign-in |
| `GET /v1/status` | `logged_in`, `label`, `reason` (`signed_out`, `api_key`, `needs_auth`). While tasks run it answers with the account found when they started |
| `POST /v1/logout` | Revokes the token at OpenCode if the CLI can, then deletes the live home. Refused with `busy` while a task or a sign-in runs |
| `GET /v1/run/check` | Checks that a task may start: sign-in and no used-up limit. Starts the CLI for it, no model is called. Answers `problem` (`null` or `limit`), `reset_at`, `windows` and the original `measured_at`. While tasks run, it answers the last limits a task read, and starts no CLI |
| `GET /v1/models` | `{"models": [{"id", "context_tokens"}]}`: the models of the subscription (see [Models](#models)). Asks the CLI's list; no model is called |
| `POST /v1/run` `{"id": n, "model": "opencode-go/<name>", "prompt": "...", "tools": [...]}` | Starts task `n`. `tools` is optional: the client's tools (see [Tools of the client](#tools-of-the-client)). A repeat of a remembered `n` (the 8 latest finished tasks, `RUNS_KEPT`) changes nothing. Refused with `busy` while three tasks (`RUNS_MAX`) or a sign-in run |
| `POST /v1/run/poll` `{"id": n, "after": k}` | The events after number `k`: `{"events": [...], "next": m}`. Events before `k` are forgotten. At most 1 MB of events per answer. A `call` event asks the api for the client's result of a tool call |
| `POST /v1/run/cancel` `{"id": n}` | Stops task `n` and answers when its sessions are deleted: `{"id": n}` |
| `POST /v1/run/answer` `{"id": n, "call": c, "text": "...", "error": false}` | The client's result of tool call `c` that task `n` waits for: `{"id": n}`. `409 no_call` when no call waits for it. See [Tools of the client](#tools-of-the-client) |

Errors: `409` with a fixed code (`busy`, `policy`, `disk`, `not_ready`, `unknown_login`, `no_answer`, `cli_failed`, `not_connected`, `task_running`, `unknown_run`, `no_call`, `provider`, `no_limits`, `no_models`, `api_key`, `signed_out`, `needs_auth`), `400 bad_request` (also for an empty prompt), `404 not_found`, `500 internal`. The errors of a task are events of that task, not answers of these requests.

## Isolation

- Own user, uid 10003. Own volume `agent_opencode_auth`, mounted in this container only.
- The socket is in volume `agent_opencode_rpc`, owned by 10003 with group 10001 (the api), mode 0660.
- Network `opencode_egress`: a bridge with internet access only. No other service is on it.
- No environment variables, secrets, database or Docker socket. The CLI gets its own environment, built from nothing: a fixed PATH and locale, home and XDG paths in scratch, autoupdate and model fetching off.
- Read-only root filesystem. Scratch is a 384 MB tmpfs. Each task has its own folder in it (`home`, `tmp`, `config`, `cache` and `run`), removed when the task ends. The folder `state` is shared, because the CLI keeps there the lock that lets only one process renew the sign-in. Scratch is emptied when no task is left. All capabilities dropped, `no-new-privileges`.
- The numbers are in [Limits](#limits).
- Idle, the container is only the small Python server. The CLI runs only while a sign-in, a check or a task needs it.

## Policy

`POLICY` in `opencode_box.py` is written to `/etc/opencode/opencode.json` at image build (`--print-policy`), mode 0444, root-owned. It allows only the `opencode-go` provider and the `opencode` integration.

For a task it allows four file tools, `read`, `edit`, `glob` and `grep`, and the client's tools of the MCP server `broker` (see [Tools of the client](#tools-of-the-client)). It denies every other action, including the shell, web access, subagents and any path outside the task folder. A shell could read the login. It denies every other MCP server, plugins, skills, web search and server pairing. It turns off autoupdate, sharing and snapshots. Snapshots would copy the task's files to the login volume.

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

Before the first sign-in, turn off **Use balance** on the Go subscription page. See https://opencode.ai/docs/console/go/#usage-beyond-limits
The card shows this notice (`notice`, `notice_url`). The Broker does not check it: the owner confirmed on 2026-12-27 that Use balance is off. OpenCode then works like the Claude and Codex subscriptions, and a used-up subscription only stops the run.

## Updating the CLI

`OPENCODE_VERSION` and `OPENCODE_SHA256` are build arguments in `infra/opencode-worker/Dockerfile`. Change both together, using the release's SHA256SUMS. The build stops on a checksum mismatch.

The workflow `.github/workflows/opencode-image.yml` builds the image and runs `infra/opencode-worker/check_image.py`. The check asks for status, a sign-in link and then cancels; nobody signs in. It checks that the CLI loaded every policy and permission statement. It also starts the CLI's server and one task without a sign-in, which must be refused. Then it runs three tasks at once, each with the tools of a client, and checks that the CLI connects to the tool server in every one. Last, it prints image size and memory. The image is about 410 MB unpacked: the CLI is 271 MB, the Python base is shared with the other images. It runs on pull requests that touch these files. It is not a deploy gate.

## Turning it on

This needs the owner's OK. The deploy script does not build, start or update this container.

1. Add `docker-compose.opencode.yml` to `COMPOSE_FILE` in `.env`, after `docker-compose.yml`.
2. `docker compose --profile opencode build agent-opencode`. Build the image again from this version, even if sign-in was on before: the box needs the task requests.
3. Set `AGENT_OPENCODE_ENABLED=true` in `.env`.
4. Only for tasks: set `AGENT_OPENCODE_RUNS_ENABLED=true` in `.env`. The run loop starts only when both flags are on. `AGENT_CONCURRENCY_OPENCODE` (1 to 3, default 3) sets how many tasks run at a time.
5. `docker compose --profile opencode up -d agent-opencode`
6. Recreate the api: `docker compose up -d --force-recreate api`. It needs the flags and the socket volume.

## Rollback

Set `AGENT_OPENCODE_RUNS_ENABLED=false` in `.env` to stop new tasks, or `AGENT_OPENCODE_ENABLED=false` to stop everything. Recreate the api, and stop the container with `docker compose --profile opencode stop agent-opencode`. The login volume is kept. A task in flight is stopped when the api restarts, and it fails as `worker_lost`.

## Running a task

A task is one prompt sent to an OpenCode Go model through the CLI. Only `POST /v1/agent/runs` starts one. The request needs `capability` `agent:opencode`, and the project needs the `llm:agent` scope and an agent policy. The model and the account `owner` are checked by `policy_violation()` (see [Who may use it](#who-may-use-it)). Without `AGENT_OPENCODE_RUNS_ENABLED` the api answers `503`.

### Who starts and claims it

- The api stores the run as a pending job of `agent:opencode`.
- `opencode_run_loop()` runs one loop per lane in the api, in every web worker. When no run is waiting, a loop checks again after `CLAIM_S` (2 s). The loops wait while a sign-in is active.
- Each lane has its own lease, `__opencode__` with `run-0`, `run-1` and so on, up to `AGENT_CONCURRENCY_OPENCODE`. Before it claims a run, a lane takes its lease. The leases are shared by all web workers, so at most that many runs go at a time.
- It claims one run and executes it with `OpenCodeCLI`.

### The steps

1. The executor checks the switch. A run with the switch off ends as `route_disabled`.
2. `billing_mode()` asks the box for `GET /v1/run/check`. A refusal ends the run with its class. A used-up limit makes the run wait.
3. The box checks the sign-in and the account. Then it starts the task with `POST /v1/run`. A box that runs three tasks, or a sign-in, refuses it with `busy`, and the run fails as `account_unavailable`.
4. The box checks the limits again, deletes the CLI's old sessions, and runs the CLI in the task folder.
5. When the CLI ends, the box reads the models that answered, deletes the sessions again, reads the limits, and lists the files of the task folder.
6. The api polls `POST /v1/run/poll` and writes the events to the run. When nothing new came, it waits 0.5 s (`POLL_S`) before the next poll.

### Events

| From the CLI | Run event |
|---|---|
| The session id | `session.assigned` |
| Text | `message.delta` |
| A tool call and its result | `tool.call` and `tool.result` (outputs cut at 16 KB) |
| A call of a client tool | `tool.call` with its call id, and `tool.result` with the output withheld. See [Tools of the client](#tools-of-the-client) |
| A step's token counts | run usage (`usage`) |
| The model that answered | `model.observed` (`opencode_session`) |
| A file left in the task folder | `file.changed`, with its content if it is within the caps |
| The end, without error | `run.completed`, with the text after the last tool call as its final text |
| The end, with an error | `run.failed` with its class, or `run.waiting_quota` for a used-up limit |

The billing check that passed before the run is a `billing.attested` event. The limits are not an event. They are kept in the login status (see [Only the subscription pays](#only-the-subscription-pays)).

### What a run accepts

- A prompt, and the client's tools when the job has them (see [Tools of the client](#tools-of-the-client)). `allowed_tools`, attachments, `session_id` and a profile other than `ephemeral` are refused: `422` at the api, `tool_invalid` in the run.
- The prompt is at most 200,000 characters at the api.
- The model must be `opencode-go/<name>`. Any other model is refused as `provider`.
- Who may start it is the rule of [Who may use it](#who-may-use-it). The project's model and account lists do not limit it.
- There is no resume. Each task starts a new CLI session, and the sessions are deleted after it.
- Files: when the run ends, the files of the task folder are listed. Content is sent only for the first 20 files, each at most 256 KB and at most 1 MB together. Other files are listed without content. Symbolic links are skipped. See [Limits](#limits).

### Cancel, time and loss

- **Cancel**: the api asks the box to stop the run (`cancel()`, `POST /v1/run/cancel`). The CLI gets SIGTERM and 5 s to cancel its session. Then its process group is killed. The box deletes the sessions and reads the limits, which takes at most 30 s. The api waits up to 60 s for the answer. The lane's own grace is at least 65 s (`CANCEL_S` + 5, in `lane_config()`), so the stop is not cut off by `AGENT_CANCEL_GRACE_S` (15 s). The run ends as `cancelled`, also while it waits for a client tool result.
- **Wall time**: the run's `wall_timeout_s` ends it as `timed_out`. The container also stops any task after 11100 s.
- **Idle**: the run's `idle_timeout_s` ends it as `timed_out` when no event comes for that long.
- **Lost api**: the container stops a task when the api has not polled for 60 s. The run is recorded as `worker_lost`.
- **Lost container**: when the api gets no answer for 20 s, the run fails as `worker_lost`. A restarted container does not know the run and answers `unknown_run`, which also fails it as `worker_lost`.
- A run lost to `worker_lost` is never run again. A CLI run has side effects.

### Quota waiting

A used-up limit before the run, or a limit reached in the middle of it, makes the run wait (`run.waiting_quota`). The run is queued again and starts later. With a reset time, it waits until that time plus a margin. Without one, it waits with backoff. This is the same wait as for the other agent runs.

### Quota in the provider console

The OpenCode login worker refreshes the three quota windows through the read-only box check without submitting a model turn. Cached readings retain their original timestamp and are never carried across a new sign-in. The owner-only provider response includes used and remaining percentages, reset times, freshness, and recorded runs by observed response model for 24 hours and seven days. Unrecorded values and ambiguous model attribution stay unknown. The journal does not cover traffic outside the Broker or provide statements for the subscription and overage.

Read and write cache tokens are counted separately. A run whose usage spans retries remains in the journal without a model attribution. If any included record lacks a token count, that total is unavailable. A zero in an old OpenCode event may have replaced an omitted field, so only measured zeros from the new events are reported as zero. The Broker does not estimate a USD total from another provider's prices for a model with the same name.

## Tools of the client

A task can offer the client's tools to the model, as Claude and Codex do. The job names them with `tools` (and `tool_choice`). The model calls a tool, the api gets the client's result for that call, and the task goes on with it.

- **The server.** For each task the box starts `ToolServer` (`opencode_tools.py`) on a free port of its loopback. The server takes a bearer key made for the task, answers `POST` only, and reads a body of at most 256 KB (`BODY_LIMIT`). The CLI gets it in `OPENCODE_CONFIG_CONTENT` as the MCP server `broker` (`SERVER`). The CLI names each tool `broker_<name>` (`PREFIX`). `clean_tools()` checks the declared tools: at most 64 (`TOOLS_MAX`), each with a name of letters, digits, `_` and `-` of up to 51 characters, an object as `inputSchema`, and a description. Two tools cannot have the same name.
- **A call.** A call of the model becomes a `call` event of the poll. The api publishes it with the same exchange as for Claude and Codex (`publish_call` and `take_result` in `client_tools.py`), waits for the client's result, and returns it with `POST /v1/run/answer`. One call is open at a time: the next one waits for the answer to the last.
- **Wrong arguments.** When the arguments do not match the schema, the model gets the error text and may call again. This happens at most `AGENT_TOOL_ARG_RETRIES` times in a run. After that the run fails as `client_tool_protocol`.
- **Terminal result.** A result that the client marks as terminal (only for a tool in the job's `terminal_tools`, see [subscription-tool-loop.md](subscription-tool-loop.md)) ends the task. The api stops the CLI, and the run completes with no final text. A call after that fails the run as `client_tool_protocol`.
- **Required tool.** With `tool_choice` `required` or a named tool, the prompt gets one more sentence that asks for a call. A run that ends without a call of the client's tools fails as `client_tool_protocol`, and the job goes on to the next step.
- **Stopping.** If the CLI ends while a call waits, the run fails as `client_tool_protocol`. A cancel ends the wait as `cancelled`.
- **Limits.** The arguments and results have the limits of `client_tools.py` (`MAX_CALLS`, `MAX_ARGUMENT_BYTES`, `MAX_RESULT_BYTES`). A request waits for the client's result for up to 7500 s (`EXECUTION_MS`).
- **Switches.** OpenCode has no switch of its own for these tools, and no list of verified models. They are on for every OpenCode model while OpenCode runs are on (`subscription_tools_enabled` and `subscription_tools_accepted` in `providers/subscriptions.py`). `job_contract.py` does not refuse `tools` for an `opencode-sub` pin.
- **Use.** The tools let an OpenCode step serve the Sniffer catalog handoff of `chat:sales` and `agent.sniffer`, as the Claude and Codex steps do (see [api.md](api.md)).
- **Not taken.** Attachments, `allowed_tools` and session resume are refused (see [What a run accepts](#what-a-run-accepts)).
- **Checks.** CI runs the real CLI with three tasks at once, each with the tools of a client, and checks that each connects to the tool server (see [Updating the CLI](#updating-the-cli)). A tool call by a live model is not verified.

## Models

OpenCode Go is an ordinary subscription provider of the Broker, like `claude-sub` and `codex-sub`. Its models are `opencode-sub/<name>`. They are in `GET /v1/models`, on the models page of the console and in every chain (route queue), and they can be pinned. The list comes from the subscription itself. No model is called to read it.

Two switches turn it on: `AGENT_OPENCODE_ENABLED` and `AGENT_OPENCODE_RUNS_ENABLED` (`config.py`). `Settings.opencode_runs` is true only when both are on. There is no other setting for the models.

### The list

- The api asks the container for the list with `GET /v1/models` (`Driver.read_models()`, `Box.models()`). The box reads the CLI's own list (`/api/model`) with `ask_models()`. The CLI fills its list in the first seconds after its start, so the box tries up to `MODELS_TRIES` (20) times, `MODELS_PAUSE_S` (1 s) apart.
- `read_models()` (`agent/opencode_runner.py`) keeps only the models of provider `opencode-go` that are enabled and have text output. Models of the CLI's paid provider `opencode` are left out.
- The list is read after the start, after a sign-in, and then every hour (`MODELS_S`, 3600 s). A failed read is tried again after `MODELS_RETRY_S` (120 s). The read happens only while both switches are on and the account is logged in.
- `sync_offered()` (`services/model_refresh.py`) writes the models to `broker_models` as `opencode-sub/<name>`, with pricing `subscription`. A new model is on and verified at once, without a probe. The owner's switch-off stays.
- A model that left the list is kept, unverified, with the reason "the subscription does not offer it now" (`NOT_OFFERED`). It comes back with the list. A failed or empty read changes nothing. Nothing is deleted.
- These models cannot be added or probed by hand (`services/model_admin.py`).

### Who may use it

- Any project that may use agent runs and has an agent policy (`policy_violation()`, `agent/policy.py`). Without an agent policy the job is refused as `agent_policy_missing`. The project's model and account lists do not restrict it. The one account is `owner`.
- Reading a started job uses the same rule, also after the model has left the list or the switches are off. This covers `GET /v1/jobs/{id}`, `GET /v1/deep/{id}`, `POST /v1/jobs/wait`, the job list, `GET /v1/agent/runs/{id}` and its events.

### Chains and pins

- A chain step `opencode-sub/<name>` follows the rules of the other subscription steps (`_subscription_step_problems`, `routing/queues.py`). The queue's capability must have a subscription route, and the step needs a model of its subscription.
- While no list has been read yet, a stored step is kept and skipped until the list is there (`list_unread()`, `agent/opencode_qa.py`).
- A pin, `model: "opencode-sub/<name>"` on `POST /v1/jobs`, is refused with `503` while the switches are off. A chain skips its OpenCode steps while they are off.

### Waiting and skipping

- No attachments. For a request with an image, the OpenCode steps are left out, and the models that see images answer (`subscription_primary.hand_off()`, `subscription_only.request_problem()`). If none is left, the step is skipped as "image input, no vision".
- The tasks share the lanes of all web workers, at most `AGENT_CONCURRENCY_OPENCODE` at a time. A job waits for a lane at least 60 s (`OPENCODE_QUEUE_TIMEOUT_S`, `services/subscription_primary.py`), or longer if the queue sets a longer wait. The wait is never longer than the step's time budget. Then the next step answers.
- A signed-out account or a known limit skips the step (`account_block()`, `services/subscription_chain.py`).
- The dispatcher's second look (`workflow` `server-dispatcher`) on `agent.office.qa` runs the chain without OpenCode. It waits under 9 s, less than the CLI needs to start (`for_request()`). A Go-only chain returns HTTP 503 on a new submission. An idempotent replay returns the job created by the original submission before this check. A job already queued when such a version becomes active is refused before any provider attempt and ends with a route error that records the skipped steps. Ordinary Office reviews can still use a Go-only chain.

### PR review format

- `verdict_format()` (`agent/opencode_qa.py`) gives a PR review its answer format: project 2 (Vera), queue `agent.office.qa`, `workflow` `office-qa`, `response_format` `json_object`. The answer must then be a JSON object with a boolean `approved` and a non-blank string `reason` (`VERDICT_FORMAT`).
- Other requests keep their own `response_format`.
- Any other answer is `invalid_json`, including JSON inside a code fence, and the next step answers. The caller gets the same answer shape as before. `route.chosen` shows provider `opencode-sub` and model `opencode-sub/<name>`.

### Failures

A started run that fails returns the job to the queue, and the next step answers. The failures are: limit, `auth_failed` (not signed in), `worker_lost`, `route_disabled`, `billing_mode_refused`, `timeout`, no start within the wait above, and a wrong answer. A review never waits for a limit reset. OpenCode is asked at most once per job.

### Turning on for the Office's PR reviews

The owner's OK is needed. The switches are set as in [Turning it on](#turning-it-on). Then, in this order:

1. Vera (repo muai) must accept provider `opencode-sub` in `served_by` of `vera3/shared/vera_shared/llm/subscription_route.py`. Deploy that first. Otherwise Vera rejects OpenCode verdicts as an unverified model.
2. Sign OpenCode in and turn off Use balance (see [Billing notice for the owner](#billing-notice-for-the-owner)). The models are then read and appear in the chains.
3. In the console, add an OpenCode step to the chain `agent.office.qa`.
4. Check one PR review. `route.steps` must name `opencode-sub`.

### Rollback

- Remove the OpenCode steps from the chains, or set `AGENT_OPENCODE_RUNS_ENABLED=false`. With the switch off no new job takes OpenCode, and its pins are refused with `503`.
- Before a return to an older version of the Broker, remove the OpenCode steps from the chains first. Older versions refuse them outside `agent.office.qa`.
- Recreate the api after the change: `docker compose up -d --force-recreate api`. No database change is needed.

### Not verified

The review quality and speed of a live model are not verified. The tests use a fake CLI.

## Only the subscription pays

OpenCode runs on its subscription through the CLI, like Claude and Codex. No API key is used, and the Broker does not check prices or budgets.

- Browser sign-in only. An API key in the CLI gives `api_key`.
- A used-up limit (`limit`) makes the run wait, or lets the next step of a chain answer. A budget refusal of the CLI and an HTTP 402 count as a used-up limit. Limits the CLI does not report do not hold a run back.
- The model must be from the provider `opencode-go`. The box checks it before the start and, from the CLI's record, after the run (`provider`). A record that cannot be read does not fail the run, but an answer of another provider that was read before the failure, also earlier on the same page, does.

The models that answered are sent as `model.observed` events.

### Limits in the login status

The three windows (`5h`, `week` and `month`) are stored in `agent_login_status.quota_reading`, with the time they were measured. `store_box_reading()` accepts newer readings only for the current sign-in.

## Limits

- **Login home**: 256 MB (`HOME_LIMIT`). The box checks it before each CLI start, and every second while a task runs. Over the limit the run fails as `workspace_disk_full`.
- **Task folder**: 32 MB (`WORK_LIMIT`) per task, inside the 384 MB scratch tmpfs. Over the limit the run fails as `workspace_disk_full`.
- **Container memory**: 1280 MB, tmpfs included (`mem_limit`), for three tasks and a sign-in. In CI it was 14 MB idle and 317 MB at the peak of one task with the CLI. The container has 2 CPUs (`cpus`). The CLI gets `oom_score_adj` 1000, so it is the first process the kernel kills.
- **File size**: 64 MB at most for any file (`fsize`).
- **Processes**: 384 at most (`pids_limit`).
- **Request**: a task request is at most 2 MB (`TASK_LIMIT`). The api takes at most 200,000 characters of prompt.
- **Output**: a tool output or argument is cut at 16 KB (`OUTPUT_LIMIT`).
- **Answers of the CLI's server**: at most 8 MB (`ANSWER_LIMIT`). One line of CLI output: at most 8 MB (`LINE_LIMIT`).
- **Files reported**: at most 100 files are listed (`5 * FILES_MAX`). Content is sent for the first 20 (`FILES_MAX`), each at most 256 KB (`FILE_LIMIT`), at most 1 MB together (`FILES_LIMIT`).
- **Sessions**: the CLI's sessions are deleted before and after every run (`forget_sessions`).
- **Client tools**: at most 64 tools (`TOOLS_MAX`) and 256 KB per request to the tool server (`BODY_LIMIT`). The calls and results have the limits of `client_tools.py` (`MAX_CALLS`, `MAX_ARGUMENT_BYTES`, `MAX_RESULT_BYTES`).
- **Time**: a task runs at most 11100 s (`RUN_MAX_S`). Without a poll for 60 s it is stopped (`LOST_S`). The clean-up after a stop takes at most 30 s (`SETTLE_S`). The CLI gets 5 s after SIGTERM (`STOP_S`). The box looks at the limits and the sizes every second (`WATCH_S`).

## Known limits

- No Telegram alert for this login. The subscription alerts do not cover it, because the monitor does not get `AGENT_OPENCODE_ENABLED`.
- Sign-out deletes the token here even when the Console did not confirm the revocation.
- The external console front end must show `user_code` and `notice`, and offer the sign-out action. The api only returns them.
- The task path has not been tried with the real subscription, and the client's tools have not been tried with a live model.
- Files over the caps are listed without content.
- The review quality and speed of a live model are not verified (see [Models](#models)).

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
| `Server` | `opencode_runner.py` | The CLI's own server of one task; `ask()` calls it, `space` is its folder |
| `Session` | `opencode_runner.py` | The filter that selects the CLI sessions of a task |
| `server_url` | `opencode_runner.py` | Reads the loopback address of the CLI's server |
| `Limits` | `opencode_runner.py` | The three windows and the reset time; `problem` and `view()` |
| `read_limits` | `opencode_runner.py` | Reads the limits answer of the CLI |
| `ask_limits` | `opencode_runner.py` | Asks the CLI for the limits |
| `read_models`, `ask_models`, `MODELS_PATH`, `MODELS_TRIES`, `MODELS_PAUSE_S` | `opencode_runner.py` | Reads the CLI's model list and keeps the text models of `opencode-go`; asks until the CLI has filled it |
| `error_code` | `opencode_runner.py` | Maps an error of the CLI to a fixed code |
| `answered_models` | `opencode_runner.py` | Reads the models that answered from the CLI's session record, of the sessions `ours` selects |
| `forget_sessions` | `opencode_runner.py` | Deletes the CLI's sessions that `which` selects (`Run.owns` for a task) |
| `Run` | `opencode_runner.py` | One task in the box: `add()`, `call()`, `end()`, `poll()`, `set_limits()`, `feed()`, `owns()`, `title` |
| `work_files` | `opencode_runner.py` | Lists the files of the task folder |
| `add_files` | `opencode_runner.py` | Adds the file events of a task |
| `AWAY_S`, `POLL_S`, `CLAIM_S`, `CANCEL_S`, `TOOL_S` | `opencode_cli.py` | Times of the api's polls, claims and stops, and of the wait for a client tool result |
| `OpenCodeCLI` | `opencode_cli.py` | The adapter of `agent:opencode`: `billing_mode()`, `attestation()`, `list_models()`, `export_artifacts()`, `start()`, `cancel()` |
| `failure` | `opencode_cli.py` | Maps a fixed code to a run failure |
| `lane_config` | `opencode_cli.py` | The execution settings of the lane |
| `run_next` | `opencode_cli.py` | `run_next(cfg, lane)`: claims and executes one run, if the lane is free |
| `opencode_run_loop` | `opencode_cli.py` | Starts one loop per lane in the api |
| `SETTLE_S`, `LINE_LIMIT`, `LOST_S`, `RUN_MAX_S`, `STOP_S`, `TASK_LIMIT`, `WATCH_S`, `WORK_LIMIT` | `opencode_box.py` | Times and sizes of a task in the box |
| `Box.check` | `opencode_box.py` | `GET /v1/run/check` |
| `Box.start_run` | `opencode_box.py` | `POST /v1/run`, with the optional `tools` |
| `Box.answer_run` | `opencode_box.py` | `POST /v1/run/answer` |
| `RUNS_MAX`, `RUNS_KEPT` | `opencode_box.py` | Tasks at a time in the container (3), and finished tasks remembered (8) |
| `Box.cancel_run` | `opencode_box.py` | `POST /v1/run/cancel` |
| `Box.models` | `opencode_box.py` | `GET /v1/models` |
| `MODELS_S`, `MODELS_RETRY_S`, `Driver.read_models` | `opencode_login.py` | The hourly list read (retry after 120 s) and its call of `sync_offered` |
| `AGENT_CONCURRENCY_OPENCODE` | `config.py` | Lanes of tasks in the api, 1 to 3, default 3 |
| `AGENT_OPENCODE_RUNS_ENABLED` | `config.py` | The switch of tasks, default `false` |
| `ToolServer` | `opencode_tools.py` | The MCP server of a task: `config()` for the CLI, `answer()` for the client's result, `reply()` for one JSON-RPC message |
| `clean_tools` | `opencode_tools.py` | Checks the declared tools and returns them as MCP lists them; `ValueError` otherwise |
| `SERVER`, `PREFIX`, `PROTOCOL` | `opencode_tools.py` | The server name `broker`, the prefix `broker_` of its tools, the MCP protocol version |
| `TOOLS_MAX`, `BODY_LIMIT`, `EXECUTION_MS` | `opencode_tools.py` | At most 64 tools, 256 KB per request, 7500 s for one call |
| `SUBSCRIPTION_CAPABILITIES` | `constants.py` | The capabilities of the subscription providers: the worker lanes and `agent:opencode` |
| `subscription_tools_enabled`, `subscription_tools_accepted` | `providers/subscriptions.py` | For `opencode-sub`, the tools are on while OpenCode runs are on |
| `tools` | `infra/opencode-worker/check_image.py` | The CI check: three tasks at once connect to the tool server |
| `Settings.opencode_runs` | `config.py` | True when both switches are on: OpenCode may take jobs |
| `sync_offered`, `NOT_OFFERED` | `services/model_refresh.py` | Writes the subscription's list to `broker_models`; the reason of a model that left it |
| `OPENCODE_QUEUE_TIMEOUT_S` | `services/subscription_primary.py` | The least wait of an OpenCode job for its turn, 60 s |
| `policy_violation` | `agent/policy.py` | Who may use OpenCode: any project with an agent policy, account `owner` |
| `is_opencode`, `list_unread` | `opencode_qa.py` | Recognizes an OpenCode model id; a step whose list is not read yet is kept, not refused |
| `for_request` | `opencode_qa.py` | Leaves the OpenCode steps out of the dispatcher's second look |
| `verdict_format` | `opencode_qa.py` | The answer format of a PR review |
| `QUEUE`, `WORKFLOW`, `QUICK_WORKFLOW`, `PROJECT`, `VERDICT_FORMAT` | `opencode_qa.py` | Queue `agent.office.qa`, workflow `office-qa`, the dispatcher's workflow `server-dispatcher`, project 2, answer format |

Each successful model refresh records the exact list and UTC observation time for the signed-in
account in the same transaction as the model table. The broker's nightly receipt can read this
evidence. If the identity changes during discovery, a newer listing has already committed, or the
worker returns an empty list, the earlier result cannot replace the confirmed catalog.

## Office developer profile (opt-in)

The ordinary OpenCode runs keep their isolated scratch and all existing lanes.
A separate executor profile is available only when the operator includes
`docker-compose.executor-opencode.yml` after the existing OpenCode and Claude
executor overlays and explicitly sets `AGENT_EXECUTOR_OPENCODE_ENABLED=true`.
It is off by default. The existing owner Go subscription is the only account;
the exact model is `opencode-go/kimi-k3.1-pro`. The separate box endpoints
`/v1/developer/check` and `/v1/developer/run` require all three Go usage windows.
The provider's API cannot prove that "Use balance" is off, so the owner confirms it:
`AGENT_OPENCODE_BALANCE_OFF_CONFIRMED` in `.env` holds the date and the source of the confirmation,
for example `2027-01-01 owner, chat`. While it is empty the developer takes no new work and a
queued developer run ends with `route_disabled`. Clear it when "Use balance" is turned on.
Disabled routes, missing model/login, unknown limits and quota exhaustion
fail closed. No paid continuation, API or model fallback. A quota refusal ends
the developer run (including a partial branch if edits were made); Office can
release its slot rather than wait on the reset. This terminal result applies only
to the dedicated developer profile. Ordinary subscription-first jobs keep their
existing quota failover to the next configured chain step; they do not wait for
a reset and do not inherit the developer profile's model or account restrictions.

The API executes five fixed, bounded file operations via the existing MCP tool
transport (`repo_list`, `repo_read`, `repo_write`, `repo_edit`, `repo_delete`) against
the authorized synced project checkout. There is no shell, outside directory,
agent-selected repository or git command. Links and internal paths are refused.
The OpenCode box gets no checkout volume, deploy key, token or new permissions;
its scratch files are never copied into a developer branch. The separate
persistent workspace volume is shared only by API and agent-git (both must
confirm a writable mount, not merely a directory); agent-git uses
a separate staging/store namespace, existing repo credentials and publication
checks. Its API socket accepts only approved OpenCode run IDs for publication
calls; ordinary Claude/Codex calls are unchanged.

The developer can inspect and edit repository files and return a durable Office
branch, including continued PR branches; local execution of repository code is
not allowed in the API. Use the project's existing branch CI to verify the
edits and report its actual result. The deployment must rebuild the OpenCode
box from the same revision as the API; the box profile is not rebuilt by the
ordinary deploy script. Check capacity, perform a no-model workspace check and
verify actual model and branch publication before enabling Office routing.

The targeted developer-readiness tests exercise both private agent-git health and
the owner Go proof: absent mounts, unavailable sockets, unverified login/model,
a missing owner confirmation, unknown limits, an exhausted window, and project scope intersection
all fail closed. The successful case returns only mounted and granted project keys.
