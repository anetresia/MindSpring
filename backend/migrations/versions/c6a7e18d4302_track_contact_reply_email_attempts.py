"""Track delivery attempts for contact reply revisions."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "c6a7e18d4302"
down_revision = "bd8c38bbaeb4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "contact_messages",
        sa.Column(
            "reply_revision",
            mysql.INTEGER(unsigned=True),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_table(
        "contact_reply_email_attempts",
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True),
        sa.Column("contact_message_id", sa.Integer, nullable=False),
        sa.Column("reply_revision", mysql.INTEGER(unsigned=True), nullable=False),
        sa.Column("attempt_number", sa.Integer, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("expires_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("finished_at", mysql.DATETIME(fsp=6)),
        sa.Column("smtp_accepted_at", mysql.DATETIME(fsp=6)),
        sa.Column("retry_available_at", mysql.DATETIME(fsp=6)),
        sa.Column("failure_code", sa.String(32)),
        sa.Column("requested_by_admin_id", sa.Integer, nullable=False),
        sa.Column("idempotency_key", mysql.CHAR(36)),
        sa.ForeignKeyConstraint(
            ["contact_message_id"], ["contact_messages.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("contact_message_id", "reply_revision", "attempt_number"),
        sa.UniqueConstraint("contact_message_id", "reply_revision", "idempotency_key"),
        mysql_engine="InnoDB",
    )
    op.create_index(
        "ix_contact_reply_email_attempts_contact_started",
        "contact_reply_email_attempts",
        ["contact_message_id", "started_at"],
    )


def downgrade():
    op.drop_table("contact_reply_email_attempts")
    op.drop_column("contact_messages", "reply_revision")
