"""Route queues and their versions (migrations 039-040, T1 §5) — mirror infra/sql/init.sql."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from aibroker.db.engine import Base
from aibroker.db.models import JSONB


class RouteQueueRow(Base):
    __tablename__ = "route_queues"
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="request_type", nullable=False)
    active_version: Mapped[int | None] = mapped_column(Integer)
    owner_project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class RouteQueueVersionRow(Base):
    __tablename__ = "route_queue_versions"
    name: Mapped[str] = mapped_column(
        String(64), ForeignKey("route_queues.name", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="draft", nullable=False)
    capability: Mapped[str] = mapped_column(String(30), nullable=False)
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    deadline_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    hedge_after_ms: Mapped[int | None] = mapped_column(Integer)
    max_concurrency: Mapped[int | None] = mapped_column(Integer)
    budget_usd_day: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    data_policy: Mapped[str] = mapped_column(String(16), default="personal_ok", nullable=False)
    json_required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
