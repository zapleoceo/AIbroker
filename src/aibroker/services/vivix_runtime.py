"""Trusted integration boundary. VIVIX_A1_ENABLED switches on the A1 runtime (services/vivix_a1.py)."""
from dataclasses import dataclass, field
from typing import Any, Protocol

from aibroker.db.models import ProjectRow
from aibroker.providers.vivix import VivixVideoTransport
from aibroker.providers.vivix_admission import VivixQuote
from aibroker.providers.vivix_media import MediaEvidence
from aibroker.services.vivix_store import Snapshot, VivixLimits


@dataclass(frozen=True)
class Authorization:
    api_key_id: int
    account_id: str
    allowed_models: frozenset[str]
    quote: VivixQuote
    limits: VivixLimits
    materials_verified: bool = False
    media: dict[str, MediaEvidence] = field(default_factory=dict)


@dataclass(frozen=True)
class Receipt:
    actual_usd: str
    evidence: str


class VivixRuntime(Protocol):
    transport: VivixVideoTransport

    async def authorize(self, project: ProjectRow, model: str,
                        inputs: dict[str, Any]) -> Authorization: ...

    async def receipt(self, job: Snapshot) -> Receipt | None: ...


_runtime: VivixRuntime | None = None


def get_runtime() -> VivixRuntime | None:
    """The A1 runtime when enabled (owner decision 2026-12-18: A1 only, price-table billing).
    Migrations 028-030 and 038 must be applied first (docs/vivix.md)."""
    global _runtime
    from aibroker.config import get_settings

    if not get_settings().VIVIX_A1_ENABLED:
        return None
    if _runtime is None:
        from aibroker.services.vivix_a1 import VivixA1Runtime

        _runtime = VivixA1Runtime()
    return _runtime
