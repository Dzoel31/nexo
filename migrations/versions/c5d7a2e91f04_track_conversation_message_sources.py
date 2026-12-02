"""Track Discord origins without changing existing conversation rows."""

import sqlalchemy as sa
from alembic import op

revision = "c5d7a2e91f04"
down_revision = "b2c4e91d7a60"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "messages", sa.Column("discord_message_id", sa.BigInteger(), nullable=True)
    )


def downgrade():
    op.drop_column("messages", "discord_message_id")
