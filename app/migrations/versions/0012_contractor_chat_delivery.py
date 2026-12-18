"""Один Telegram-чат может принимать предложения нескольких исполнителей."""

import sqlalchemy as sa
from alembic import op

revision = "0012_contractor_chat_delivery"
down_revision = "0011_request_telegram_chat"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Уникальность личных привязок из 0010 сохраняется при переименовании.
    op.alter_column("contractors", "telegram_chat_id", new_column_name="bound_telegram_chat_id")
    op.add_column("contractors", sa.Column("telegram_chat_id", sa.BigInteger(), nullable=True))
    op.execute("UPDATE contractors SET telegram_chat_id = bound_telegram_chat_id WHERE bound_telegram_chat_id IS NOT NULL")
    op.create_index("ix_contractors_telegram_chat_id", "contractors", ["telegram_chat_id"])


def downgrade() -> None:
    op.drop_index("ix_contractors_telegram_chat_id", table_name="contractors")
    op.drop_column("contractors", "telegram_chat_id")
    op.alter_column("contractors", "bound_telegram_chat_id", new_column_name="telegram_chat_id")
