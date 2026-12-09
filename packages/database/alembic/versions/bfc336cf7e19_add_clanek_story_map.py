"""Add clanek_story_map: where each legacy cluster_v2 page should redirect.

Revision ID: bfc336cf7e19
Revises: e4b7c2a81d06

The old clustering is frozen (LEGACY_CLUSTERING_ENABLED), so the set of
cluster_v2 rows, and of /<category>/clanek/<slug> URLs, is final. One row per
cluster records the story holding most of its articles, or no story and the
cluster's own category. scripts.map_clanek_stories fills it; the web app
reads it. cluster_id carries no foreign key so a later cluster_v2 purge keeps
the decisions. Empty table on upgrade; downgrade drops it.

lock_timeout is the Alembic env default (30s, ALEMBIC_LOCK_TIMEOUT). The only
lock taken on an existing table is the FK's SHARE ROW EXCLUSIVE on story,
which blocks story writes for the moment it takes to add a constraint to an
empty table.
"""

from alembic import op
import sqlalchemy as sa

revision = "bfc336cf7e19"
down_revision = "e4b7c2a81d06"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "clanek_story_map",
        sa.Column("cluster_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("slug", sa.String(), nullable=True),
        sa.Column("story_id", sa.Integer(), nullable=True),
        sa.Column("resolution", sa.String(), nullable=False),
        sa.Column("cluster_article_count", sa.Integer(), nullable=False),
        sa.Column("mapped_article_count", sa.Integer(), nullable=False),
        sa.Column("story_count", sa.Integer(), nullable=False),
        sa.Column("top_story_article_count", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(), nullable=True),
        sa.Column("newest_article_published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "decided_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "resolution IN ('one_story', 'majority', 'no_story')",
            name="ck_clanek_story_map_resolution",
        ),
        sa.ForeignKeyConstraint(["story_id"], ["story.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("cluster_id"),
        sa.UniqueConstraint("slug", name="uq_clanek_story_map_slug"),
    )
    op.create_index("ix_clanek_story_map_story_id", "clanek_story_map", ["story_id"])


def downgrade() -> None:
    op.drop_index("ix_clanek_story_map_story_id", table_name="clanek_story_map")
    op.drop_table("clanek_story_map")
