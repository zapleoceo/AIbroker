"""Does a file hold something that looks like a key, a token or a password. Used before files leave the
executor: the quick checks copy (checks_snapshot.py) and the proposal patch (executor_publish.py)."""
from __future__ import annotations

import re

_WINDOW, _OVERLAP = 1024 * 1024, 8192    # content is searched in pieces, so other threads get their turn

# Every pattern starts where a run of its characters starts, or is bounded: linear time on hostile text.
_START = rb"(?<![A-Za-z0-9_-])"
_SECRET_CONTENT = re.compile(rb"|".join((
    rb"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY",
    _START + rb"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
    _START + rb"(?:sk|sess)-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{16,}",
    _START + rb"(?:gh[opsru]_|github_pat_|glpat-|npm_|pypi-|hf_|[rs]k_live_|GOCSPX-)[A-Za-z0-9_-]{16,}",
    _START + rb"xox[a-z]-[A-Za-z0-9-]{10,}",
    _START + rb"(?:AKIA|ASIA)[0-9A-Z]{16}",
    _START + rb"AIza[A-Za-z0-9_-]{30,}",
    _START + rb"[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}",               # Telegram bot
    _START + rb"1[A-Za-z0-9_-]{300,}",                           # Telethon session string
    rb"://[^\s:/@\"'<>{}$]{0,100}:(?=[^\s/@\"'<>{}$]{0,200}[0-9])(?=[^\s/@\"'<>{}$]{0,200}[A-Za-z])"
    rb"[^\s/@\"'<>{}$]{8,200}@",
)))
_ASSIGNED = re.compile(
    rb"(?:secret|token|passw(?:or)?d|api_?key|private_?key|access_?key|auth_?key|credential)"
    rb"[A-Za-z0-9_-]{0,40}[\"']?[ \t]{0,20}[:=][ \t]{0,20}([\"']?)([A-Za-z0-9+/=_~-]{16,200})", re.IGNORECASE)


def secret_content(data: bytes) -> bool:
    """Whether the bytes hold something that looks like a key, a token or a password. Best effort: the
    allowlist and the names are the first two nets."""
    data = data.replace(b"\0", b"")                              # UTF-16 text is found too
    for start in range(0, max(len(data), 1), _WINDOW):
        piece = data[start:start + _WINDOW + _OVERLAP]
        if _SECRET_CONTENT.search(piece):
            return True
        for found in _ASSIGNED.finditer(piece):
            digits = sum(48 <= char <= 57 for char in found[2])
            if digits >= (1 if found[1] else 2):                 # unquoted it is more often a name in code
                return True
    return False
