"""Allow deployment only if the merged pull request passed its checks on its own head."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

WORKFLOW = ".github/workflows/deploy.yml"
# A draft skips the test job. The other legs of a large selection are covered by the run's own conclusion.
GATE_JOBS = {"docs", "quality", "affected (1)"}


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def fetch(path: str) -> Any:
    request = Request("https://api.github.com" + path, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
    })
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def is_green(run: dict[str, Any], repo: str, topic: str) -> bool:
    return (
        run["event"] == "pull_request" and run["conclusion"] == "success"
        and run["path"] == WORKFLOW and run["head_sha"] == topic
        and (run.get("head_repository") or {}).get("full_name") == repo
    )


def passed_ci(repo: str, topic: str) -> bool:
    query = urlencode({"head_sha": topic, "event": "pull_request", "per_page": 100})
    for run in fetch(f"/repos/{repo}/actions/workflows/deploy.yml/runs?{query}")["workflow_runs"]:
        if not is_green(run, repo, topic):
            continue
        jobs = fetch(f"/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
        if GATE_JOBS <= {job["name"] for job in jobs if job["conclusion"] == "success"}:
            print(f"CI {run['id']} passed on {topic}")
            return True
    return False


def main() -> int:
    try:
        _, *parents = git("rev-list", "--parents", "-1", "HEAD").split()
        if (len(parents) == 2 and parents[0] == os.environ["PUSH_BEFORE"]
                and passed_ci(os.environ["GITHUB_REPOSITORY"], parents[1])):
            return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Unable to verify CI ({type(error).__name__})", file=sys.stderr)
    print("The merged pull request has no green CI with tests on its head. Deployment stopped. "
          "For recovery, run Deploy aibroker manually (workflow_dispatch) on master.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
