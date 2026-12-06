"""Index articles for the web app's hybrid search (/iskanje).

Revision ID: b5e2c7a91d34
Revises: c1d7a4e82f56

Expression indexes only, no new columns. The web app's queries repeat these
exact expressions (agora-web-app app/lib/services/search.ts); change both
together or the planner falls back to scanning every article.

- ix_article_search_tsv_folded: GIN full-text over title + summary, 'simple'
  config, with č/š/ž/ć/đ folded to c/s/z/c/d so "jansa" finds "Janša"
  (translate() is immutable; unaccent is not). Postgres has no Slovenian
  stemmer; the app prefix-matches word stems.
- ix_article_embedding_hnsw: HNSW cosine over the embedding as halfvec.

Both are partial on articles since stories started (2026-09): search only
returns story members. Whole-table, a common word matched ~150k rows (80s),
and the HNSW build outgrew the host's shared memory.

CREATE INDEX CONCURRENTLY cannot run inside Alembic's transaction. A failed
concurrent build leaves an invalid index: drop it by hand and re-run.
"""

from alembic import op

revision = "b5e2c7a91d34"
down_revision = "c1d7a4e82f56"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_article_search_tsv_folded ON article "
            "USING gin (to_tsvector('simple'::regconfig, translate(title::text || ' ' || coalesce(summary, '')::text, "
            "'čšžćđČŠŽĆĐ', 'cszcdCSZCD'))) "
            "WHERE published_at >= '2026-09-01'"
        )
        # Serial build: a parallel HNSW build allocates its graph in /dev/shm.
        op.execute("SET max_parallel_maintenance_workers = 0")
        op.execute("SET maintenance_work_mem = '256MB'")
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_article_embedding_hnsw ON article "
            "USING hnsw ((embedding::halfvec(768)) halfvec_cosine_ops) "
            # A wrong-length embedding would make the scraper's insert fail.
            "WHERE published_at >= '2026-09-01' AND array_length(embedding, 1) = 768"
        )
        op.execute("RESET maintenance_work_mem")
        op.execute("RESET max_parallel_maintenance_workers")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_article_embedding_hnsw")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_article_search_tsv_folded")
