# Internal APIs for subscription workers

Status: implemented after the owner's separate approval of the two RPC volumes.

## Current path

Broker accepts the ordinary `POST /v1/jobs?capability=...` request and stores a
job. The separate Claude and Codex containers each claim only their own
`agent:*` rows through `pgbouncer` on the `agent_db` bridge. Clients poll the
ordinary `GET /v1/jobs/{id}` route. Both workers have an isolated auth volume,
`read_only: true`, `cap_drop: [ALL]`, and `no-new-privileges:true`; Codex also
uses its dedicated seccomp and AppArmor profiles.

## Worker API boundary

Each worker listens on its own Unix domain socket. The Broker API connects
through its matching mounted volume. The RPC exposes provider metadata and a bounded wake signal
for a job already accepted and stored by Broker. The worker's normal database
claim and execution path repeats its existing capability, project, model,
billing, and policy checks. A wake never carries a prompt, credential, or
tool definition. The database remains authoritative for state, deduplication,
cancel, event history, and `GET /v1/jobs/{id}`. The existing DB polling loop
remains the fallback, so no client migration is required.

Internal operations:

| Operation | Input | Result |
| --- | --- | --- |
| `GET /internal/v1/provider` | none | Provider id, configured candidate ids, text-only job features and statuses. No account metadata or verification claim. |
| `POST /internal/v1/wake` | Numeric `job_id` | `202` acknowledges the signal for every syntactically valid ID. An unknown, terminal, wrong-provider, or unauthorized job is silently ignored. No direct CLI execution in the HTTP handler. |
| `POST /internal/v1/workspace-check` | `capability`, Broker `project_id` and `project_key` | Codex worker, and `agent-git` for `agent:claude` (its own sockets, see [agent-runs.md](../agent-runs.md#profile-agent-executor)): after its own binding check, fetches the repo into the trusted store and returns repo, branch and two commit ids, or an error text without paths or git output. Rate-limited, 40 s limit. It has no polling fallback: without the socket the public route answers 503. |
| `POST /internal/v1/cloud-launch` | `card_id` | Codex worker only: starts a Codex Cloud session and returns its `thread_id`, or an error without CLI output. Off without `AGENT_CODEX_CLOUD_ENV_ID`. No polling fallback. See [agent-runs.md](../agent-runs.md#codex-cloud-launches). |
| `GET /internal/v1/health` | none | Readiness and capability only; no auth or environment values. |

The worker must verify the job's assigned provider and project policy before
claiming it. The wake response never reveals whether an ID exists or belongs
to another project.

The existing catalog remains authoritative for `GET /v1/models`; worker
metadata is diagnostic and does not verify candidates. `POST /v1/jobs` keeps its current body, authorization, validation, 202
response, and polling URL. If the socket is unavailable, the stored job stays
pending and the existing worker polling path claims it. No API-billed fallback
is introduced.

## Approved Docker and permission boundary

- Add named volumes `agent_claude_rpc` and `agent_codex_rpc`. Mount them at
  `/run/aibroker-agent-rpc/claude` and `/run/aibroker-agent-rpc/codex` in the
  API container, respectively. Mount only the matching volume at the same
  path in each worker. Each worker gets only its own socket
  directory.
- Directories are owned by uid 10001 and mode `0700`; sockets mode `0600`.
  The API and workers already run as uid 10001. A worker removes only its
  own stale socket path at startup. These volumes hold only the RPC socket;
  CLI auth files remain in the existing separate worker-only auth volumes.
  Neither auth volume is mounted into API, and no credential content crosses
  the RPC boundary.
- **Docker networks:** no new network or attachment. Workers remain only on
  `agent_db`; Broker retains its current network attachments.
- **TCP/UDP ports and host exposure:** none. No `ports:`, `expose:`, host
  networking, or public reverse proxy route is added for workers.
- **Privileges:** no new capabilities, privileged mode, seccomp/AppArmor
  relaxation, or changes to `no-new-privileges`. The two new writable socket
  mounts are the precise new persistent accesses.

The socket is optional at runtime. If the volume is missing or the directory
owner/mode is wrong, the worker keeps database polling and Broker's wake hint
has no effect. The directory guard never relaxes its permissions to start RPC.
A directory on a read-only root filesystem with no RPC volume (e.g.
`agent-worker-claude2`) is the explicit "polling only" mode, entered only when the socket unlink/bind
fails with errno `EROFS`: `start_worker_rpc` logs one WARNING line
(capability, socket path, mode) and returns `None`. A non-writable directory alone is not enough, and the existing socket-path validation runs first;
any other `OSError` and the owner/mode check still surface as errors.
