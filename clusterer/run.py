from datetime import datetime, timedelta, timezone
import logging

from database.dedup import DedupArticle, DedupIndex, Fingerprint, make_fingerprint
from database.schema import ArticleDuplicate, Story, StoryArticle, StorySummary
from database.unit_of_work import UnitOfWork, database_session

from .assign import LLM, SEED, NeighborIndex, decide
from .judge import same_happening, same_story
from .summary import (
    MODEL,
    PROMPT_VERSION,
    ArticleExcerpt,
    Brief,
    bullets_from_json,
    bullets_to_json,
    lead_article,
    refresh_brief,
)

WINDOW_DAYS = 3

logger = logging.getLogger(__name__)


def run() -> None:
    logger.info("clusterer running")
    with database_session() as uow:
        _assign_unassigned(uow)


def _assign_unassigned(uow: UnitOfWork) -> None:
    since = datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)
    unassigned = uow.stories.get_unassigned_since(since)
    if not unassigned:
        logger.info("No unassigned articles in the %d-day window", WINDOW_DAYS)
        return

    assigned = uow.stories.get_assigned_since(since)
    index = NeighborIndex()
    dedup = DedupIndex()
    story_fingerprints: dict[int, list[Fingerprint]] = {}
    story_ids = list({row.story_id for row in assigned})
    stories = uow.stories.get_by_ids(story_ids)
    for row in assigned:
        index.add(
            row.article_id,
            row.story_id,
            row.embedding,
            title=row.title,
            summary=row.summary,
            published_at=row.published_at,
            is_seed=row.method == SEED,
        )
        fp = dedup.add(
            DedupArticle(
                article_id=row.article_id,
                url=row.url,
                provider_key=row.news_provider_key,
                title=row.title,
                deck=row.deck,
                summary=row.summary,
                content=row.content,
                embedding=row.embedding,
                published_at=row.published_at,
            )
        )
        story_fingerprints.setdefault(row.story_id, []).append(fp)
    del assigned

    for story_id, stored in uow.stories.latest_summaries(story_ids).items():
        index.set_brief(
            story_id, stored.title, [bullet.text for bullet in bullets_from_json(stored.bullets)]
        )

    changed: set[int] = set()
    seeded = 0
    cosine = 0
    llm = 0
    duplicates = 0
    suppressed: list[ArticleDuplicate] = []
    for article in unassigned:
        fp = make_fingerprint(
            DedupArticle(
                article_id=article.id,
                url=article.url,
                provider_key=article.news_provider_key,
                title=article.title,
                deck=article.deck,
                summary=article.summary,
                content=article.content,
                embedding=article.embedding,
                published_at=article.published_at,
            )
        )
        dup_match = dedup.find_duplicate(fp)
        if dup_match is not None and dup_match.canonical_article_id is not None:
            logger.info(
                "Skipping duplicate article %s (%s, sim=%.3f) [%s] -> canonical %s",
                article.id,
                dup_match.reason,
                dup_match.similarity,
                article.news_provider_key,
                dup_match.canonical_article_id,
            )
            suppressed.append(
                ArticleDuplicate(
                    url=article.url,
                    canonical_article_id=dup_match.canonical_article_id,
                    news_provider_key=article.news_provider_key,
                    reason=dup_match.reason,
                    similarity=dup_match.similarity,
                )
            )
            duplicates += 1
            continue

        assignment = decide(
            article.embedding,
            index,
            title=article.title,
            summary=article.summary,
            published_at=article.published_at,
            judge=same_happening,
        )
        if assignment.story_id is None:
            story = Story(
                title=article.title,
                last_article_published_at=article.published_at,
            )
            uow.stories.create(story)
            uow.session.flush()
            stories[story.id] = story
            seeded += 1
        else:
            story = stories[assignment.story_id]
            if article.published_at > story.last_article_published_at:
                story.last_article_published_at = article.published_at
            if assignment.method == LLM:
                llm += 1
            else:
                cosine += 1
        uow.stories.add_membership(
            StoryArticle(
                story_id=story.id,
                article_id=article.id,
                method=assignment.method,
                similarity=assignment.similarity,
                story_similarity=assignment.story_similarity,
                nearest_article_id=assignment.nearest_article_id,
            )
        )
        index.add(
            article.id,
            story.id,
            article.embedding,
            title=article.title,
            summary=article.summary,
            published_at=article.published_at,
            is_seed=assignment.story_id is None,
        )
        dedup.add_fingerprint(fp)
        story_fingerprints.setdefault(story.id, []).append(fp)
        changed.add(story.id)
        _refresh_summary(uow, story, index)

    if suppressed:
        uow.articles.record_duplicates(suppressed)

    logger.info(
        "Assigned %d articles (%d seeded, %d cosine, %d llm, %d duplicates skipped)",
        seeded + cosine + llm,
        seeded,
        cosine,
        llm,
        duplicates,
    )
    _merge_duplicates(uow, index, stories, changed, story_fingerprints)


