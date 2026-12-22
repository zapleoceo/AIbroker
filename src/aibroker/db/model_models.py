"""Models and OpenAI-compatible providers managed by the owner (migration 042) — mirror
infra/sql/init.sql."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from aibroker.db.engine import Base
from aibroker.db.models import JSONB


class BrokerProviderRow(Base):
    __tablename__ = "broker_providers"
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    base_url: Mapped[str] = mapped_column(String(300), nullable=False)
    # The existing api_keys row whose credential serves this provider; NULL: keys saved under its name.
    key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)


class BrokerModelRow(Base):
    __tablename__ = "broker_models"
    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    # "code": copied from the list in the code and kept equal to it; "owner": added or edited by the owner.
    source: Mapped[str] = mapped_column(String(8), default="owner", nullable=False)
    pricing: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    input_usd_per_mtok: Mapped[float | None] = mapped_column(Float)
    output_usd_per_mtok: Mapped[float | None] = mapped_column(Float)
    cache_read_usd_per_mtok: Mapped[float | None] = mapped_column(Float)
    usd_per_minute: Mapped[float | None] = mapped_column(Float)
    usd_per_kchar: Mapped[float | None] = mapped_column(Float)
    capabilities: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    tools: Mapped[bool | None] = mapped_column(Boolean)
    context_tokens: Mapped[int | None] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # A real call on this model succeeded (or the code vouches for it): it may be enabled.
    verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    probe_status: Mapped[str] = mapped_column(String(8), default="never", nullable=False)
    probe_error: Mapped[str | None] = mapped_column(String(400))
    probed_at: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
