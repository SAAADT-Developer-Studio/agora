"""Clusterer reads page through article bodies instead of materializing the window."""

from datetime import datetime, timezone
import os

os.environ.setdefault("DATABASE_URL", "postgresql://test.invalid/example")

from database.repositories import STREAM_BATCH, ArticleRepository, StoryRepository

SINCE = datetime(2026, 12, 14, tzinfo=timezone.utc)
T0 = datetime(2026, 12, 15, 8, tzinfo=timezone.utc)
T1 = datetime(2026, 12, 15, 9, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def tuples(self):
        return self

    def all(self):
        return self._rows


class FakeSession:
    def __init__(self, pages):
        self.pages = [list(page) for page in pages]
        self.statements = []

    def execute(self, stmt):
        self.statements.append(stmt)
        rows = self.pages.pop(0) if self.pages else []
        return _Result(rows)


def _keys(stmt) -> list[str]:
    return [column.key for column in stmt.selected_columns]


def test_stream_batch_is_bounded():
    assert STREAM_BATCH <= 200


def test_assigned_clustering_pages_without_bodies():
    session = FakeSession(
        pages=[
            [
                (1, 10, [1.0, 0.0], "first", None, T0, "seed"),
                (2, 10, [0.0, 1.0], "second", "sum", T1, "cosine"),
            ],
            [(3, 11, [1.0, 0.0], "third", None, T2, "seed")],
        ]
    )
    rows = list(
        StoryRepository(session).iter_assigned_for_clustering(SINCE, batch_size=2)
    )

    assert [row.article_id for row in rows] == [1, 2, 3]
    assert all(row.content is None for row in rows)
    assert len(session.statements) == 2
    assert "content" not in _keys(session.statements[0])
    assert "embedding" in _keys(session.statements[0])
    assert len(session.statements[1]._where_criteria) > len(session.statements[0]._where_criteria)


def test_assigned_dedup_selects_bodies_for_one_provider_and_stops_on_a_short_page():
    session = FakeSession(
        pages=[
            [
                (
                    1,
                    10,
                    [1.0, 0.0],
                    "title",
                    "sum",
                    T0,
                    "seed",
                    "https://24ur.com/a",
                    "24ur",
                    None,
                    "body",
                )
            ]
        ]
    )
    rows = list(
        StoryRepository(session).iter_assigned_for_dedup(SINCE, "24ur", batch_size=2)
    )

    assert len(session.statements) == 1
    assert rows[0].content == "body"
    assert rows[0].news_provider_key == "24ur"
    assert "content" in _keys(session.statements[0])
    compiled = str(session.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "24ur" in compiled


def test_unassigned_clustering_omits_bodies_and_dedup_includes_them():
    clustering_session = FakeSession(pages=[[]])
    list(StoryRepository(clustering_session).iter_unassigned_for_clustering(SINCE, batch_size=5))
    assert "content" not in _keys(clustering_session.statements[0])

    dedup_session = FakeSession(
        pages=[
            [
                (
                    7,
                    "https://rtv.si/a",
                    "rtv",
                    "title",
                    None,
                    "sum",
                    [1.0, 0.0],
                    T0,
                    "full body",
                )
            ]
        ]
    )
    rows = list(
        StoryRepository(dedup_session).iter_unassigned_for_dedup(SINCE, "rtv", batch_size=5)
    )
    assert rows[0].content == "full body"
    assert "content" in _keys(dedup_session.statements[0])
    compiled = str(dedup_session.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "rtv" in compiled


def test_recent_dedup_rows_are_paged():
    session = FakeSession(
        pages=[
            [
                (1, "https://a/1", "24ur", "t", None, None, "c1", [1.0], T0),
                (2, "https://a/2", "24ur", "t", None, None, "c2", [1.0], T1),
            ],
            [(3, "https://a/3", "24ur", "t", None, None, "c3", [1.0], T2)],
        ]
    )
    rows = list(
        ArticleRepository(session).get_recent_for_dedup(
            SINCE, provider_keys=["24ur"], batch_size=2
        )
    )

    assert [row.id for row in rows] == [1, 2, 3]
    assert rows[0].content == "c1"
    assert len(session.statements) == 2
    assert "content" in _keys(session.statements[0])
