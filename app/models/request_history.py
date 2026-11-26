import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base
from models.request import RequestStatus, ServiceRequest, request_status_type


class RequestStatusHistory(Base):
    """Зафиксированный переход между статусами сервисной заявки."""

    __tablename__ = "request_status_history"
    __table_args__ = (
        UniqueConstraint("request_id", "sequence", name="uq_request_status_history_request_sequence"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("service_requests.id", ondelete="RESTRICT"),
    )
    sequence: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer)
    from_status: Mapped[RequestStatus | None] = mapped_column(request_status_type)
    to_status: Mapped[RequestStatus] = mapped_column(request_status_type)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_type: Mapped[str] = mapped_column(String())
    actor_id: Mapped[str | None] = mapped_column(String())
    reason_code: Mapped[str] = mapped_column(String())

    request: Mapped[ServiceRequest] = relationship(back_populates="status_history")
