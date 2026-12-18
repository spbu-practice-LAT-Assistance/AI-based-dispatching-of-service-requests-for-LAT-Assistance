import sqlalchemy as sa
from alembic import op

revision = "0011_request_telegram_chat"
down_revision = "0010_contractor_telegram_chat"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("service_requests", sa.Column("telegram_chat_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("service_requests", "telegram_chat_id")
