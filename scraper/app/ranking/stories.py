"""Load the stories an observation ranking run scores.

The feed does not read the result. This module only selects stories. It does
not update story, story_article, or any cluster table.

The page query leaves article content and embeddings unloaded. Those columns
are read only for stories that need a full score.
"""

from copy import deepcopy
from datetime import datetime
from typing import Sequence

from sqlalchemy import String, cast, exists, func, literal_column, select
from sqlalchemy.orm import load_only, selectinload
from sqlalchemy.orm.attributes import set_committed_value

from database.schema import Article, NewsProvider, Story, StoryArticle, StoryLike, StoryRank, StoryRankState
from app.ranking.incremental import StoredScore


def story_ranking_statement(
    *, since: datetime, after_id: int = 0, limit: int, ranking_run_id: int | None = None,
):
    """One page of stories whose latest article is inside the observation window.

    Scope matches the stories /novo keeps in view, plus the rows ranking can
    actually score:

    - ``last_article_published_at >= since`` (the caller passes 14 days).
      That column is not the page cursor. The clusterer updates it on the
      same clock as this job, and a cursor on it selects a story again after
      the timestamp moves forward.
    - pages advance by ``story.id``. Ids do not move, so a committed page is
      not loaded again. The plan is a ``story_pkey`` walk with the time
      predicate as a filter.
    - ``merged_into_story_id IS NULL``. Merged stories are redirects.
    - at least one ``story_article`` row. An empty story has nothing to score.
    - when ``ranking_run_id`` is set, stories that already have a ``story_rank``
      for that run are left out.

    The story path does not read ``cluster_v2`` and does not use the cluster
    expiry index.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    filters = [
        Story.last_article_published_at >= since,
        Story.merged_into_story_id.is_(None),
        Story.id > after_id,
        exists(select(StoryArticle.id).where(StoryArticle.story_id == Story.id)),
    ]
    if ranking_run_id is not None:
        filters.append(~exists(
            select(StoryRank.story_id).where(
                StoryRank.ranking_run_id == ranking_run_id,
                StoryRank.story_id == Story.id,
            )
        ))
    return (
        select(Story)
        .where(*filters)
        .order_by(Story.id)
        .limit(limit)
        .options(
            load_only(Story.id, Story.last_article_published_at, Story.merged_into_story_id),
            selectinload(Story.memberships)
            .selectinload(StoryArticle.article)
            .load_only(
                Article.id, Article.title, Article.published_at, Article.first_seen_at,
                Article.summary, Article.categories, Article.llm_rank,
                Article.news_provider_key,
            )
            .selectinload(Article.news_provider)
            .load_only(NewsProvider.key, NewsProvider.rank),
        )
    )


def load_story_batch(
    session, *, since: datetime, after_id: int = 0, limit: int = 100,
    ranking_run_id: int | None = None,
) -> Sequence[Story]:
    """Load one page. Member bodies and embeddings stay unloaded."""
    return session.scalars(
        story_ranking_statement(
            since=since, after_id=after_id, limit=limit, ranking_run_id=ranking_run_id,
        )
    ).all()


def load_body_revisions(session, article_ids: Sequence[int]) -> dict[int, str]:
    """Row versions for content and embedding, without reading either column.

    ``xmin`` changes when those columns are updated. The ranking worker uses it
    as the body digest so an unchanged story never loads the text or the vector.
    """
    if not article_ids:
        return {}
    result = session.execute(
        select(Article.id, cast(literal_column("article.xmin"), String))
        .where(Article.id.in_(list(article_ids)))
    )
    rows = getattr(result, "all", None)
    if rows is None:
        return {}
    return {int(row[0]): str(row[1]) for row in rows() if row[1] is not None}


def load_like_counts(session, story_ids: Sequence[int]) -> dict[int, int]:
    """Active likes per story. Stories with none are absent and count as zero."""
    if not story_ids:
        return {}
    result = session.execute(
        select(StoryLike.story_id, func.count())
        .where(StoryLike.story_id.in_(list(story_ids)))
        .group_by(StoryLike.story_id)
    )
    rows = getattr(result, "all", None)
    if rows is None:
        return {}
    return {int(row[0]): int(row[1]) for row in rows()}


def load_stored_scores(session, story_ids: Sequence[int]) -> dict[int, StoredScore]:
    """Last incremental state for the page. Missing rows have not been scored yet."""
    scalars = getattr(session, "scalars", None)
    if scalars is None or not story_ids:
        return {}
    rows = scalars(
        select(StoryRankState).where(StoryRankState.story_id.in_(list(story_ids)))
    ).all()
    # Drop the instances so the later upsert is the only write. A flush of the
    # loaded row would put the previous scored_at back over that upsert.
    expunge = getattr(session, "expunge", None)
    stored = {}
    for row in rows:
        stored[row.story_id] = StoredScore(
            scored_at=row.scored_at,
            input_fingerprint=row.input_fingerprint,
            config_fingerprint=row.config_fingerprint,
            algorithm_stamp=row.algorithm_stamp,
            components=deepcopy(row.components),
        )
        if expunge is not None:
            expunge(row)
    return stored


def load_article_bodies(session, stories: Sequence[Story]) -> None:
    """Fill content and embeddings for stories that are about to be fully scored.

    Values are marked committed so the session does not write them back.
    Stories that are only decayed are not passed here.
    """
    articles = [membership.article for story in stories for membership in story.memberships]
    ids = [article.id for article in articles if article.id is not None]
    if not ids:
        return
    result = session.execute(
        select(Article.id, Article.content, Article.embedding).where(Article.id.in_(ids))
    )
    rows = getattr(result, "all", None)
    if rows is None:
        return
    by_id = {int(row[0]): (row[1], row[2]) for row in rows()}
    for article in articles:
        loaded = by_id.get(article.id)
        if loaded is None:
            continue
        content, embedding = loaded
        set_committed_value(article, "content", content)
        set_committed_value(article, "embedding", list(embedding) if embedding is not None else None)
