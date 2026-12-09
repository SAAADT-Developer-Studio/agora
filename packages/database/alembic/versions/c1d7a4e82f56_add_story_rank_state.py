"""Store per-story scoring inputs so unchanged stories can skip a full rescore.

Revision ID: c1d7a4e82f56
Revises: 4e18b1c9276a

Adds ranking_run.full_rescore and the story_rank_state table. full_rescore is
a non-null constant default, so PostgreSQL 11+ stores it in the catalog and
does not rewrite ranking_run. story_rank_state is new and empty. Existing
story_rank rows are left as they are.

lock_timeout is the Alembic env default (30s, ALEMBIC_LOCK_TIMEOUT). These
statements only need a brief lock. statement_timeout stays unset. Downgrade
drops only the objects this revision adds.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c1d7a4e82f56"
down_revision = "4e18b1c9276a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ranking_run",
        sa.Column(
            "full_rescore",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_table(
        "story_rank_state",
        sa.Column("story_id", sa.Integer(), nullable=False),
        sa.Column("scored_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("input_fingerprint", sa.String(), nullable=False),
        sa.Column("config_fingerprint", sa.String(), nullable=False),
        sa.Column("algorithm_stamp", sa.String(), nullable=False),
        sa.Column("components", postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["story_id"], ["story.id"],
            name="story_rank_state_story_id_fkey", ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("story_id", name="story_rank_state_pkey"),
    )


def downgrade() -> None:
    op.drop_table("story_rank_state")
    op.drop_column("ranking_run", "full_rescore")
