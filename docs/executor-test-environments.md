# Server executor test environments

The worker sandbox has no network. Prepare project dependencies in worker image layers before a run,
starting with muai, then repeat for each executor project. `infra/executor-test-env/Dockerfile` extends
an existing worker image and retains its command. It adds a project venv at
`/opt/aibroker-test-envs/<project_key>`; chaining these builds retains earlier projects' environments.
Do not change the broker's own installed dependencies to satisfy another project's tests.

## Prepare and cache

An operator with build and worker deployment access prepares a directory **outside this repository**
containing reviewed dependency manifests at the same relative paths as the executor checkout.
For uv, include `uv.lock`, `pyproject.toml` and manifests of workspace members if needed.
Otherwise supply `requirements.lock` (preferred) or `requirements.txt`, plus referenced requirements
and constraints. Include the project's test dependencies: a build fails if `import pytest` fails.
Do not include credentials or environment files. Build dependencies may execute package build code;
use a builder without production credentials, worker auth volumes or deploy keys.

Example (replace paths, image tags and the uv digest with the approved deployment versions):

```sh
docker buildx build --load \
  -f infra/executor-test-env/Dockerfile \
  --build-context test-manifests=/absolute/path/to/reviewed-manifests \
  --build-arg BASE_IMAGE=aibroker-agent-worker:release-version \
  --build-arg UV_IMAGE=ghcr.io/astral-sh/uv@sha256:approved-digest \
  --build-arg PROJECT_KEY=muai \
  -t aibroker-agent-worker:release-version-muai .
```

The named context is copied only into a temporary build directory. BuildKit retains uv's download
cache between builds. Identical manifests reuse the image layer; a changed manifest rebuilds it.
The runtime venv is part of the image, so workspace replacement does not download packages again.
The next project can use the resulting image as `BASE_IMAGE` with its own named context and key.
Deploy the final image to `agent-worker-codex` using the existing release procedure; a normal worker
rebuild without these layers loses these project environments. Record the final image digest in the card.

`agent/executor_test_env.py` uses frozen uv sync with all extras/groups, without installing the project
itself, or uv pip sync for requirements.lock / uv pip install for requirements.txt. Unpinned requirements
retain their project's existing semantics; only a lock provides exact versions. uv sync errors (including
incompatible extras, unavailable Python, local source dependencies absent from the context) stop the
build and require the project's actual dependency configuration; they are not reported as passing tests.
No automatic Python download is performed. A requirements project must use the worker's Python version.

## Run and acceptance

The Codex process environment, shared by CLI and app-server execution, selects the venv by workspace
project key only if every supplied manifest matches its SHA-256 digest. A new higher-priority lock also
invalidates the selection. Changed dependencies need a new image. A missing/stale environment keeps the
base worker environment and is described in the run prompt, without blocking editing or publication.
The run prompt also requests card results and logs outside the repository. No paths are newly excluded
from publication. Existing tracked evidence is not removed by this feature.

On the actual muai Office card, from its workspace, run:

```sh
PYTHONPATH=src:. python -m pytest -p no:cacheprovider vera3/tests/unit/test_studio_team.py
```

Use the source path required by muai's own conventions if different. Record the command, Python version,
source revision, worker image digest, exit code and passed/failed/skipped counts in that card. Inspect the
resulting PR file list for newly added pytest.txt / pytest-pg.txt logs. A prepared image or mocked unit test
is not this acceptance run. Keep raw output in temporary storage or CI artifacts, separately from the owner
summary. Report missing imports as a failed local check, never as completion based on a later CI pass.

No local Postgres is provisioned by this change. Report integration checks as **CI only**, with their CI
run and result when available; without a run, report **not verified**. Skipped tests prove neither. A future
local service must be an isolated test database configured under the target project's test safety rules.

## Release handoff

The delivery is incomplete until the final image is built and deployed, the muai command above passes
inside the server executor, independent review accepts the change, and the published PR contains no new
raw pytest logs. Record duplicate-card links through PM after reviewing the Office task history.
If blocked, ask the coordinator to route the resource request: project **aibroker**, role **broker-codex**,
operation **build/deploy worker test environment and run muai acceptance**, environment **isolated builder
and server executor**, term **through acceptance of muai-server-executor-env-tests-20261230**. The access
library is a directory, not authorization. Do not pass secrets in the card.
