from uuid import UUID


def assignment_contractor_uuid(raw_id: str | None) -> UUID | None:
    """Parse the request-side UUID while preserving the original Contractor key."""
    if raw_id:
        try:
            return UUID(raw_id)
        except ValueError:
            pass
    return None
