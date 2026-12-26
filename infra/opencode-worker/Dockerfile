# Image of the agent-opencode container (docs/opencode-login.md): the official OpenCode CLI, Python and three
# files of ours. No Broker package, configuration or secret. To update the CLI change the version and the
# checksum together (SHA256SUMS of the release).
FROM python:3.12-slim AS cli
ARG OPENCODE_VERSION=2.6.7
ARG OPENCODE_SHA256=528ca8f31e1260ac12e3a1898227637fec5254fd0286f0b56dbe740b8ba87217
RUN python -c "import sys, urllib.request as u; u.urlretrieve(sys.argv[1], '/cli.tar.gz')" \
        "https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_VERSION}/opencode-linux-x64.tar.gz" \
    && echo "${OPENCODE_SHA256}  /cli.tar.gz" | sha256sum -c - \
    && mkdir /cli && tar -xzf /cli.tar.gz -C /cli --no-same-owner opencode && chmod 0755 /cli/opencode

FROM python:3.12-slim
COPY --from=cli /cli/opencode /usr/local/bin/opencode
# Where `python -I` finds them, under the same names as in the Broker.
COPY src/aibroker/agent/opencode_box.py src/aibroker/agent/opencode_runner.py src/aibroker/agent/opencode_tools.py /usr/local/lib/python3.12/site-packages/aibroker/agent/
# Group 10001 is the api's: it may call the socket. The login volume belongs to 10003 alone.
RUN mkdir -m 0755 /etc/opencode \
    && python -I -m aibroker.agent.opencode_box --print-policy > /etc/opencode/opencode.json \
    && chmod 0444 /etc/opencode/opencode.json \
    && install -d -o 10003 -g 10001 -m 0750 /run/aibroker-agent-opencode \
    && install -d -o 10003 -g 10003 -m 0700 /var/lib/opencode
USER 10003:10001
WORKDIR /
HEALTHCHECK NONE
CMD ["python", "-I", "-m", "aibroker.agent.opencode_box"]
