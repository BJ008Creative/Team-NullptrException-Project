"""Add independent, user-owned chat threads alongside existing conversations."""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("chat_threads",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("title", sa.String(100), nullable=False),
        sa.Column("messages", sa.JSON(), nullable=False),
        sa.Column("pending", sa.JSON()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_chat_threads_owner_id", "chat_threads", ["owner_id"])


def downgrade():
    op.drop_table("chat_threads")
