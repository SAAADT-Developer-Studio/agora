from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("DATABASE_URL", "postgresql://test.invalid/example")

from clusterer import run as run_module
from clusterer.assign import COSINE, SEED, NeighborIndex
from database.dedup import REASON_CONTENT, REASON_TITLE, DedupArticle, make_fingerprint
from database.repositories import AssignedArticle
from database.schema import Story

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def _body(prefix: str, words: int = 100) -> str:
    return " ".join(f"{prefix}w{i}" for i in range(words))


def test_neighbor_index_remove_recomputes_centroid_and_drops_empty_story() -> None:
    index = NeighborIndex()
    index.add(article_id=1, story_id=10, embedding=[1.0, 0.0], title="keep")
    index.add(article_id=2, story_id=10, embedding=[0.0, 1.0], title="drop")
    index.add(article_id=3, story_id=20, embedding=[0.0, 1.0], title="only")
    index.set_brief(20, "Story 20", ["bullet"])

    index.remove({2, 3})

    assert index.size(10) == 1
    assert index.size(20) == 0
    assert index.story_context(20).headline is None
    candidates = index.candidates([1.0, 0.0])
    assert len(candidates) == 1
    assert candidates[0].story_id == 10
    assert candidates[0].story_similarity == 1.0


def test_assign_unassigned_skips_same_provider_duplicates_and_keeps_others(monkeypatch) -> None:
    shared_body = _body("vlada", 120)
    story = Story(title="Vlada potrdila zakon o zdravstvu", last_article_published_at=NOW)
    story.id = 10

    assigned = [
        AssignedArticle(
            article_id=1,
            story_id=10,
            embedding=[1.0, 0.0],
            title="Vlada potrdila zakon o zdravstvu",
            summary="Vlada je potrdila zakon.",
            published_at=NOW,
            method=SEED,
            url="https://24ur.com/orig",
            news_provider_key="24ur",
            deck=None,
            content=shared_body,
        )
    ]
    unassigned = [
        # Same provider literal/near duplicate -> must be skipped & recorded!
        SimpleNamespace(
            id=2,
            url="https://24ur.com/repost",
            news_provider_key="24ur",
            title="Vlada potrdila zakon o zdravstvu (dopolnjeno)",
            deck=None,
            summary="Vlada je potrdila zakon.",
            content=shared_body,
            embedding=[1.0, 0.0],
            published_at=NOW + timedelta(minutes=15),
        ),
        # Different provider covering the same wire -> must join story 10!
        SimpleNamespace(
            id=3,
            url="https://rtvslo.si/wire",
            news_provider_key="rtv",
            title="Vlada potrdila zakon o zdravstvu",
            deck=None,
            summary="Vlada je potrdila zakon.",
            content=shared_body,
            embedding=[1.0, 0.0],
            published_at=NOW + timedelta(minutes=20),
        ),
        # Duplicate of article 3 from rtv within the same unassigned batch -> must be skipped!
        SimpleNamespace(
            id=4,
            url="https://rtvslo.si/wire-dup",
            news_provider_key="rtv",
            title="FOTO: Vlada potrdila zakon o zdravstvu",
            deck=None,
            summary="Vlada je potrdila zakon.",
            content=shared_body,
            embedding=[1.0, 0.0],
            published_at=NOW + timedelta(minutes=25),
        ),
    ]

    uow = Mock()
    uow.stories.get_assigned_since.return_value = assigned
    uow.stories.get_unassigned_since.return_value = unassigned
    uow.stories.get_by_ids.return_value = {10: story}
    uow.stories.latest_summaries.return_value = {}

    monkeypatch.setattr(run_module, "_refresh_summary", Mock())
    monkeypatch.setattr(run_module, "_merge_duplicates", Mock())

    run_module._assign_unassigned(uow)

    # Only article 3 (rtv) should be added as a StoryArticle membership.
    assert uow.stories.add_membership.call_count == 1
    membership = uow.stories.add_membership.call_args.args[0]
    assert membership.article_id == 3
    assert membership.story_id == 10
    assert membership.method == COSINE

    # Articles 2 and 4 must be recorded in article_duplicate.
    uow.articles.record_duplicates.assert_called_once()
    recorded = uow.articles.record_duplicates.call_args.args[0]
    assert [(dup.url, dup.canonical_article_id, dup.reason) for dup in recorded] == [
        ("https://24ur.com/repost", 1, REASON_CONTENT),
        ("https://rtvslo.si/wire-dup", 3, REASON_CONTENT),
    ]


def test_merge_duplicates_removes_same_provider_duplicate_articles(monkeypatch) -> None:
    keep = Story(title="Keep story", last_article_published_at=NOW)
    keep.id = 10
    drop = Story(title="Drop story", last_article_published_at=NOW + timedelta(minutes=10))
    drop.id = 20

    index = NeighborIndex()
    index.add(article_id=1, story_id=10, embedding=[1.0, 0.0], title="Vlada sprejela proračun za leto")
    index.add(article_id=2, story_id=10, embedding=[1.0, 0.0], title="Drugi medij")
    index.add(article_id=3, story_id=20, embedding=[1.0, 0.0], title="Vlada sprejela proračun za leto (VIDEO)")
    index.add(article_id=4, story_id=20, embedding=[1.0, 0.0], title="Tretji medij o proračunu")

    story_fingerprints = {
        10: [
            make_fingerprint(
                DedupArticle(
                    article_id=1,
                    url="https://24ur.com/a",
                    provider_key="24ur",
                    title="Vlada sprejela proračun za leto",
                    embedding=[1.0, 0.0],
                )
            ),
            make_fingerprint(
                DedupArticle(
                    article_id=2,
                    url="https://delo.si/a",
                    provider_key="delo",
                    title="Drugi medij o proračunu",
                    embedding=[1.0, 0.0],
                )
            ),
        ],
        20: [
            # Duplicate of article 1 from 24ur!
            make_fingerprint(
                DedupArticle(
                    article_id=3,
                    url="https://24ur.com/a-video",
                    provider_key="24ur",
                    title="Vlada sprejela proračun za leto (VIDEO)",
                    embedding=[1.0, 0.0],
                )
            ),
            # Distinct provider -> must survive merge!
            make_fingerprint(
                DedupArticle(
                    article_id=4,
                    url="https://siol.net/a",
                    provider_key="siol",
                    title="Tretji medij o proračunu",
                    embedding=[1.0, 0.0],
                )
            ),
        ],
    }

    uow = Mock()
    monkeypatch.setattr(run_module, "same_story", lambda *_: True)
    monkeypatch.setattr(run_module, "_refresh_summary", Mock())

    run_module._merge_duplicates(
        uow, index, {10: keep, 20: drop}, changed={20}, story_fingerprints=story_fingerprints
    )

    uow.stories.merge.assert_called_once_with(drop, keep)
    uow.stories.remove_memberships.assert_called_once_with([3])
    uow.articles.record_duplicates.assert_called_once()
    [recorded] = uow.articles.record_duplicates.call_args.args[0]
    assert recorded.url == "https://24ur.com/a-video"
    assert recorded.canonical_article_id == 1
    assert recorded.reason == REASON_TITLE
    assert index.size(10) == 3
    assert index.size(20) == 0


def test_assign_unassigned_returns_early_without_loading_assigned_when_idle() -> None:
    uow = Mock()
    uow.stories.get_unassigned_since.return_value = []

    run_module._assign_unassigned(uow)

    uow.stories.get_assigned_since.assert_not_called()
    uow.stories.get_by_ids.assert_not_called()
