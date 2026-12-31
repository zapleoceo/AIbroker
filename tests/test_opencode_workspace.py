"""Only a bound checkout can be read or changed by the fixed developer tools."""
from aibroker.agent.opencode_workspace import call


def test_paths_are_relative_and_symlinks_refused(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("never disclose")
    (root / "link").symlink_to(outside)
    for path in ("../outside", str(outside), "link", ".git/config", "dir/../../outside"):
        assert call(root, "repo_read", {"path": path})[1] is False
        assert call(root, "repo_write", {"path": path, "content": "bad"})[1] is False
    assert outside.read_text() == "never disclose"
    assert call(root, "repo_write", {"path": "dir/a.txt", "content": "one\ntwo\n"})[1]
    assert call(root, "repo_read", {"path": "dir/a.txt", "start": 2, "end": 2}) == ("two\n", True)
    assert call(root, "repo_list", {"path": "."}) == ('["dir/"]', True)
    assert call(root, "repo_edit", {"path": "dir/a.txt", "old": "two", "new": "three"})[1]
    assert call(root, "repo_read", {"path": "dir/a.txt"}) == ("one\nthree\n", True)
    assert not call(root, "repo_edit", {"path": "dir/a.txt", "old": "absent", "new": "bad"})[1]
    assert call(root, "repo_delete", {"path": "dir/a.txt"})[1]
    assert not call(root, "bash", {"path": "."})[1]


def test_paid_continuation_proof_requires_universal_zero_budget():
    from aibroker.agent.opencode_runner import read_limits

    limit = {"percent": 1, "resetsAt": 1800000000000, "limited": False}
    data = {"go": {"rolling": limit, "weekly": limit, "monthly": limit}}
    assert not read_limits({"data": data}).overage_off
    assert not read_limits({"data": data | {"budgets": [{"limit": 1, "coverage": "all"}]}}).overage_off
    assert not read_limits({"data": data | {"budgets": [{"limit": 0, "coverage": "partial"}]}}).overage_off
    assert read_limits({"data": data | {"budgets": [{"limit": 0, "coverage": "all"}]}}).overage_off


def test_plain_directory_is_not_attested_as_mounted_checkout(tmp_path):
    from aibroker.agent.executor_profile import opencode_workspace_mounted

    assert not opencode_workspace_mounted(tmp_path)
