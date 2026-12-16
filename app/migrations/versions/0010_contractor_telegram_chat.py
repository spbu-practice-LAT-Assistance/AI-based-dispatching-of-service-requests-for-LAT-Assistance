"""telegram_chat_id для доставки офферов исполнителям (модуль 5)"""

import sqlalchemy as sa
from alembic import op

revision = "0010_contractor_telegram_chat"
down_revision = "0009_assignment_completed_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "contractors",
        sa.Column("telegram_chat_id", sa.BigInteger(), nullable=True),
    )
    op.create_unique_constraint(
        "uq_contractors_telegram_chat_id",
        "contractors",
        ["telegram_chat_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_contractors_telegram_chat_id", "contractors", type_="unique"
    )
    op.drop_column("contractors", "telegram_chat_id")
