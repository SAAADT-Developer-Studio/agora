"""Store Utrinki likes by story and anonymous reader.

Revision ID: 4e18b1c9276a
Revises: a7d3e9c52f18
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "4e18b1c9276a"
down_revision = "a7d3e9c52f18"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "story_like",
        sa.Column("story_id", sa.Integer(), nullable=False),
        sa.Column("reader_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["story_id"], ["story.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("story_id", "reader_id"),
    )


def downgrade() -> None:
    op.drop_table("story_like")
