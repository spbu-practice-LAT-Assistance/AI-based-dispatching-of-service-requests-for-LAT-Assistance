from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import RequestStatusHistory
from models.request import RequestStatus, ServiceRequest


async def record_status_transition(
    db: AsyncSession,
    request: ServiceRequest,
    to_status: RequestStatus,
    reason_code: str,
) -> None:
    """Добавляет переход для новой заявки или для строки, заблокированной вызывающим кодом."""
    from_status = request.status
    if from_status == to_status:
        return

    last_sequence = 0
    if request.id is not None:
        # Запись заявки и истории будут отправлены вместе при flush вызывающего кода.
        with db.no_autoflush:
            last_sequence = await db.scalar(
                select(func.max(RequestStatusHistory.sequence))
                .where(RequestStatusHistory.request_id == request.id)
            )
    pending_sequence = max(
        (event.sequence for event in db.new if isinstance(event, RequestStatusHistory) and event.request is request),
        default=0,
    )

    request.status = to_status
    db.add(RequestStatusHistory(
        request=request,
        sequence=max(last_sequence or 0, pending_sequence) + 1,
        revision=request.revision,
        from_status=from_status,
        to_status=to_status,
        actor_type="system",
        reason_code=reason_code,
    ))
