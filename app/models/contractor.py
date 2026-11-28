import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class Contractor(Base):
    """Исполнитель (эвакуатор) для подбора и назначения."""

    __tablename__ = "contractors"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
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
    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_response_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active_requests_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"),
    )
    max_concurrent_requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1"),
    )

    location_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    vehicle_types: Mapped[list[str]] = mapped_column(
        JSONB(none_as_null=True),
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    is_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true"), index=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), nullable=True,
    )

    def __repr__(self) -> str:
        return f"<Contractor {self.id} '{self.company_name}'>"