# Supply an approved uv image digest and a manifests-only named build context.
ARG UV_IMAGE
ARG BASE_IMAGE=aibroker-agent-worker
FROM ${UV_IMAGE} AS uv
FROM ${BASE_IMAGE}
USER root
COPY --from=uv /uv /usr/local/bin/uv
ARG PROJECT_KEY
COPY --from=test-manifests / /tmp/executor-test-manifests/
RUN mkdir -p /opt/aibroker-test-envs && chown app:app /opt/aibroker-test-envs
USER app
RUN --mount=type=cache,target=/home/app/.cache/uv,uid=10001,gid=10001 \
    UV_CACHE_DIR=/home/app/.cache/uv UV_LINK_MODE=copy python -m aibroker.agent.executor_test_env \
    "${PROJECT_KEY}" /tmp/executor-test-manifests
USER root
RUN rm -r /tmp/executor-test-manifests
USER app
