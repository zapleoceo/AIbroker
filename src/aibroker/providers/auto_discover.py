"""Auto-discover a key's real free-tier limits by probing once + parsing
the rate-limit response headers. Called from the key-create flow (admin +
dashboard) so the dashboard bar reflects the actual cap on day-one.

Stores into api_keys.discovered_req_limit / discovered_tok_limit /
limits_discovered_at. Falls back gracefully to PROVIDER_QUOTAS defaults
in providers/quotas.py when headers don't carry usable values.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import func, update

from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow
from aibroker.providers.health_probes import extract_quota_headers, probe_with_headers

log = logging.getLogger(__name__)


async def discover_and_store(api_key_id: int, provider: str, plain_token: str, *,
                             account_id: str | None = None,
                             expected_ciphertext: str | None = None) -> None:
    """Probe and save available quotas as a best-effort operation."""
    try:
        verdict, _, _, headers = await probe_with_headers(provider, plain_token, account_id)
        req_limit, tok_limit = extract_quota_headers(provider, headers)
        if req_limit is None and tok_limit is None:
            log.info("auto-discover: %s key=%s has no quota headers (verdict=%s)",
                     provider, api_key_id, verdict)
            return
        statement = update(ApiKeyRow).where(ApiKeyRow.id == api_key_id)
        if expected_ciphertext is not None:
            # A slower probe for the old credential must not overwrite new quotas.
            statement = statement.where(ApiKeyRow.token_encrypted == expected_ciphertext)
        async with get_session() as s:
            await s.execute(statement.values(
                discovered_req_limit=func.coalesce(req_limit, ApiKeyRow.discovered_req_limit),
                discovered_tok_limit=func.coalesce(tok_limit, ApiKeyRow.discovered_tok_limit),
                limits_discovered_at=datetime.now(UTC).replace(tzinfo=None)))
    except Exception as exc:
        log.warning("auto-discover failed for provider=%s key=%s: %s",
                    provider, api_key_id, type(exc).__name__)
