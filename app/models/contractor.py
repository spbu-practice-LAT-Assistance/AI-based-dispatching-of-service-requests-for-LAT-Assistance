import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


class Contractor(Base):
    """Исполнитель, его местоположение, профили техники и параметры подбора."""

    __tablename__ = "contractors"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    empty_profile: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    loaded_profile: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))

    # --- Поля модуля 2 (подбор и назначение) ---
    contact_phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    service_types: Mapped[list[str]] = mapped_column(
        JSONB(none_as_null=True),
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    service_area: Mapped[list[str]] = mapped_column(
        JSONB(none_as_null=True),
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    vehicle_types: Mapped[list[str]] = mapped_column(
        JSONB(none_as_null=True),
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    avg_response_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active_requests_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"),
    )
    max_concurrent_requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1"),
    )
    is_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true"), index=True,
    )

    # Личная привязка сохраняется, даже когда предложения направляются в общий чат.
    bound_telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), onupdate=func.now())

    orders: Mapped[list["ContractorOrder"]] = relationship(back_populates="contractor")
    rating: Mapped["ContractorRating | None"] = relationship(back_populates="contractor", uselist=False)
    service_prices: Mapped[list["ContractorServicePrice"]] = relationship(
        back_populates="contractor",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Contractor {self.id} '{self.name}'>"


class ContractorServicePrice(Base):
    """Тариф исполнителя на конкретную услугу: базовая цена + цена минуты пути (в рублях)."""

    __tablename__ = "contractor_service_prices"
    __table_args__ = (
        UniqueConstraint(
            "contractor_id",
            "service_type",
            name="uq_contractor_service_prices_contractor_service",
        ),
        CheckConstraint(
            "base_price >= 0",
            name="ck_contractor_service_prices_base_price_non_negative",
        ),
        CheckConstraint(
            "price_per_minute >= 0",
            name="ck_contractor_service_prices_ppm_non_negative",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    contractor_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("contractors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    service_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    base_price: Mapped[Decimal] = mapped_column(
        Numeric(10, 2),
        nullable=False,
        comment="Базовая стоимость услуги в рублях",
    )
    price_per_minute: Mapped[Decimal] = mapped_column(
        Numeric(10, 2),
        nullable=False,
        comment="Стоимость минуты пути до заказчика в рублях",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), onupdate=func.now())

    contractor: Mapped["Contractor"] = relationship(back_populates="service_prices")

    def __repr__(self) -> str:
        return (
            f"<ContractorServicePrice contractor={self.contractor_id} "
            f"service={self.service_type} base={self.base_price} ppm={self.price_per_minute}>"
        )


class ContractorOrder(Base):
    """Факт выполнения/обработки одной заявки конкретным исполнителем."""

    __tablename__ = "contractor_orders"
    __table_args__ = (
        UniqueConstraint("contractor_id", "order_id", name="uq_contractor_orders_contractor_order"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid())
    contractor_id: Mapped[str] = mapped_column(ForeignKey("contractors.id", ondelete="RESTRICT"), nullable=False, index=True)
    order_id: Mapped[str] = mapped_column(String(128), nullable=False)
    offered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    response_minutes: Mapped[float | None] = mapped_column(Float)
    deadline_met: Mapped[bool | None] = mapped_column(Boolean)
    successful: Mapped[bool | None] = mapped_column(Boolean)
    cancelled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    excluded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    cancellation_reason: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    contractor: Mapped["Contractor"] = relationship(back_populates="orders")


class ContractorRating(Base):
    """Сохранённый исторический рейтинг. Бонус близости здесь не хранится."""

    __tablename__ = "contractor_ratings"

    contractor_id: Mapped[str] = mapped_column(ForeignKey("contractors.id", ondelete="CASCADE"), primary_key=True)
    score: Mapped[float] = mapped_column(Float, nullable=False, default=50.0, server_default="50")
    is_neutral: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    total_orders: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    evidence_orders: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    response_score: Mapped[float | None] = mapped_column(Float)
    deadline_score: Mapped[float | None] = mapped_column(Float)
    outcome_score: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    note: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        default="Недостаточно данных",
        server_default="Недостаточно данных",
    )

    contractor: Mapped["Contractor"] = relationship(back_populates="rating")
