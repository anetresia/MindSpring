"""Add durable daily learning reminder email state."""

from alembic import op
import sqlalchemy as sa


revision = "34e31d0084c2"
down_revision = "ea92c4a761df"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "learning_reminder_emails",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("learning_session_id", sa.Integer, nullable=False),
        sa.Column("threshold", sa.Integer, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("available_at", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False),
        sa.Column("claimed_at", sa.DateTime),
        sa.Column("provider_message_id", sa.String(255)),
        sa.ForeignKeyConstraint(
            ["learning_session_id"], ["learning_sessions.session_id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("learning_session_id", "threshold", name="uq_learning_reminder_threshold"),
        mysql_engine="InnoDB",
    )
    op.create_index(
        "ix_learning_reminder_pending", "learning_reminder_emails", ["status", "available_at"]
    )


def downgrade():
    op.drop_table("learning_reminder_emails")
