# OpenCode Go sign-in

## What it is

The owner signs the Broker in to the official OpenCode CLI with an OpenCode Go subscription. The Broker can show the sign-in status and sign out again.

This is a sign-in only. The container runs no jobs. OpenCode is in no queue, no project access list and no model catalogue: it is not in `ACCOUNT_CHOICES`, only in `login_choices()` (`agent/account_choices.py`), so no project or queue can pick it.

The feature is off by default. `AGENT_OPENCODE_ENABLED` (`config.py`, default `false`) turns on the sign-in card and the api's login loop. With the flag off, the subscriptions page is as before.

Provider id: `opencode-sub`, account id `owner`.

## Parts

| Part | Where | Role |
|---|---|---|
| Box | `src/aibroker/agent/opencode_box.py`, container `agent-opencode` | Runs the CLI, owns its login home, answers the api on a Unix socket |
| Driver | `src/aibroker/agent/opencode_login.py` | `opencode_login_loop()` in every web worker; moves sessions between the database and the box |
| Image | `infra/opencode-worker/Dockerfile` | Official CLI, Python and `opencode_box.py`, nothing else |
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
- **Container restart**: the box forgets its sign-in and removes staging at start. The api finds no matching id and, after 20 s, fails the session with "the sign-in was interrupted; start it again".

## Requests of the box

Socket `/run/aibroker-agent-opencode/box.sock`, HTTP/1.1, JSON. Bodies are at most 256 bytes and must arrive within 2 s.

| Request | Answer |
|---|---|
| `GET /v1/login` | Current sign-in: `id`, `state`, `error`, `url`, `code`, `label`. `{"id": null, "state": null}` if none |
| `POST /v1/login` `{"id": n}` | Starts sign-in `n`. A different running sign-in is cancelled first. A repeat returns the current one |
| `POST /v1/login/install` `{"id": n}` | Makes a ready sign-in the live login. A repeat changes nothing |
| `POST /v1/login/cancel` `{"id": n}` | Cancels `n`. `{"state": null}` if `n` is not the current sign-in |
| `GET /v1/status` | `logged_in`, `label`, `reason` (`signed_out`, `api_key`, `needs_auth`) |
| `POST /v1/logout` | Revokes the token at OpenCode if the CLI can, then deletes the live home |

Errors: `409` with a fixed code (`busy`, `policy`, `disk`, `not_ready`, `unknown_login`, `no_answer`, `cli_failed`, `not_connected`), `400 bad_request`, `404 not_found`, `500 internal`.

## Isolation

- Own user, uid 10003. Own volume `agent_opencode_auth`, mounted in this container only.
- The socket is in volume `agent_opencode_rpc`, owned by 10003 with group 10001 (the api), mode 0660.
- Network `opencode_egress`: a bridge with internet access only. No other service is on it.
- No environment variables, secrets, database or Docker socket. The CLI gets its own environment, built from nothing: a fixed PATH and locale, home and XDG paths in scratch, autoupdate and model fetching off.
- Read-only root filesystem. Scratch is a 128 MB tmpfs, emptied before and after every CLI run. All capabilities dropped, `no-new-privileges`.
- Limits: 1 CPU, 512 MB memory (tmpfs included; in CI 14 MB idle and 317 MB at the peak), 128 processes, 64 MB maximum file size, no core dumps.
- The login home may be at most 256 MB. The box checks this before each CLI start (`disk` otherwise).
- Idle, the container is only the small Python server. The CLI runs only while a question is answered.

## Policy

`POLICY` in `opencode_box.py` is written to `/etc/opencode/opencode.json` at image build (`--print-policy`), mode 0444, root-owned. It allows only the `opencode-go` provider and the `opencode` integration. It denies every other action, including MCP servers, plugins, skills, web search and server pairing. It also turns off autoupdate and sharing.

