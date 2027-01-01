# Agent worker: the broker's agent lane + the OFFICIAL Claude Code and Codex CLIs, in its own container.
# Built ON TOP of the broker image (BASE_IMAGE) so the Python deps are not duplicated:
#   docker compose build api && docker compose --profile agent build agent-worker
# Node 22 comes from the official node:22-slim image; both CLIs are pinned to exact versions
# (claude >= 2.1.277, the wrap-up allowance release). Bump deliberately: staged build, smoke
# (`claude --version`, `codex --version`), rollback = previous tag. NO login, NO credentials are
# baked in. Codex ships its native binary through optionalDependencies: never --omit=optional.
ARG BASE_IMAGE=aibroker-api:latest
FROM node:22-slim AS node

FROM ${BASE_IMAGE}
USER root
ARG CLAUDE_CODE_VERSION=2.1.354
ARG CODEX_VERSION=0.171.0
# Only for `codex exec --cloud --env`: CODEX_VERSION cannot see the current Codex Cloud environments.
ARG CODEX_CLOUD_VERSION=0.180.0
# git + ssh: the agent-executor profile clones the project repo and pushes the run branch
# with a per-repo deploy key (docs/agent-runs.md#profile-agent-executor).
RUN apt-get update && apt-get install -y --no-install-recommends git openssh-client coreutils util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && git --version
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} \
    && npm install -g @openai/codex@${CODEX_VERSION} \
    && npm install -g --prefix /opt/codex-cloud @openai/codex@${CODEX_CLOUD_VERSION} \
    && npm cache clean --force \
    && claude --version \
    && codex --version \
    && /opt/codex-cloud/bin/codex --version
# agent-git fixes the imports of a run's files with it before the commit (src/aibroker/agent/executor_lint.py,
# RUFF_VERSION: the same version, or nothing is fixed).
RUN pip install --no-cache-dir --no-deps ruff==0.7.4
# A Codex executor run has a shell in its sandbox (writes only in the run workspace, no network): with
# these it can run the tests it touched. The versions of uv.lock (docs/agent-runs.md#tests-in-a-codex-run).
RUN pip install --no-cache-dir pytest==9.1.1 pytest-asyncio==1.4.0 aiosqlite==0.22.1
# Public text sessions need an empty CWD outside the denied workspace parent.
RUN mkdir /opt/aibroker-public-text && chmod 0555 /opt/aibroker-public-text
# CLI auth state: one directory per CLI, each a named volume (never an image layer).
ENV CLAUDE_CONFIG_DIR=/home/app/claude-state \
    CODEX_HOME=/home/app/codex-state \
    DISABLE_AUTOUPDATER=1 \
    HOME=/home/app/claude-state \
    AGENT_WORKSPACE_ROOT=/var/lib/aibroker/agent-workspaces
# Marker the agent lane checks before it starts (refuses to run outside this image).
RUN echo agent-worker > /etc/aibroker-agent-worker \
    && mkdir -p /home/app/claude-state /home/app/codex-state /var/lib/aibroker/agent-workspaces \
        /var/lib/aibroker/executor-workspaces /var/lib/aibroker/git-stores \
        /var/lib/aibroker/run-workspaces/claude /var/lib/aibroker/run-workspaces/codex \
        /var/lib/aibroker/run-workspaces/opencode /opt/aibroker-test-envs \
    && chown -R app:app /home/app /var/lib/aibroker /opt/aibroker-test-envs
USER app
# The base image's HEALTHCHECK curls :8000, which this worker never binds.
HEALTHCHECK NONE
CMD ["python", "-m", "aibroker.agent.run_worker"]
