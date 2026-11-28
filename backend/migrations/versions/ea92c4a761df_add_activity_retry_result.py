"""Store the committed premium activity response for exact retries."""

from alembic import op
import sqlalchemy as sa

revision = "ea92c4a761df"
down_revision = "c6a7e18d4302"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "mysql":
        op.execute(
            "ALTER TABLE video_history ADD COLUMN activity_request_hash VARCHAR(64) NULL, "
            "ADD COLUMN activity_result JSON NULL"
        )
        return
    with op.batch_alter_table("video_history") as batch:
        batch.add_column(sa.Column("activity_request_hash", sa.String(64), nullable=True))
        batch.add_column(sa.Column("activity_result", sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    if op.get_context().dialect.name == "mysql":
        op.execute(
            "ALTER TABLE video_history DROP COLUMN activity_result, "
            "DROP COLUMN activity_request_hash"
        )
        return
    with op.batch_alter_table("video_history") as batch:
        batch.drop_column("activity_result")
        batch.drop_column("activity_request_hash")
