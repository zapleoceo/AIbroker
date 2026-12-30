# Claude executor: all repositories and parallel runs

The Claude Compose overlay now defaults `AGENT_EXECUTOR_CLAUDE_PROJECT` to `*`.
Login `claude-2` serves every repository bound in `AGENT_EXECUTOR_REPOS`, subject to
its `project_ids` bindings. The API and worker recheck those bindings. Ordinary
Claude jobs still use other logins; the executor login is reserved even while
its readiness checks fail. A named project retains the legacy restricted mode.

The overlay defaults both `AGENT_EXECUTOR_SLOTS` and `AGENT_CONCURRENCY_CLAUDE`
to 5. Existing environment values override these defaults. Claude's base worker
has 3 CPU and 3 GB memory limits. The subsequent production test-load change
caps Codex at 1 CPU and 3 GB; reconciliation preserves that cap. These are container limits,
not a claim that the host has capacity for every worker to reach them together.

In all-repository mode, concurrent runs of one project get separate directories:
`<project>`, `<project>.2`, and so on. Unfinished runs retain their directory,
including jobs parked for subscription quota. Agent-git derives the slot from the
stored workspace basename, validates it against the run's project key, and uses
that slot for both its private staging/store and the shared worker directory.
Git operations for a project remain serialized; model runs can overlap.

The overlay's server-controlled tool list includes `Bash(*)` alongside the file
tools. Claude receives both `--tools=...` and `--allowedTools=...`; its permission
checks remain enabled. The ordinary API tool validator continues to reject
Bash. Only executor runs accept the server's shell tool. Executor runs with Bash
receive the same isolated test-environment guidance as Codex. The shell executes
inside the Claude worker container; it has that container's filesystem and network
access. File-tool deny rules do not constrain shell commands. Deploy keys and git
stores therefore remain exclusively in agent-git. The workspace volume can contain
all configured project directories, and the subscription login belongs to the worker.

## Deployment order

1. Coordinate the production load work before increasing active concurrency.
   Drain executor jobs, including parked jobs, before changing workspace layout.
2. Provision the named deploy key for every bound repository and pinned host keys
   in agent-git's credential directory. A missing key closes readiness for `*`.
   No credentials are placed in the worker or in repository files.
3. Deploy the API, Claude worker and agent-git from this version together. Do not
   mix slot-aware workers with an older agent-git. Apply
   [migration 048](../infra/sql/migrations/048_drop_claude_executor_project.sql)
   outside a transaction after the drain and deploy. Until then the old index
   still refuses a second unfinished Claude job per project. Fresh installations
   use the corresponding schema in `infra/sql/init.sql`.
4. Check rendered Compose settings and environment overrides, especially
   `AGENT_EXECUTOR_CLAUDE_PROJECT`, tools, slots, concurrency and `AGENT_PROJECT_POLICY`.
   Set the project policy's Claude models to the subscription's actual available
   models; this change does not invent model availability or alter live policy.
5. In the separately maintained Vera repository, align the broker executor's
   parallelism and remove the Claude-only ceiling. This project cannot deploy Vera.
6. Check worker isolation, agent-git readiness, capacity and a workspace check for
   every configured project. In `*` mode readiness requires every bound repository
   to have a usable key. Project binding checks remain in force.

Rollback requires draining all executor runs first, reapplying migration 046,
and reverting API, workers and agent-git together. Removing the overlay detaches
the executor volume. An empty value in Compose selects the `*` default; remove the
overlay to disable the executor. Preserve unpublished workspaces and stores.

## Acceptance on the running server

After the production load prerequisite passes, run five authorized disposable
Office cards addressed to Claude across muai, aibroker and academy. At least two
must share one project to exercise separate workspace slots. Record overlapping
run intervals, distinct workspace names, selected and served models, published
commit versions and the five resulting PRs. Verify that each PR contains only
its own card's change. Complete CI, deployment and production checks separately.

For client-tool support, exercise a real tool call, response and final answer for
each intended Claude model and subscription login. Save run IDs and model evidence.
Promote only successful models from `AGENT_SUBSCRIPTION_CLAUDE_TOOLS_CANARY_MODELS`
to `AGENT_SUBSCRIPTION_CLAUDE_TOOLS_VERIFIED_MODELS`. Unit tests of argv or routing
are not live attestation; this source change makes no VERIFIED promotion.

Record host load, available memory and free swap before, during and after the
five runs in the Office card. Coordinate with
`aibroker-executor-tests-light-on-prod-server-20261230`: its acceptance requires
load no higher than 8 and at least 1 GB free swap. Its staged concurrency of 2,
then 4, must be reconciled by PM with the five-run acceptance before rollout.
Raw test output belongs in the run's temporary directory, outside repository docs.