`policy_in_place()` runs before every CLI start. It requires the exact policy in a root-owned file that nobody else can write, and that is the only file in its directory. If the check fails, the CLI does not start: sign-in fails with `policy`, and status answers `409`.

## Secrets

- No API key in the image, the environment or the volume. A stored API key is not a subscription login: status reports `api_key`, and a sign-in does not count.
- CLI output never leaves the container. The box keeps only the sign-in link and code (`parse_prompt()`), and only a `https://opencode.ai/console/` link and a short plain code pass (`clean_link()`, `clean_code()`; the api checks them again). Every other failure becomes a fixed code, and the log prints only the exception type.
- `parse_accounts()` and `account_status()` read the CLI's own `auth list`: a browser sign-in counts, a key does not.
- The api never reads the login volume. It gets a refusal as `BoxError` with a fixed code.

## Status and sign-out

- The api asks for status every 10 minutes (`PROBE_S`), only while no sign-in is running. Before the first sign-in the box answers without starting the CLI, because there is no login home yet.
- The answer is recorded like the other subscription accounts (`record_status`) and shows on the subscriptions page.
- The card offers **Sign out** while the account is OK (`can_sign_out`). Sign-out is refused with `409` while a sign-in runs or the container does not answer.
- Both routes, `subscription_logout` (dashboard) and `console_subscription_logout`, call `sign_out()`.
- Sign-out asks the CLI to revoke the token, then deletes the live home in any case. If the CLI did not confirm the revocation, the log says so; the token is still deleted here.

## Billing notice for the owner

Before the first sign-in, the owner must do this in the OpenCode Console:

1. Turn off **Use balance** on the Go subscription page. See https://opencode.ai/docs/console/go/#usage-beyond-limits
2. Set a **$0 budget**. See https://opencode.ai/docs/console/budgets/

The budget also stops every other paid call of the workspace. The CLI does not show whether Use balance is on, so the Broker cannot check it. The card shows this notice (`notice`, `notice_url`).

## Updating the CLI

`OPENCODE_VERSION` and `OPENCODE_SHA256` are build arguments in `infra/opencode-worker/Dockerfile`. Change both together, using the release's SHA256SUMS. The build stops on a checksum mismatch.

The workflow `.github/workflows/opencode-image.yml` builds the image, runs `infra/opencode-worker/check_image.py` (status, a sign-in link, then cancel; nobody signs in) checks that the CLI loaded every policy statement, and prints image size and memory. The image is about 410 MB unpacked: the CLI is 271 MB, the Python base is shared with the other images. It runs on pull requests that touch these files. It is not a deploy gate.

## Turning it on

This needs the owner's OK. The deploy script does not build, start or update this container.

1. Add `docker-compose.opencode.yml` to `COMPOSE_FILE` in `.env`, after `docker-compose.yml`.
2. `docker compose --profile opencode build agent-opencode`
3. Set `AGENT_OPENCODE_ENABLED=true` in `.env`.
4. `docker compose --profile opencode up -d agent-opencode`
5. Recreate the api: `docker compose up -d --force-recreate api`. It needs the flag and the socket volume.

## Rollback

Set `AGENT_OPENCODE_ENABLED=false` in `.env`, recreate the api, and stop the container with `docker compose --profile opencode stop agent-opencode`. The login volume is kept.

## Known limits

- No Telegram alert for this login. The subscription alerts do not cover it, because the monitor does not get `AGENT_OPENCODE_ENABLED`.
- Sign-out deletes the token here even when the Console did not confirm the revocation.
- The external console front end must show `user_code` and `notice`, and offer the sign-out action. The api only returns them.

## Before it may run jobs

- An automatic check that the spend comes from the subscription only. Today the protection is manual: Use balance off and a $0 budget.
- A limit on the login volume while the CLI runs. Today the size is checked only before a start.

## Console API

See [api.md](api.md#subscription-accounts): `user_code`, `can_sign_out`, `notice`, `notice_url` and `console_subscription_logout`.
