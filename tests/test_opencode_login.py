"""OpenCode Go sign-in: the container's program with a fake CLI, the api's driver and the console
(docs/opencode-login.md)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import update

from aibroker.agent import login_sessions as ls
from aibroker.agent import opencode_box as ob
from aibroker.agent import opencode_login as ol
from aibroker.agent.account_choices import ACCOUNT_CHOICES, CAPABILITY_PROVIDER, login_choices
from aibroker.agent.login_status import account_logins
from aibroker.config import Settings, get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginSessionRow, AgentLoginStatusRow
from aibroker.main import app
from tests import dash_seed as ds

ROOT = Path(__file__).resolve().parents[1]
FAKE = str(ROOT / "tests" / "fake_opencode.py")
LINK = "https://opencode.ai/console/device?user_code=WXYZ-1234"
PAGE = "/dashboard/subscriptions"
KEY = "0123456789abcdef" * 4
pytestmark = pytest.mark.usefixtures("writable_audit_log")
client = TestClient(app, headers=ds.same_origin())


@pytest.fixture
def make(monkeypatch, tmp_path):
    """make(mode) -> a Box over the same home, wired to the driver in place of the socket."""
    policy = tmp_path / "etc" / "opencode.json"
    policy.parent.mkdir()
    policy.write_text(json.dumps(ob.POLICY), encoding="utf-8")
    monkeypatch.setattr(ob, "_root_only", lambda info: True)
    monkeypatch.setattr(get_settings(), "AGENT_OPENCODE_ENABLED", True)
    if os.name == "nt":             # Python itself does not start on Windows without it
        real = ob.Box._env
        monkeypatch.setattr(ob.Box, "_env", lambda self, data, space: real(self, data, space) | {
            "SYSTEMROOT": os.environ["SYSTEMROOT"], "PYTHONIOENCODING": "utf-8"})

    def build(mode: str = "ok") -> ob.Box:
        box = ob.Box(tmp_path / "home", tmp_path / "scratch", (sys.executable, FAKE, mode), policy)

        async def call(method, path, body=None, *, timeout=5.0):
            code, data = await box.respond(method, path, json.dumps(body).encode() if body else b"")
            if code != 200:
                raise ol.BoxError(data["error"])
            return json.loads(json.dumps(data))

        monkeypatch.setattr(ol, "call", call)
        return box
    return build


def _live(box: ob.Box) -> str | None:
    store = box.live / "opencode" / "store.json"
    return store.read_text() if store.exists() else None


async def _until(driver: ol.Driver, session_id: int, *states: str) -> AgentLoginSessionRow:
    for _ in range(300):
        await driver.step()
        row = await ls.get_login(session_id)
        assert row is not None
        if row.state in states:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"still {row.state}")


async def _sign_in(*states: str) -> AgentLoginSessionRow:
    return await _until(ol.Driver(), await ls.start_session(*ol.ACCOUNT), *states)


async def _login():
    return next(a for a in await account_logins() if a.provider == "opencode-sub")


OVER = (ls.DONE, ls.FAILED, ls.EXPIRED, ls.CANCELLED)


# ─── the whole path with a fake CLI ──────────────────────────────────────────


def test_a_confirmed_sign_in_is_stored_and_reported(make, capfd) -> None:
    box = make()

    async def go():
        return await _sign_in(*OVER), await _login()

    row, login = ds.run(go())
    assert (row.state, row.user_code, row.message) == (ls.DONE, None, "signed in")
    assert (login.state, login.plan, login.name) == ("ok", "Home", "OCG_owner")
    assert "cred_ok" in (_live(box) or "")
    assert not box.staging.exists() and not box.previous.exists()
    assert "tok_SECRET" not in "".join(capfd.readouterr())


def test_the_owner_sees_the_link_and_the_code_while_the_cli_waits(make) -> None:
    box = make("wait")

    async def go():
        row = await _sign_in(ls.AWAITING)
        await box.cancel(None)
        return row

    row = ds.run(go())
    assert (row.verify_url, row.user_code) == (LINK, "WXYZ-1234")


@pytest.mark.parametrize(("mode", "state", "message"), [
    ("denied", ls.FAILED, "refused on the OpenCode page"),
    ("expired", ls.EXPIRED, "not confirmed in time"),
    ("garbage", ls.FAILED, "stopped with an error"),
    ("silent", ls.FAILED, "no sign-in link"),
    ("key", ls.FAILED, "without a subscription sign-in"),
    ("badlist", ls.FAILED, "interrupted"),
])
def test_a_failed_sign_in_keeps_the_working_login_and_no_cli_text(
        make, monkeypatch, capfd, mode, state, message) -> None:
    if mode == "silent":
        monkeypatch.setattr(ob, "LINK_WAIT_S", 0.5)

    async def go():
        make("ok")
        assert (await _sign_in(*OVER)).state == ls.DONE
        box = make(mode)
        return box, await _sign_in(*OVER)

    box, row = ds.run(go())
    assert row.state == state and message in row.message
    assert row.user_code is None
    assert "cred_ok" in (_live(box) or "") and not box.staging.exists()
    assert "tok_SECRET" not in row.message + "".join(capfd.readouterr()) + json.dumps(box.login.view())


def test_cancel_stops_the_cli_and_keeps_the_working_login(make) -> None:
    async def go():
        make("ok")
        await _sign_in(ls.DONE)
        box = make("wait")
        row = await _sign_in(ls.AWAITING)
        assert await ls.cancel_session(row.id)
        await ol.Driver().step()
        return box, await ls.get_login(row.id)

    box, row = ds.run(go())
    assert row.state == ls.CANCELLED and box.login.state == ob.CANCELLED
    assert not box.lock.locked() and "cred_ok" in _live(box) and not box.staging.exists()


def test_a_sign_in_confirmed_after_the_cancel_is_revoked_not_installed(make, tmp_path) -> None:
    box = make("ok")

    async def go():
        await box.start(5)
        await box.task
        assert box.login.state == ob.READY and _live(box) is None
        await box.cancel(5)

    ds.run(go())
    assert (tmp_path / "home" / "revoked.txt").read_text() == "cred_ok\n"
    assert _live(box) is None and not box.staging.exists()


def test_a_cancel_right_after_the_confirmation_keeps_the_working_login(make) -> None:
    async def go():
        make("ok")
        await _sign_in(ls.DONE)
        box = make("ok2")
        session_id = await ls.start_session(*ol.ACCOUNT)
        await ol.Driver().step()
        await box.task
        assert box.login.state == ob.READY          # confirmed, the api has not seen it yet
        assert await ls.cancel_session(session_id)
        await ol.Driver().step()
        return box, await ls.get_login(session_id)

    box, row = ds.run(go())
    assert row.state == ls.CANCELLED and box.login.state == ob.CANCELLED
    assert "cred_ok\"" in _live(box) and not box.staging.exists()


def test_a_login_being_put_in_place_cannot_be_cancelled_or_replaced(make) -> None:
    make("wait")

    async def go():
        session_id = await ls.start_session(*ol.ACCOUNT)
        assert await ls.advance(session_id, (ls.REQUESTED,), state=ls.VERIFYING)
        return session_id, await ls.cancel_session(session_id)

    session_id, cancelled = ds.run(go())
    assert cancelled is False
    client.cookies.update(ds.cookies())
    client.post(f"{PAGE}/opencode-sub/owner/login", follow_redirects=False)
    row = ds.run(ls.latest_session(*ol.ACCOUNT))
    assert (row.id, row.state) == (session_id, ls.VERIFYING)


def test_many_runs_leave_nothing_in_the_scratch_memory(make, tmp_path) -> None:
    box = make()

    async def go():
        await _sign_in(ls.DONE)
        for _ in range(4):
            assert (await box.status())["logged_in"]
            assert list((tmp_path / "scratch").iterdir()) == []

    ds.run(go())


def test_a_code_nobody_confirms_expires(make, monkeypatch) -> None:
    box = make("wait")

    async def go():
        row = await _sign_in(ls.AWAITING)
        monkeypatch.setattr(get_settings(), "AGENT_LOGIN_CODE_WAIT_S", -1)
        row = await _until(ol.Driver(), row.id, *OVER)
        await ol.Driver().step()
        return row

    assert ds.run(go()).state == ls.EXPIRED
    assert box.login.state == ob.CANCELLED


def test_a_restarted_container_ends_the_session(make, monkeypatch) -> None:
    async def go():
        first = make("wait")
        row = await _sign_in(ls.AWAITING)
        make("wait")                    # a new process remembers nothing
        monkeypatch.setattr(ol, "HANDOVER", timedelta(0))
        await asyncio.sleep(0.01)
        row = await _until(ol.Driver(), row.id, *OVER)
        await first.cancel(None)
        return row

    row = ds.run(go())
    assert row.state == ls.FAILED and "interrupted" in row.message


def test_a_container_that_does_not_answer_fails_the_sign_in(make, monkeypatch, tmp_path) -> None:
    real = ol.call
    make()
    monkeypatch.setattr(ol, "call", real)
    monkeypatch.setattr(ol, "SOCKET", tmp_path / "none.sock")
    row = ds.run(_sign_in(*OVER))
    assert row.state == ls.FAILED and "does not answer" in row.message
    assert ds.run(_login()).state == "unknown"          # not "signed out"


def test_two_web_workers_make_one_sign_in(make) -> None:
    box = make()
    starts = []
    real = box._attempt

    async def count(login):
        starts.append(login.id)
        await real(login)

    box._attempt = count

    async def go():
        session_id = await ls.start_session(*ol.ACCOUNT)
        rows = await asyncio.gather(*(_until(ol.Driver(), session_id, *OVER) for _ in range(2)))
        return session_id, rows

    session_id, rows = ds.run(go())
    assert starts == [session_id] and {r.state for r in rows} == {ls.DONE}


def test_a_late_step_does_not_cancel_a_newer_sign_in(make) -> None:
    box = make("wait")

    async def go():
        old = await ls.start_session(*ol.ACCOUNT)
        await ls.cancel_session(old)
        row = await ls.get_login(old)
        await box.start(old + 1)
        await ol._stop_left_over(row)
        state = box.login.state
        await box.cancel(None)
        return state

    assert ds.run(go()) == ob.STARTING


# ─── the container's program ─────────────────────────────────────────────────


def test_without_the_policy_the_cli_does_not_start(make, monkeypatch, tmp_path) -> None:
    box = make()
    (box.live / "opencode").mkdir(parents=True)

    async def never(*a, **k):
        raise AssertionError("the CLI was started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", never)
    weaker = json.loads(json.dumps(ob.POLICY))
    weaker["policies"].append({"action": "provider.use", "resource": "*", "effect": "allow"})
    for text in (json.dumps(weaker), "{", None):
        if text is None:
            box.policy.unlink()
        else:
            box.policy.write_text(text)
        assert ds.run(box.respond("GET", "/v1/status", b"")) == (409, {"error": "policy"})
    row = ds.run(_sign_in(*OVER))
    assert row.state == ls.FAILED and "policy" in row.message


def test_the_policy_file_must_be_alone_and_only_root_may_change_it(make, monkeypatch) -> None:
    box = make()
    assert ob.policy_in_place(box.policy)
    extra = box.policy.with_name("opencode.jsonc")
    extra.write_text("{}")
    assert not ob.policy_in_place(box.policy)
    extra.unlink()
    monkeypatch.undo()
    info = os.stat_result((0o100644, 0, 0, 1, 0, 0, 1, 0, 0, 0))
    assert ob._root_only(info)
    assert not ob._root_only(os.stat_result((0o100664, 0, 0, 1, 0, 0, 1, 0, 0, 0)))
    assert not ob._root_only(os.stat_result((0o100644, 0, 0, 1, 10003, 0, 1, 0, 0, 0)))


def test_the_policy_allows_only_the_go_subscription() -> None:
    allowed = {(p["action"], p["resource"]) for p in ob.POLICY["policies"] if p["effect"] == "allow"}
    assert allowed == {("provider.use", "opencode-go"), ("integration.connect", "opencode"),
                       ("integration.use", "opencode"), ("integration.use", "opencode#*"),
                       ("mcp.use", "broker")}      # the client's tools, from the box itself
    first = {}
    for p in ob.POLICY["policies"]:
        first.setdefault(p["action"], (p["resource"], p["effect"]))
    assert set(first.values()) == {("*", "deny")} and len(first) == 8


def test_the_cli_gets_no_variable_of_the_container(make, monkeypatch) -> None:
    monkeypatch.setenv("OPENCODE_API_KEY", "sk-test")       # the fake CLI refuses to run with it
    assert ds.run(_go_done(make())) == ls.DONE


async def _go_done(_box: ob.Box) -> str:
    return (await _sign_in(*OVER)).state


def test_a_home_over_the_limit_is_refused(make, monkeypatch) -> None:
    box = make()
    ds.run(_go_done(box))
    monkeypatch.setattr(ob, "HOME_LIMIT", 1)
    assert ds.run(box.respond("GET", "/v1/status", b"")) == (409, {"error": "disk"})


def test_a_stop_during_the_swap_keeps_a_login(make) -> None:
    box = make()
    ds.run(_go_done(box))
    box.live.rename(box.previous)
    assert "cred_ok" in (_live(make()) or "")


def test_status_of_a_new_container_does_not_start_the_cli(make, monkeypatch) -> None:
    box = make()
    monkeypatch.setattr(box, "_run", None)
    assert ds.run(box.status()) == {"logged_in": False, "label": None, "reason": "signed_out"}


def test_account_status_accepts_only_a_live_browser_sign_in() -> None:
    oauth = {"type": "credential", "method": "oauth", "label": "Home\x07", "id": "c"}
    assert ob.account_status([oauth])["label"] == "Home"
    assert ob.account_status([oauth | {"status": {"status": "needs_auth"}}])["reason"] == "needs_auth"
    for other in ({"type": "env", "name": "OPENCODE_API_KEY"}, oauth | {"method": "key"}):
        assert ob.account_status([other]) == {"logged_in": False, "label": None, "reason": "api_key"}


def test_only_console_links_pass() -> None:
    assert ob.clean_link(LINK) == LINK
    for bad in ("http://opencode.ai/console/x", "https://opencode.ai@evil.example/console/x",
                "https://opencode.ai:8443/console/x", "https://opencode.ai/x", "https://opencode.ai/console/ x",
                "https://opencode.ai/console/" + "x" * 500, None):
        assert ob.clean_link(bad) is None, bad
    # a line that is still being printed is not read
    assert ob.parse_prompt(f"Enter code: AB-12\n{LINK}") is None


def test_bad_requests_are_refused(make) -> None:
    box = make()
    for method, path, body, code in (("POST", "/v1/login", b"[]", 400), ("POST", "/v1/login", b"{", 400),
                                     ("POST", "/v1/login", b'{"id":true}', 400), ("GET", "/v1/x", b"", 404),
                                     ("POST", "/v1/login/install", b'{"id":9}', 409)):
        assert ds.run(box.respond(method, path, body))[0] == code


@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="needs Unix sockets")
def test_the_real_socket_client_and_server(make, monkeypatch, tmp_path) -> None:
    real = ol.call
    box = make()
    monkeypatch.setattr(ol, "call", real)
    monkeypatch.setattr(ol, "SOCKET", tmp_path / "b.sock")

    async def go():
        async with await asyncio.start_unix_server(box.serve, tmp_path / "b.sock", limit=4096):
            with pytest.raises(ol.BoxError, match="unknown_login"):
                await real("POST", "/v1/login/install", {"id": 1})
            return await _sign_in(*OVER)

    assert ds.run(go()).state == ls.DONE


# ─── status, sign-out, console ───────────────────────────────────────────────


def test_probe_reads_the_cli_at_most_every_ten_minutes(make, monkeypatch) -> None:
    box = make()
    asked = []
    real = box.status

    async def status():
        asked.append(1)
        return await real()

    box.status = status

    async def go():
        await ol.Driver().step()
        await ol.Driver().step()
        async with get_session() as s:
            await s.execute(update(AgentLoginStatusRow).values(
                checked_at=ds.now() - timedelta(seconds=ol.PROBE_S + 1)))
        await ol.Driver().step()
        return await _login()

    login = ds.run(go())
    assert len(asked) == 2 and (login.state, login.reason) == ("logged_out", "not signed in")


def test_sign_out_revokes_and_deletes(make, tmp_path) -> None:
    box = make()

    async def go():
        await _sign_in(ls.DONE)
        assert await ol.sign_out() is None
        return await _login()

    assert ds.run(go()).state == "logged_out"
    assert (tmp_path / "home" / "revoked.txt").read_text() == "cred_ok\n"
    assert not box.live.exists()


def test_sign_out_waits_for_a_running_sign_in(make) -> None:
    make()

    async def go():
        await ls.start_session(*ol.ACCOUNT)
        return await ol.sign_out()

    assert "cancel it first" in ds.run(go())


def test_page_shows_the_code_the_notice_and_sign_out(make, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "CONSOLE_ONLY_HTML", False)
    box = make("wait")
    client.cookies.update(ds.cookies())
    r = client.post(f"{PAGE}/opencode-sub/owner/login", follow_redirects=False)
    assert r.status_code == 303 and "Sign-in+started" in r.headers["location"]

    async def awaiting():
        row = await ls.latest_session(*ol.ACCOUNT)
        row = await _until(ol.Driver(), row.id, ls.AWAITING)
        await box.cancel(None)
        return row

    row = ds.run(awaiting())
    panel = client.get(f"{PAGE}/opencode-sub/owner/login").text
    assert "WXYZ-1234" in panel and LINK.replace("&", "&amp;") in panel
    assert "every 2s" in panel and 'name="code"' not in panel
    page = client.get(PAGE).text
    assert "Use balance" in page and "https://opencode.ai/console" in page
    assert client.post(f"{PAGE}/login/{row.id}/cancel", follow_redirects=False).status_code == 303
    make("ok")
    ds.run(_sign_in(ls.DONE))
    assert "/opencode-sub/owner/logout" in client.get(PAGE).text
    r = client.post(f"{PAGE}/opencode-sub/owner/logout", follow_redirects=False)
    assert "Signed+out" in r.headers["location"]
    r = client.post(f"{PAGE}/claude-sub/owner/logout", follow_redirects=False)
    assert "no+sign-out" in r.headers["location"]


def test_console_routes_show_the_code_the_notice_and_sign_out(make, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(KEY.encode()).hexdigest())
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "subscriptions:manage")
    head = {"X-Console-Key": KEY}
    url = "/management/subscriptions"
    box = make("wait")

    def card():
        accounts = client.get(url, headers=head).json()["accounts"]
        return next(a for a in accounts if a["provider"] == "opencode-sub")

    assert "Use balance" in card()["notice"] and card()["notice_url"] == "https://opencode.ai/console"
    started = client.post(f"{url}/opencode-sub/owner/login", headers=head).json()

    async def awaiting():
        await _until(ol.Driver(), started["id"], ls.AWAITING)
        await box.cancel(None)

    ds.run(awaiting())
    panel = client.get(f"{url}/opencode-sub/owner/login", headers=head).json()
    assert (panel["auth_url"], panel["user_code"]) == (LINK, "WXYZ-1234")
    assert panel["polling"] is True and panel["wants_code"] is False and panel["expires_at"]
    assert client.post(f"{url}/opencode-sub/owner/logout", headers=head).status_code == 409
    assert client.post(f"{url}/login/{panel['id']}/cancel", headers=head).json()["user_code"] is None
    make("ok")
    ds.run(_sign_in(ls.DONE))
    assert card()["can_sign_out"] is True and card()["state"] == "ok"
    assert client.post(f"{url}/opencode-sub/owner/logout", headers=head).status_code == 204
    assert card()["state"] == "logged_out" and card()["can_sign_out"] is False
    assert client.post(f"{url}/codex-sub/owner/logout", headers=head).status_code == 404


def test_off_by_default_and_never_offered_for_work(monkeypatch) -> None:
    assert type(get_settings()).model_fields["AGENT_OPENCODE_ENABLED"].default is False
    assert login_choices() == ACCOUNT_CHOICES
    client.cookies.update(ds.cookies())
    assert client.get(f"{PAGE}/opencode-sub/owner/login").status_code == 404
    monkeypatch.setattr(get_settings(), "AGENT_OPENCODE_ENABLED", True)
    assert [c.provider for c in login_choices()][-1] == "opencode-sub"
    assert "opencode-sub" not in {c.provider for c in ACCOUNT_CHOICES} | set(CAPABILITY_PROVIDER.values())


# ─── image and compose ───────────────────────────────────────────────────────


def test_the_image_pins_the_cli_and_holds_nothing_of_the_broker(tmp_path) -> None:
    text = (ROOT / "infra/opencode-worker/Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"OPENCODE_VERSION=\d+\.\d+\.\d+\n", text)
    assert re.search(r"OPENCODE_SHA256=[0-9a-f]{64}\n", text) and "sha256sum -c" in text
    assert re.findall(r"^COPY (?!--from=cli)(.+) \S+$", text, re.M) == [
        "src/aibroker/agent/opencode_box.py src/aibroker/agent/opencode_runner.py "
        "src/aibroker/agent/opencode_tools.py"]
    # as in the image: the three files alone, without the Broker's package or its libraries
    package = tmp_path / "aibroker" / "agent"
    package.mkdir(parents=True)
    for name in ("opencode_box.py", "opencode_runner.py", "opencode_tools.py"):
        shutil.copy(ROOT / "src/aibroker/agent" / name, package)
    code = (f"import runpy, sys; sys.path.insert(0, {str(tmp_path)!r}); sys.argv[1:] = ['--print-policy']; "
            "runpy.run_module('aibroker.agent.opencode_box', run_name='__main__')")
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True,
                         check=True).stdout
    assert json.loads(out) == ob.POLICY


def test_compose_gives_the_container_nothing_to_reach() -> None:
    data = yaml.safe_load((ROOT / "docker-compose.opencode.yml").read_text(encoding="utf-8"))
    box, api = data["services"]["agent-opencode"], data["services"]["api"]
    assert box["profiles"] == ["opencode"]
    assert not {"environment", "env_file", "ports", "group_add", "privileged", "cap_add"} & set(box)
    assert box["networks"] == ["opencode_egress"]
    assert [v.split(":")[0] for v in box["volumes"]] == ["agent_opencode_auth", "agent_opencode_rpc"]
    assert box["read_only"] is True and box["cap_drop"] == ["ALL"]
    assert {"mem_limit", "memswap_limit", "pids_limit", "ulimits"} <= set(box)
    assert api["volumes"] == ["agent_opencode_rpc:/run/aibroker-agent-opencode:ro"]
    assert api["environment"] == {"AGENT_OPENCODE_ENABLED": "${AGENT_OPENCODE_ENABLED:-false}",
                                  "AGENT_OPENCODE_RUNS_ENABLED": "${AGENT_OPENCODE_RUNS_ENABLED:-false}",
                                  "AGENT_CONCURRENCY_OPENCODE": "${AGENT_CONCURRENCY_OPENCODE:-3}"}
    assert Settings.model_fields["AGENT_CONCURRENCY_OPENCODE"].default == ob.RUNS_MAX == 3
