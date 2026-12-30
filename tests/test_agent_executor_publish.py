"""Publication keeps ordinary edits when developer tooling is omitted; no external programs."""
from __future__ import annotations

import pytest

from aibroker.agent import executor_publish as publishing
from aibroker.agent.executor_profile import ExecutorRepo, continued_branch
from aibroker.config import Settings


@pytest.fixture
def db():
    yield


@pytest.mark.parametrize("restricted", [".vscode/tasks.json", ".claude/settings.json", ".npmrc",
                                        "office-proposed/user.patch", "notes~1.txt"])
async def test_omitting_a_restricted_file_preserves_code_and_agent_notes(tmp_path, monkeypatch, restricted):
    staged = {restricted, "src/change.py", "CLAUDE.md", "docs/AGENTS.md"}
    resets = []

    async def git(args, *unused, **kwargs):
        if args[0] == "diff":
            return "\0".join(sorted(staged)) + "\0"
        if args[0] == "reset":
            omitted = [p.removeprefix(":(top,literal)") for p in args[4:]]
            resets.extend(omitted)
            staged.difference_update(omitted)
        return {"write-tree": "tree", "commit-tree": "b" * 40}.get(args[0], "")

    monkeypatch.setattr(publishing, "_git", git)
    monkeypatch.setattr(publishing, "_copy_workspace", lambda *args: None)
    made = await publishing._commit_changes(tmp_path, tmp_path, tmp_path, 30, "office/p/run-1",
        1, "a" * 40, None, (), False, ("a" * 40,), False)
    assert made is not None and made.files == 3
    assert staged == {"src/change.py", "CLAUDE.md", "docs/AGENTS.md"}
    assert resets == [restricted] and "skipped restricted paths" in made.lint
    assert len(made.lint) <= 100


@pytest.mark.parametrize("branch", ["fix/review-123", "feature/preserve-work", "office/p/run-7"])
def test_non_default_pr_branch_names_are_valid(branch):
    result = continued_branch({"base_branch": branch, "base_sha": "a" * 40}, ExecutorRepo("p", "file:///r"))
    assert result.branch == branch


@pytest.mark.parametrize("branch", ["main", "master", "release", "refs/heads/topic", "topic/../main",
                                    "topic.lock", "topic//x", "topic/", "topic\n", "+topic",
                                    "topic:main", "office/another/run-7"])
def test_default_or_unsafe_branch_names_are_refused(branch):
    with pytest.raises(ValueError, match="base_branch"):
        continued_branch({"base_branch": branch, "base_sha": "a" * 40},
                         ExecutorRepo("p", "file:///r", branch="release"))


def test_size_and_patch_defaults_keep_the_disk_reserve():
    assert Settings.model_fields["AGENT_EXECUTOR_MAX_WORKSPACE_MB"].default == 20480
    assert Settings.model_fields["AGENT_EXECUTOR_MIN_FREE_MB"].default == 4096
    assert publishing.MAX_HELD == 500 and publishing.MAX_PATCH_BYTES == 5 * 1024 * 1024
    assert publishing.held_change(".github/workflows/tests.yml")
