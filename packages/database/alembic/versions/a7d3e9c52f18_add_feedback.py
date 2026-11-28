"""Add feedback: messages readers send through the form on /kontakt.

Revision ID: a7d3e9c52f18
Revises: bfc336cf7e19

Replaces the Feedback Fish widget. The web app inserts one row per message;
nothing else reads or writes it. New table only, no foreign keys, so the
migration takes no lock on an existing table. Downgrade drops it.

The dev database got this table by hand while it was behind on other
revisions, so upgrade skips the create when the table already exists.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "a7d3e9c52f18"
down_revision = "bfc336cf7e19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("feedback"):
        return
    op.create_table(
        "feedback",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("email", sa.String(), nullable=True),
        sa.Column("page_path", sa.String(), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("user_agent", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('idea', 'issue', 'rating', 'other')",
            name="ck_feedback_kind",
        ),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("feedback")
