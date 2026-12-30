# Image of the agent-checks container (docs/quick-checks.md): Python, the check tools and one file of ours.
# No broker package, no CLI, no git, no configuration. The code that runs here is untrusted, so nothing
# secret may be in this image or in its base.
#
# The unit profile needs the libraries of the project under test. They come from BASE_IMAGE: build an image
# with the project's locked dependencies (and Python 3.12) and name it in AGENT_CHECKS_BASE_IMAGE.
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}
USER root
# the versions of uv.lock
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
        pytest==9.1.1 pytest-asyncio==1.4.0 ruff==0.15.20 \
    && mkdir -p /work /run/aibroker-agent-checks \
    && chown 10002:10002 /work && chown 10001:10001 /run/aibroker-agent-checks \
    && chmod 0700 /work /run/aibroker-agent-checks
COPY src/aibroker/agent/checks_runner.py /opt/agent-checks/checks_runner.py
# checks_runner.py gives the check its own user and stops when compose did not give it SETUID and SETGID
USER 0:0
WORKDIR /
HEALTHCHECK NONE
ENTRYPOINT []
CMD ["python", "-I", "/opt/agent-checks/checks_runner.py"]
