# Exact definitions from main first-parent a5fd3680e8666081a68675ea3ec30f3c244940fb app/models/assignment.py

class AssignmentStatus(str, enum.Enum):
    """Статусы процесса назначения исполнителя."""

    SEARCHING = "searching"
    ASSIGNED = "assigned"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"

assignment_status_type = ENUM(
    AssignmentStatus,
    name="assignment_status",
    metadata=Base.metadata,
    values_callable=lambda members: [member.value for member in members],
)
