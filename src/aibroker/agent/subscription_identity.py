"""Tells whether two logins are the same real subscription, without showing whose it is.

The worker is the only process that sees the CLI's files, and it holds no broker secret. It stores a
digest of the provider's own account ids (`read_subject`); the API turns that digest into a keyed
fingerprint (`account_fingerprint`). No id, mailbox or token is stored, returned or logged.
docs/subscription-logins.md.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from aibroker.agent.login_install import ACCOUNT_KEY, STATE
from aibroker.config import get_settings

CODEX_AUTH = "auth.json"
FINGERPRINT_HEX = 16
_SUBJECT_LABEL = "aibroker:subscription-subject:v1"
_FINGERPRINT_LABEL = "aibroker:subscription-fingerprint:v1"
# provider -> (its state directory, the file, the section, the ids that name one subscription).
# A Claude account can sit in several organizations, each with its own limits: both ids are needed.
_SOURCES: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "claude-sub": ("CLAUDE_CONFIG_DIR", STATE, ACCOUNT_KEY, ("accountUuid", "organizationUuid")),
    "codex-sub": ("CODEX_HOME", CODEX_AUTH, "tokens", ("account_id",)),
}


def _uuid(value: Any) -> str | None:
    """Only a real UUID: the stored digest is safe because its input cannot be guessed."""
    if not isinstance(value, str):
        return None
    try:
        parsed = UUID(value)
    except ValueError:
        return None
    return str(parsed) if parsed.int else None


def read_subject(provider: str, env: Mapping[str, str] | None = None) -> str | None:
    """Digest of the account this worker is signed in with; None when any id is missing."""
    source = _SOURCES.get(provider)
    home = (os.environ if env is None else env).get(source[0]) if source else None
    if source is None or not home:
        return None
    _, name, section, fields = source
    try:
        data = json.loads((Path(home) / name).read_bytes())
    except (OSError, ValueError):
        return None
    account = data.get(section) if isinstance(data, dict) else None
    if not isinstance(account, dict):
        return None
    ids = [found for field in fields if (found := _uuid(account.get(field))) is not None]
    if len(ids) != len(fields):
        return None
    return hashlib.sha256("\n".join((_SUBJECT_LABEL, provider, *ids)).encode()).hexdigest()


def account_fingerprint(subject: str) -> str:
    """API process only: a worker has a placeholder TOKEN_SECRET and would give another value."""
    return hmac.new(get_settings().TOKEN_SECRET.encode(),
                    f"{_FINGERPRINT_LABEL}\n{subject}".encode(),
                    hashlib.sha256).hexdigest()[:FINGERPRINT_HEX]
