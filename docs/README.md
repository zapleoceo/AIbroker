# AIbroker — documentation index

Every change in `src/`, `infra/`, `services/`, `monitor/` MUST update the relevant doc (that is exactly what `docs-check.yml` and the deploy's `docs` job gate on).
CI fails otherwise. Opt-out: `docs-not-needed` in the commit message
(for pure refactors that don't shift behavior).

## Files

| Doc | What's in it |
|---|---|
| [architecture.md](./architecture.md) | High-level diagram, request flow, scaling story |
| [api.md](./api.md) | Every public endpoint (proxy + admin + dashboard) |
| [auth.md](./auth.md) | X-Admin-Key / X-Project-Key / Telegram login flow, scopes |
| [video-mcp.md](./video-mcp.md) | Private project token, video jobs and protected downloads over MCP |
| [subscription-logins.md](./subscription-logins.md) | Subscription login health, one-shot Telegram alerts, dashboard re-login (CLD_/GPT_ names) |
| [quick-checks.md](./quick-checks.md) | run_checks for the Claude executor: fixed quick checks (syntax, lint, unit) in a separate one-shot container, off by default |
| [opencode-login.md](./opencode-login.md) | OpenCode Go sign-in, status and sign-out in its own container; optional tasks with the client's tools (`AGENT_OPENCODE_RUNS_ENABLED`); off by default |
| [routing.md](./routing.md) | Capability → provider chains, LRU + cap-aware selector, cost guard |
| [providers.md](./providers.md) | Per-provider mapping (model defaults, LiteLLM behavior, health probes) |
| [model-table.md](./model-table.md) | Owner model table in the database (`broker_models`): seed, refresh, switch on/off, prices, probes, `/management/models` console API |
| [deploy-ops.md](./deploy-ops.md) | Restricted SSH key flow, GH Actions secrets, manual deploy fallback |
| [security.md](./security.md) | Threat model, encryption at rest, audit log, key leak response |
| [conventions.md](./conventions.md) | Code style, file layout, naming, test patterns |
| [domain-model.md](./domain-model.md) | Postgres schema with rationale (projects, api_keys, leases, usage_log, audit_log, deep_jobs, provider_observations) |
| [roadmap.md](./roadmap.md) | Restructuring plan, tech-debt register, phase status + done-log |

## How to write a doc change

1. Touch the file under `docs/` that maps to the area you changed.
2. Either: actual content update OR an explicit dated line "no behavioral change" if you really only renamed an internal symbol.
3. Push. CI verifies a doc file changed in the same commit range.
