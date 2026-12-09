"""PostgreSQL checks for scripts.map_clanek_stories; opt in with RANKING_TEST_DATABASE_URL.

Same disposable database the ranking integration tests use (CI provides one).
Each test creates and drops its own schema and never reads DATABASE_URL.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from database.schema import Base
from scripts.map_clanek_stories import ClanekKeys, run

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=20)


@pytest.fixture
def engine():
    url = os.getenv("RANKING_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RANKING_TEST_DATABASE_URL to a disposable PostgreSQL database")
    name = f"clanek_map_test_{uuid.uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{name}"'))
        # Article's search index needs pgvector's halfvec, which lives in public.
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={name},public"})
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def sessions(engine):
    @contextmanager
    def factory():
        with Session(engine) as session:
            yield session
            session.commit()

    return factory


class Seed:
    """Raw inserts: the ORM models fill timestamps app-side, the schema has no defaults."""

    def __init__(self, engine):
        self.engine = engine
        self.next_article = 0
        with engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO news_provider (key, name, url, rank) VALUES ('p', 'P', 'https://p.si', 1)"
                )
            )
            c.execute(
                text(
                    "INSERT INTO cluster_run (id, algo_version, is_production, created_at) "
                    "VALUES (1, 'test', true, :t)"
                ),
                {"t": OLD},
            )

    def article(self, published_at=OLD, categories=("politika",)) -> int:
        self.next_article += 1
        with self.engine.begin() as c:
            return c.execute(
                text(
                    "INSERT INTO article (url, title, published_at, embedding, news_provider_key, categories) "
                    "VALUES (:url, 't', :at, '{0}', 'p', :cats) RETURNING id"
                ),
                {
                    "url": f"https://p.si/{self.next_article}",
                    "at": published_at,
                    "cats": list(categories),
                },
            ).scalar_one()

    def cluster(self, cluster_id: int, article_ids: list[int], slug: str | None = None) -> int:
        with self.engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO cluster_v2 (id, title, slug, run_id, created_at) "
                    "VALUES (:id, 't', :slug, 1, :t)"
                ),
                {"id": cluster_id, "slug": slug or f"cluster-{cluster_id}", "t": OLD},
            )
            for article_id in article_ids:
                c.execute(
                    text(
                        "INSERT INTO article_cluster (article_id, cluster_id, run_id) VALUES (:a, :c, 1)"
                    ),
                    {"a": article_id, "c": cluster_id},
                )
        return cluster_id

    def story(self, story_id: int, article_ids: list[int]) -> int:
        with self.engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO story (id, title, last_article_published_at, created_at) "
                    "VALUES (:id, 't', :t, :t)"
                ),
                {"id": story_id, "t": OLD},
            )
            for article_id in article_ids:
                c.execute(
                    text(
                        "INSERT INTO story_article (story_id, article_id, method, assigned_at) "
                        "VALUES (:s, :a, 'cosine', :t)"
                    ),
                    {"s": story_id, "a": article_id, "t": OLD},
                )
        return story_id


def mapped(engine) -> dict[int, dict]:
    with engine.connect() as c:
        rows = c.execute(text("SELECT * FROM clanek_story_map ORDER BY cluster_id")).mappings()
        return {row["cluster_id"]: dict(row) for row in rows}


def map_all(engine, **overrides):
    options = dict(keys=None, batch_size=2, limit=None, settle_days=3, dry_run=False, now=NOW)
    options.update(overrides)
    return run(sessions(engine), **options)


def test_resolutions_majority_tie_break_and_category(engine):
    seed = Seed(engine)
    a = [seed.article() for _ in range(3)]
    seed.story(100, a)
    seed.cluster(1, a)  # all three in one story

    b1, b2, b3 = (seed.article(OLD - timedelta(hours=h)) for h in (3, 2, 1))
    seed.story(200, [b1, b2])
    seed.story(201, [b3])
    seed.cluster(2, [b1, b2, b3])  # 2 vs 1: story 200

    # 1 vs 1: the story with the newer article wins.
    c_old, c_new = seed.article(OLD - timedelta(hours=5)), seed.article(OLD - timedelta(hours=1))
    seed.story(300, [c_old])
    seed.story(301, [c_new])
    seed.cluster(3, [c_old, c_new])

    # No story; own category is the first valid key of the newest article.
    d_old = seed.article(OLD - timedelta(days=1), categories=("sport",))
    d_new = seed.article(OLD, categories=("Neznano", "KULTURA", "sport"))
    seed.cluster(4, [d_old, d_new])

    seed.cluster(5, [])  # empty cluster

    summary = map_all(engine)
    rows = mapped(engine)

    assert rows[1]["resolution"] == "one_story" and rows[1]["story_id"] == 100
    assert (rows[1]["cluster_article_count"], rows[1]["mapped_article_count"]) == (3, 3)
    assert rows[2]["resolution"] == "majority" and rows[2]["story_id"] == 200
    assert (rows[2]["story_count"], rows[2]["top_story_article_count"]) == (2, 2)
    assert rows[3]["story_id"] == 301
    assert rows[4]["resolution"] == "no_story" and rows[4]["story_id"] is None
    assert rows[4]["category"] == "kultura"
    assert rows[5]["resolution"] == "no_story" and rows[5]["cluster_article_count"] == 0
    assert rows[1]["slug"] == "cluster-1"
    assert summary.resolutions == {"one_story": 1, "majority": 2, "no_story": 2}
    assert summary.written == 5


def test_skips_clusters_whose_articles_are_too_recent(engine):
    seed = Seed(engine)
    settled = seed.cluster(1, [seed.article(NOW - timedelta(days=4))])
    seed.cluster(2, [seed.article(NOW - timedelta(days=1))])

    summary = map_all(engine)
    assert set(mapped(engine)) == {settled}
    assert summary.unsettled == 1


def test_rerun_only_rewrites_changed_rows(engine):
    seed = Seed(engine)
    a1, a2 = seed.article(), seed.article()
    seed.cluster(1, [a1])
    seed.cluster(2, [a2])
    map_all(engine)
    before = mapped(engine)

    seed.story(500, [a2])  # cluster 2 gains a story
    summary = map_all(engine)
    after = mapped(engine)

    assert (summary.written, summary.unchanged) == (1, 1)
    assert after[1] == before[1]  # decided_at untouched
    assert after[2]["story_id"] == 500 and after[2]["resolution"] == "one_story"


def test_dry_run_writes_nothing(engine):
    seed = Seed(engine)
    seed.cluster(1, [seed.article()])
    summary = map_all(engine, dry_run=True)
    assert summary.resolutions["no_story"] == 1
    assert mapped(engine) == {}


def test_keys_and_limit(engine):
    seed = Seed(engine)
    for cluster_id in (1, 2, 3, 4):
        seed.cluster(cluster_id, [seed.article()], slug=f"slug-{cluster_id}")

    # Cluster 2 by id and by slug: two keys, both found.
    summary = map_all(
        engine,
        keys=ClanekKeys(ids=frozenset({2}), slugs=frozenset({"slug-2", "slug-4", "gone"})),
    )
    assert set(mapped(engine)) == {2, 4}
    assert summary.keys_not_found == 1

    map_all(engine, limit=1)
    assert set(mapped(engine)) == {1, 2, 4}
