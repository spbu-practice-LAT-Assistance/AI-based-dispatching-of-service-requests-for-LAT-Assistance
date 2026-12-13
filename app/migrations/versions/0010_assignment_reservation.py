"""Persist assignment reservation ownership.

Revision ID: 0010_assignment_reservation
Revises: 0009_assignment_completed_status
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_assignment_reservation"
down_revision = "0009_assignment_completed_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "assignments",
        sa.Column("reservation_state", sa.String(8), nullable=False, server_default="unknown"),
    )
    op.create_check_constraint(
        "ck_assignments_reservation_state", "assignments",
        "reservation_state IN ('unknown', 'reserved', 'released')",
    )


def downgrade() -> None:
    bind = op.get_bind()
    # Hold the DDL lock through the check so accept cannot create new proof in between.
    bind.execute(sa.text("LOCK TABLE assignments IN ACCESS EXCLUSIVE MODE"))
    has_reservation_proof = bind.scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM assignments WHERE reservation_state <> 'unknown')"
    ))
    if has_reservation_proof:
        raise RuntimeError("Cannot downgrade while assignments retain reservation ownership evidence")
    op.drop_column("assignments", "reservation_state")
