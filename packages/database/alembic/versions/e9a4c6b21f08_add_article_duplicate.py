"""Add article_duplicate table to record suppressed duplicate article URLs.

Revision ID: e9a4c6b21f08
Revises: b5e2c7a91d34

Records URLs skipped by the scraper or suppressed by the clusterer because
they duplicate an earlier article from the same news provider. Keeping them
out of ``article`` prevents duplicates in stories, search, and summaries,
while storing the skipped URLs here lets subsequent scraper cycles ignore
them in a single indexed lookup instead of re-fetching and re-analyzing them
while they stay in the provider's RSS window.
"""

from alembic import op
import sqlalchemy as sa

revision = "e9a4c6b21f08"
down_revision = "b5e2c7a91d34"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("article_duplicate"):
        return
    op.create_table(
        "article_duplicate",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("canonical_article_id", sa.Integer(), nullable=False),
        sa.Column("news_provider_key", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("similarity", sa.Float(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["canonical_article_id"],
            ["article.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["news_provider_key"],
            ["news_provider.key"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("url", name="uq_article_duplicate_url"),
        sa.CheckConstraint(
            "reason IN ('canonical_url', 'title', 'content', 'embedding')",
            name="ck_article_duplicate_reason",
        ),
    )
    op.create_index(
        "ix_article_duplicate_canonical_article_id",
        "article_duplicate",
        ["canonical_article_id"],
    )
    op.create_index(
        "ix_article_duplicate_news_provider_key_created_at",
        "article_duplicate",
        ["news_provider_key", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_article_duplicate_news_provider_key_created_at",
        table_name="article_duplicate",
    )
    op.drop_index(
        "ix_article_duplicate_canonical_article_id",
        table_name="article_duplicate",
    )
    op.drop_table("article_duplicate")
