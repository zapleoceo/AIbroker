"""A stand-in for the OpenCode CLI. `mode` (first argument) chooses how a sign-in goes."""
import json
import os
import pathlib
import sys
import time

mode, args = sys.argv[1], sys.argv[2:]
home = pathlib.Path(os.environ["XDG_DATA_HOME"]) / "opencode"
store = home / "store.json"
if args[0] in ("serve", "--server"):
    import fake_opencode_task
    sys.exit(fake_opencode_task.main(mode, args))
assert args[:2] == ["--standalone", "auth"], args
assert "OPENCODE_API_KEY" not in os.environ
pathlib.Path(os.environ["TMPDIR"], "unpacked.so").write_bytes(b"x" * 1000)
pathlib.Path(os.environ["XDG_CACHE_HOME"], "cache").write_bytes(b"x" * 1000)
say = lambda text: print(text, flush=True)  # noqa: E731

if args[2] == "login":
    assert args[3:] == ["opencode", "--method", "device"], args
    say("\x1b[36m◇\x1b[0m  Authorization started")
    if mode == "garbage":
        say("tok_SECRET https://evil.example/console/device Enter code: <<<>>>")
        say("https://opencode.ai.evil.example/console/x https://opencode.ai/other")
        sys.exit(1)
    if mode == "silent":
        time.sleep(60)
    say("◇  Enter code: \x1b[1mWXYZ-1234\x1b[0m")
    say("│  https://opencode.ai/console/device?user_code=WXYZ-1234")
    say("◒  Waiting for authorization...")
    if mode == "denied":
        say("■  access denied tok_SECRET")
        sys.exit(1)
    if mode == "expired":
        say("■  Authorization expired")
        sys.exit(1)
    if mode == "wait":
        time.sleep(60)
    home.mkdir(parents=True, exist_ok=True)
    method = "key" if mode == "key" else "oauth"
    store.write_text(json.dumps([{"id": "opencode", "name": "OpenCode", "connections": [
        {"type": "credential", "id": f"cred_{mode}", "label": "Home", "method": method}]}]))
    say("◇  Connected to OpenCode tok_SECRET")
elif args[2] == "list":
    if mode == "badlist":
        say("tok_SECRET not json")
    else:
        say(store.read_text() if store.exists() else "[]")
elif args[2] == "logout":
    with open(os.environ["XDG_DATA_HOME"] + "/../revoked.txt", "a") as f:
        f.write(args[4] + "\n")
    store.write_text("[]")