def _deduplicate_merged_members(
    uow: UnitOfWork,
    index: NeighborIndex,
    keep_story_id: int,
    drop_story_id: int,
    story_fingerprints: dict[int, list[Fingerprint]],
) -> None:
    """Remove any moved ``drop`` articles that duplicate a same-provider article in ``keep``."""
    keep_fps = story_fingerprints.setdefault(keep_story_id, [])
    drop_fps = story_fingerprints.pop(drop_story_id, [])
    if not drop_fps:
        return
    keep_index = DedupIndex()
    for fp in keep_fps:
        keep_index.add_fingerprint(fp)
    duplicate_ids: list[int] = []
    duplicate_rows: list[ArticleDuplicate] = []
    for moved in drop_fps:
        match = keep_index.find_duplicate(moved)
        if (
            match is not None
            and match.canonical_article_id is not None
            and moved.article_id is not None
        ):
            logger.info(
                "Removing duplicate article %s after merging story %s into %s (%s, sim=%.3f) -> canonical %s",
                moved.article_id,
                drop_story_id,
                keep_story_id,
                match.reason,
                match.similarity,
                match.canonical_article_id,
            )
            duplicate_ids.append(moved.article_id)
            duplicate_rows.append(
                ArticleDuplicate(
                    url=moved.url,
                    canonical_article_id=match.canonical_article_id,
                    news_provider_key=moved.provider_key,
                    reason=match.reason,
                    similarity=match.similarity,
                )
            )
            continue
        keep_index.add_fingerprint(moved)
        keep_fps.append(moved)

    if duplicate_ids:
        uow.stories.remove_memberships(duplicate_ids)
        uow.articles.record_duplicates(duplicate_rows)
        index.remove(set(duplicate_ids))


def _merge_duplicates(
    uow: UnitOfWork,
    index: NeighborIndex,
    stories: dict[int, Story],
    changed: set[int],
    story_fingerprints: dict[int, list[Fingerprint]] | None = None,
) -> None:
    """Merge stories that cover the same event, e.g. after two seeds grew side by side.

    Only pairs touched this run are judged, so a rejected pair is not asked
    again every run unless one of the stories grows.
    """
    merged: set[int] = set()
    for pair in index.merge_candidates(changed):
        if pair.keep_story_id in merged or pair.drop_story_id in merged:
            continue
        try:
            same = same_story(
                index.story_context(pair.keep_story_id), index.story_context(pair.drop_story_id)
            )
        except Exception:
            logger.warning("Story merge judge failed", exc_info=True)
            continue
        if not same:
            continue
        keep = stories[pair.keep_story_id]
        drop = stories[pair.drop_story_id]
        uow.stories.merge(drop, keep)
        index.move(drop.id, keep.id)
        if story_fingerprints is not None:
            _deduplicate_merged_members(uow, index, keep.id, drop.id, story_fingerprints)
        merged.add(drop.id)
        logger.info(
            "Merged story %s into %s (centroid cosine %.3f)", drop.id, keep.id, pair.similarity
        )
        _refresh_summary(uow, keep, index, force=True)


def _refresh_summary(
    uow: UnitOfWork, story: Story, index: NeighborIndex, *, force: bool = False
) -> None:
    uow.session.flush()
    excerpts = [
        ArticleExcerpt(
            article_id=row.article_id,
            title=row.title,
            deck=row.deck,
            summary=row.summary,
            published_at=row.published_at,
        )
        for row in uow.stories.member_texts(story.id)
    ]
    stored = uow.stories.latest_summary(story.id)
    previous = (
        Brief(
            title=stored.title,
            bullets=bullets_from_json(stored.bullets),
            lead_article_id=stored.lead_article_id,
        )
        if stored is not None
        else None
    )
    brief = refresh_brief(excerpts, previous, force=force)
    if brief is None:
        lead = lead_article(excerpts)
        if previous is None and lead is not None:
            story.title = lead.title
        return
    uow.stories.add_summary(
        StorySummary(
            story_id=story.id,
            title=brief.title,
            bullets=bullets_to_json(brief.bullets),
            lead_article_id=brief.lead_article_id,
            model=MODEL,
            prompt_version=PROMPT_VERSION,
        )
    )
    story.title = brief.title
    index.set_brief(story.id, brief.title, [bullet.text for bullet in brief.bullets])
    logger.info("Story %s summary: %s (%d bullets)", story.id, brief.title, len(brief.bullets))
