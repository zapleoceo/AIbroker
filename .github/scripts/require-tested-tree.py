"""Require premerge CI for the exact tree between production and this merge."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

WORKFLOW = ".github/workflows/deploy.yml"
REQUIRED_JOBS = {
    "docs", "quality", "test", "integration (1)", "integration (2)", "integration (3)",
    "Tested tree receipt",
}


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def fetch(path: str) -> Any:
    request = Request("https://api.github.com" + path, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
    })
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def merged_pull(repo: str, head: str, topic: str) -> tuple[int, datetime] | None:
    pulls = fetch(f"/repos/{repo}/commits/{head}/pulls?per_page=100")
    merged = [
        pr for pr in pulls
        if pr["merge_commit_sha"] == head and pr["merged_at"] and pr["state"] == "closed"
        and pr["base"]["ref"] == "master" and pr["base"]["repo"]["full_name"] == repo
        and pr["head"]["sha"] == topic and (pr["head"].get("repo") or {}).get("full_name") == repo
    ]
    if len(pulls) < 100 and len(merged) == 1:
        pr = merged[0]
        if type(pr["number"]) is int and pr["number"] > 0:
            return pr["number"], datetime.fromisoformat(pr["merged_at"])
    return None


def verified_run(run: dict[str, Any], repo: str, topic: str) -> bool:
    return (
        run["event"] == "pull_request" and run["status"] == "completed"
        and run["conclusion"] == "success" and run["path"] == WORKFLOW
        and run["head_sha"] == topic
        and (run.get("head_repository") or {}).get("full_name") == repo
        and run["repository"]["full_name"] == repo
    )


def completed_jobs(listing: dict[str, Any], merged_at: datetime) -> bool:
    jobs = listing["jobs"]
    by_name = {job["name"]: job for job in jobs}
    if listing["total_count"] != len(jobs) or len(by_name) != len(jobs):
        return False
    return all(
        name in by_name and by_name[name]["conclusion"] == "success"
        and datetime.fromisoformat(by_name[name]["completed_at"]) < merged_at
        for name in REQUIRED_JOBS
    )


def has_receipt(listing: dict[str, Any], tree: str, attempt: int, pull: int, base_sha: str) -> bool:
    artifacts = listing["artifacts"]
    if listing["total_count"] != len(artifacts):
        return False
    marker = f"-attempt-{attempt}-"
    receipts = [
        item for item in artifacts
        if item["name"].startswith("tested-tree-") and marker in item["name"]
    ]
    return (
        len(receipts) == 1
        and receipts[0]["name"] == f"tested-tree-{tree}{marker}pr-{pull}-base-{base_sha}"
        and receipts[0]["expired"] is False
    )


def verified_premerge(
    repo: str, topic: str, tree: str, *, pull: int, base_sha: str, merged_at: datetime,
) -> bool:
    query = urlencode({"head_sha": topic, "event": "pull_request", "per_page": 50})
    listing = fetch(f"/repos/{repo}/actions/workflows/deploy.yml/runs?{query}")
    runs = listing["workflow_runs"]
    if listing["total_count"] != len(runs):
        return False
    for run in runs:
        if not verified_run(run, repo, topic):
            continue
        run_id, attempt = run["id"], run["run_attempt"]
        if not all(type(value) is int and value > 0 for value in (run_id, attempt)):
            continue
        base = f"/repos/{repo}/actions/runs/{run_id}"
        artifacts = fetch(f"{base}/artifacts?per_page=100")
        if not has_receipt(artifacts, tree, attempt, pull, base_sha):
            continue
        if not completed_jobs(fetch(f"{base}/attempts/{attempt}/jobs?per_page=100"), merged_at):
            continue
        current = fetch(base)
        if (current["id"] == run_id and current["run_attempt"] == attempt
                and verified_run(current, repo, topic)):
            print(f"Premerge CI {run_id} attempt {attempt} verified PR #{pull} tree {tree}")
            return True
    return False


def main() -> int:
    try:
        deployed = os.environ["DEPLOYED_BASE"]
        head, *parents = git("rev-list", "--parents", "-1", "HEAD").split()
        if (re.fullmatch(r"[0-9a-f]{40}", deployed) and head == os.environ["GITHUB_SHA"]
                and len(parents) == 2 and parents[0] == deployed):
            repo, topic = os.environ["GITHUB_REPOSITORY"], parents[1]
            merged = merged_pull(repo, head, topic)
            if merged is not None:
                pull, merged_at = merged
                if verified_premerge(repo, topic, git("rev-parse", "HEAD^{tree}"),
                                     pull=pull, base_sha=deployed, merged_at=merged_at):
                    return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Unable to verify premerge CI ({type(error).__name__})", file=sys.stderr)
    print("No successful premerge CI from the deployed base for this exact tree. Deployment stopped. "
          "For recovery, run Deploy aibroker manually (workflow_dispatch) on master.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
