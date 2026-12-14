"""Prepare database snapshots and persist scores outside the pure ranking engine."""

from collections import Counter
from datetime import datetime
import logging
from math import isfinite

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import object_session

from database.schema import (
    STORY_RANK_UNRETAINED, ClusterV2, RankingRun, Story, StoryRank, StoryRankState,
)

from app.ranking.article_contribution import ArticleContributionConfig
from app.ranking.cluster_confidence import ClusterConfidenceConfig
from app.ranking.contracts import RankableArticle, RankableCluster, RankingConfig
from app.ranking.coverage import CoverageConfig
from app.ranking.engine import ClusterRankingConfig, ClusterRankingExplanation, explain_cluster_ranking
from app.ranking.freshness import FreshnessConfig
from app.ranking.manual_authority import ManualAuthorityProvider
from app.ranking.momentum import MomentumConfig
from app.ranking.newsworthiness import NewsworthinessConfig
from app.ranking.publisher_authority import PublisherAuthorityConfig, with_publisher_authority
from app.ranking.syndication import SyndicationConfig, detect_syndication


DEFAULT_CONFIG_VERSION = "initial-ranking-v1"
# ranking_run.source. Cluster labels rows written against HDBSCAN snapshots.
RANKING_SOURCE_CLUSTER = "cluster"
RANKING_SOURCE_STORY = "story"
# Older observations keep score, ranked_at, rank_version, and rank_category.
# The component summary stays only on the latest row for that story.
SCORE_ONLY_COMPONENTS = {"retained": "score"}
# Cosine of normalized vectors can sit a few ulps outside [0, 1].
_SIMILARITY_EPSILON = 1e-6
CONFIG_SECTIONS = {
    "article_contribution": ArticleContributionConfig,
    "syndication": SyndicationConfig,
    "coverage": CoverageConfig,
    "publisher_authority": PublisherAuthorityConfig,
    "freshness": FreshnessConfig,
    "momentum": MomentumConfig,
    "newsworthiness": NewsworthinessConfig,
    "cluster_confidence": ClusterConfidenceConfig,
    "ranking": ClusterRankingConfig,
}


def resolve_ranking_config(config: RankingConfig) -> RankingConfig:
    """Validate settings up front and materialize defaults for reproducible storage."""
    unknown = config.parameters.keys() - CONFIG_SECTIONS.keys()
    if unknown:
        raise ValueError(f"Unknown ranking configuration sections: {sorted(unknown)}")
    return RankingConfig(version=config.version, parameters={
        name: model.model_validate(config.parameters.get(name, {})).model_dump(mode="json")
        for name, model in CONFIG_SECTIONS.items()
    })


def derive_cluster_category(
    cluster: RankableCluster, evaluated_at: datetime, config: RankingConfig,
) -> str | None:
    """One primary-category vote per publisher, excluding known family copies.

    Use each publisher's earliest categorized eligible report. Unknown-content
    reports may vote; no text match can be inferred from missing content.

    The most primary votes wins. A tie on primary votes goes to the category
    that more of the same voters listed anywhere in their categories, so a
    story that two publishers file under ``kriminal`` and two under ``okolje``
    goes to ``okolje`` when a third voter also lists ``okolje`` second. Only a
    tie on both is alphabetical. No category gets an importance priority.
    """
    detection = detect_syndication(cluster, evaluated_at, config)
    eligible = {item.article_id for item in detection.articles if (
        item.family_id is None or item.representative_article_id == item.article_id
    )}
    publishers: set[str] = set()
    votes: Counter[str] = Counter()
    support: Counter[str] = Counter()
    for article in sorted(cluster.articles, key=lambda item: (
        item.published_at, item.first_seen_at or item.published_at, item.article_id,
    )):
        publisher = article.publisher_key.casefold()
        if article.article_id not in eligible or publisher in publishers or article.is_syndicated is True:
            continue
        categories = list(dict.fromkeys(
            value.strip().casefold() for value in article.categories if value.strip()
        ))
        if categories:
            publishers.add(publisher)
            votes[categories[0]] += 1
            support.update(categories)
    return min(votes, key=lambda category: (
        -votes[category], -support[category], category,
    )) if votes else None


def membership_confidence_from_story_similarity(
    value: float | None, *, article_id: int,
) -> float | None:
    """Map centroid cosine onto the engine's membership slot, or leave it unknown.

    ``story_article.story_similarity`` is the cosine to the story centroid at
    assignment time, not an HDBSCAN probability. The engine accepts only a
    membership confidence in [0, 1] and treats None as unknown (its configured
    fallback, 0.5). An in-range cosine is that slot's closest input: cosine
    joins are at least 0.70, above the engine's weak-membership threshold of
    0.5. Missing, non-finite, and out-of-range values stay unknown so a
    negative cosine is not turned into a fake probability and does not skip
    the story. The nearest-article ``similarity`` column is a different
    measurement and is not used here.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        logging.warning(
            "Article %s has story_similarity=%s; using unknown membership confidence",
            article_id, value,
        )
        return None
    if -_SIMILARITY_EPSILON <= value < 0:
        return 0.0
    if 1 < value <= 1 + _SIMILARITY_EPSILON:
        return 1.0
    if 0 <= value <= 1:
        return float(value)
    logging.warning(
        "Article %s has story_similarity=%s outside [0, 1]; using unknown membership confidence",
        article_id, value,
    )
    return None


def prepare_cluster(
    cluster: ClusterV2, evaluated_at: datetime, config: RankingConfig,
) -> RankableCluster:
    """Load all member history; snapshot creation is not an event freshness signal."""
    articles = []
    ranks = {}
    for membership in cluster.memberships:
        if membership.run_id != cluster.run_id:
            raise ValueError(f"Cluster {cluster.id} has a membership from a different run")
        article = membership.article
        llm_rank = article.llm_rank
        if llm_rank is not None and not 1 <= llm_rank <= 10:
            logging.warning("Article %s has invalid llm_rank=%s; using unknown importance", article.id, llm_rank)
            llm_rank = None
        ranks[article.news_provider_key] = article.news_provider.rank if article.news_provider else None
        articles.append(RankableArticle(
            article_id=article.id,
            publisher_key=article.news_provider_key,
            title=article.title,
            published_at=article.published_at,
            first_seen_at=article.first_seen_at,
            summary=article.summary,
            content=article.content,
            categories=tuple(article.categories or ()),
            llm_rank=llm_rank,
            embedding=tuple(article.embedding or ()),
            cluster_membership_confidence=membership.membership_confidence,
        ))
    snapshot = RankableCluster(
        cluster_id=cluster.id, articles=tuple(articles),
        # Historical cluster rows are recurring snapshots, not durable events.
        # The first member publication provides an available event anchor.
        created_at=min((article.published_at for article in articles), default=None),
    )
    snapshot = with_publisher_authority(snapshot, ManualAuthorityProvider(ranks))
    return snapshot.model_copy(update={
        "category": derive_cluster_category(snapshot, evaluated_at, config),
    })


def prepare_story(
    story: Story, evaluated_at: datetime, config: RankingConfig,
) -> RankableCluster:
    """Adapt one story to the unchanged ranking engine.

    The engine still names its input a cluster. ``cluster_id`` carries the
    story id and is not written back onto the story. ``story.created_at`` is
    not an event time; the earliest member publication is the anchor, the
    same rule the cluster loader uses for snapshot rows. Membership strength
    comes from ``story_similarity`` when it falls in [0, 1], otherwise unknown.
    A member with an empty or whitespace-only title is omitted. The article
    row is left unchanged. When every member lacks a title, the snapshot is
    not rankable and the caller skips the story.
    """
    if story.merged_into_story_id is not None:
        raise ValueError(f"Story {story.id} is merged into {story.merged_into_story_id}")
    articles = []
    ranks = {}
    for membership in story.memberships:
        article = membership.article
        if not (article.title or "").strip():
            logging.warning(
                "Story %s: skipping article %s with an empty title",
                story.id, article.id,
            )
            continue
        llm_rank = article.llm_rank
        if llm_rank is not None and not 1 <= llm_rank <= 10:
            logging.warning(
                "Article %s has invalid llm_rank=%s; using unknown importance",
                article.id, llm_rank,
            )
            llm_rank = None
        provider = article.news_provider
        ranks[article.news_provider_key] = provider.rank if provider else None
        articles.append(RankableArticle(
            article_id=article.id,
            publisher_key=article.news_provider_key,
            title=article.title,
            published_at=article.published_at,
            first_seen_at=article.first_seen_at,
            summary=article.summary,
            content=article.content,
            categories=tuple(article.categories or ()),
            llm_rank=llm_rank,
            embedding=tuple(article.embedding or ()),
            cluster_membership_confidence=membership_confidence_from_story_similarity(
                membership.story_similarity, article_id=article.id,
            ),
        ))
    snapshot = RankableCluster(
        cluster_id=story.id, articles=tuple(articles),
        created_at=min((article.published_at for article in articles), default=None),
    )
    snapshot = with_publisher_authority(snapshot, ManualAuthorityProvider(ranks))
    return snapshot.model_copy(update={
        "category": derive_cluster_category(snapshot, evaluated_at, config),
    })


def _summary_components(explanation: ClusterRankingExplanation) -> dict:
    """Small, stable fields for cluster_v2.rank_components.

    The full ClusterRankingExplanation is returned to the caller and is not
    stored. Dry-run uses that return value; production rows keep this summary.
    """
    return {
        **explanation.result.components.model_dump(mode="json"),
        "base_score": explanation.base_score,
        "freshness_factor": explanation.freshness_factor,
        "confidence_factor": explanation.confidence_factor,
        "terms": [term.model_dump(mode="json") for term in explanation.terms],
        "last_meaningful_update_at": (
            explanation.freshness.last_meaningful_update_at.isoformat()
            if explanation.freshness.last_meaningful_update_at else None
        ),
        "decay_started_at": (
            explanation.freshness.decay_started_at.isoformat()
            if explanation.freshness.decay_started_at else None
        ),
        "freshness_first_report_at": (
            explanation.freshness.first_report_at.isoformat()
            if explanation.freshness.first_report_at else None
        ),
        "freshness_anchor_basis": explanation.freshness.anchor_basis,
        "category_half_life_hours": explanation.freshness.category_half_life_hours,
        "algorithm_versions": {
            name: getattr(explanation, name).algorithm_version for name in (
                "article_contribution", "coverage", "publisher_authority", "momentum",
                "newsworthiness", "freshness", "confidence",
            )
        },
        "syndication_algorithm_version": explanation.coverage.syndication_algorithm_version,
        "category_policy": "earliest-report-per-publisher-excluding-family-copies-v1",
    }


def rank_and_save_cluster(
    cluster: ClusterV2, evaluated_at: datetime, config: RankingConfig, *, dry_run: bool = False,
    ranking_run_id: int | None = None,
) -> ClusterRankingExplanation:
    """Update the tracked cluster; the caller owns its transaction and commit.

    Always returns the full explanation. ``dry_run=True`` writes nothing, which
    is how callers inspect that explanation. A real save stores summary
    component fields only. Configuration is stored once on ``ranking_run``.
    """
    config = resolve_ranking_config(config)
    snapshot = prepare_cluster(cluster, evaluated_at, config)
    explanation = explain_cluster_ranking(snapshot, evaluated_at, config)
    if dry_run:
        return explanation
    cluster.rank_score = explanation.result.score
    cluster.ranking_run_id = ranking_run_id
    cluster.ranked_at = explanation.result.evaluated_at
    cluster.rank_version = explanation.algorithm_version
    cluster.rank_category = snapshot.category
    # Summary only. The full explanation stays on the returned object so a
    # dry-run can inspect it; it is not written on every cluster row.
    # rank_config lives once on ranking_run, referenced by ranking_run_id.
    cluster.rank_components = _summary_components(explanation)
    return explanation


def slim_previous_story_rank(story_id: int, ranking_run_id: int):
    """Reduce only the previous full observation for this story.

    ``ix_story_rank_unretained`` holds rows that are not the score marker.
    The predicate is a SQL literal, matching that index, and ``LIMIT 1``
    stops at the newest earlier run. Older full rows are left for retention.
    """
    previous = (
        select(StoryRank.ranking_run_id)
        .where(
            StoryRank.story_id == story_id,
            StoryRank.ranking_run_id != ranking_run_id,
            text(STORY_RANK_UNRETAINED),
        )
        .order_by(StoryRank.ranking_run_id.desc())
        .limit(1)
        .scalar_subquery()
    )
    return (
        update(StoryRank)
        .where(StoryRank.story_id == story_id, StoryRank.ranking_run_id == previous)
        .values(rank_components=SCORE_ONLY_COMPONENTS)
    )


def _affected_rows(result) -> int:
    count = getattr(result, "rowcount", None)
    if count is None or count < 0:
        return 0
    return count


def rank_and_save_story(
    story: Story, evaluated_at: datetime, config: RankingConfig, *, dry_run: bool = False,
    ranking_run_id: int | None = None,
) -> ClusterRankingExplanation | None:
    """Insert one story_rank row. The story and its articles are not modified.

    ``dry_run=True`` returns the explanation and writes nothing. A real save
    requires ``ranking_run_id``. The new row keeps the component summary.
    Only the previous full row for this story is reduced to
    ``SCORE_ONLY_COMPONENTS``, in the same session, so a rollback drops the
    insert and the slim together. A story already scored in this run inserts
    nothing (``ON CONFLICT DO NOTHING``) and returns ``None``. Configuration
    stays on ``ranking_run``. This does not read or write cluster tables, and
    it does not delete rows.
    """
    config = resolve_ranking_config(config)
    snapshot = prepare_story(story, evaluated_at, config)
    explanation = explain_cluster_ranking(snapshot, evaluated_at, config)
    if dry_run:
        return explanation
    if ranking_run_id is None:
        raise ValueError("ranking_run_id is required to record a story score")
    session = object_session(story)
    if session is None:
        raise RuntimeError(f"Story {story.id} is not attached to a session")
    saved = _insert_story_observation(
        session,
        ranking_run_id=ranking_run_id,
        story_id=story.id,
        score=explanation.result.score,
        ranked_at=explanation.result.evaluated_at,
        rank_version=explanation.algorithm_version,
        rank_components=_summary_components(explanation),
        rank_category=snapshot.category,
    )
    if not saved:
        return None
    return explanation


def story_score_state(explanation: ClusterRankingExplanation) -> dict:
    """Pieces an incremental update needs, kept off the story_rank observation.

    ``rank_category`` is the freshness category, which is the same string
    ``prepare_story`` stores: both come from the casefolded category vote.
    """
    return {
        "summary": _summary_components(explanation),
        "rank_category": explanation.freshness.category,
        "rank_version": explanation.algorithm_version,
        "momentum_facts": [
            {
                "publisher_key": item.publisher_key,
                "published_at": item.published_at.isoformat(),
                "qualifies": item.qualifies_as_coverage,
                "is_new": item.is_new_independent_publisher,
            }
            for item in explanation.momentum.articles
        ],
        "coverage_facts": [
            {
                "publisher_key": item.publisher_key,
                "weight": item.breadth_weight,
                "latest_report_at": item.latest_report_at.isoformat(),
            }
            for item in explanation.coverage.publishers
        ],
    }


def save_incremental_observation(
    story: Story, evaluated_at: datetime, config: RankingConfig, components: dict, *,
    dry_run: bool = False, ranking_run_id: int | None = None,
) -> dict | None:
    """Insert the cheap observation. Same conflict and slim rules as a full score.

    Returns the observation, or None when this run already stored the story.
    ``dry_run=True`` writes nothing. The story row is not modified.
    """
    from app.ranking.incremental import cheap_observation

    observation = cheap_observation(components, evaluated_at, config, story_id=story.id)
    if dry_run:
        return observation
    if ranking_run_id is None:
        raise ValueError("ranking_run_id is required to record a story score")
    session = object_session(story)
    if session is None:
        raise RuntimeError(f"Story {story.id} is not attached to a session")
    saved = _insert_story_observation(
        session,
        ranking_run_id=ranking_run_id,
        story_id=story.id,
        score=observation["score"],
        ranked_at=observation["ranked_at"],
        rank_version=observation["rank_version"],
        rank_components=observation["rank_components"],
        rank_category=observation["rank_category"],
    )
    if not saved:
        return None
    return observation


def upsert_story_rank_state(
    session, *, story_id: int, scored_at: datetime, input_fingerprint: str,
    config_fingerprint: str, algorithm_stamp: str, components: dict,
) -> None:
    """Insert or replace one story's incremental state in the caller's transaction."""
    session.execute(
        pg_insert(StoryRankState)
        .values(
            story_id=story_id,
            scored_at=scored_at,
            input_fingerprint=input_fingerprint,
            config_fingerprint=config_fingerprint,
            algorithm_stamp=algorithm_stamp,
            components=components,
        )
        .on_conflict_do_update(
            index_elements=["story_id"],
            set_={
                "scored_at": scored_at,
                "input_fingerprint": input_fingerprint,
                "config_fingerprint": config_fingerprint,
                "algorithm_stamp": algorithm_stamp,
                "components": components,
            },
        )
    )


def _insert_story_observation(
    session, *, ranking_run_id: int, story_id: int, score: float, ranked_at: datetime,
    rank_version: str, rank_components: dict, rank_category: str | None,
) -> bool:
    """Slim the previous full row and insert this observation. False means duplicate."""
    session.execute(slim_previous_story_rank(story_id, ranking_run_id))
    inserted = session.execute(
        pg_insert(StoryRank)
        .values(
            ranking_run_id=ranking_run_id,
            story_id=story_id,
            score=score,
            ranked_at=ranked_at,
            rank_version=rank_version,
            rank_components=rank_components,
            rank_category=rank_category,
        )
        .on_conflict_do_nothing(index_elements=["ranking_run_id", "story_id"])
    )
    return _affected_rows(inserted) > 0


def last_full_rescore_at(session) -> datetime | None:
    """Evaluation time of the newest succeeded story run that scored every story."""
    scalar = getattr(session, "scalar", None)
    if scalar is None:
        return None
    return scalar(
        select(RankingRun.evaluated_at)
        .where(
            RankingRun.source == RANKING_SOURCE_STORY,
            RankingRun.status == "succeeded",
            RankingRun.full_rescore.is_(True),
        )
        .order_by(RankingRun.id.desc())
        .limit(1)
    )


def succeeded_story_runs_since(session, after: datetime) -> int:
    """Succeeded story runs evaluated after ``after``. Used by the every-N schedule."""
    count = session.scalar(
        select(func.count())
        .select_from(RankingRun)
        .where(
            RankingRun.source == RANKING_SOURCE_STORY,
            RankingRun.status == "succeeded",
            RankingRun.evaluated_at > after,
        )
    )
    return int(count or 0)


def expire_cluster_ranking(
    cluster: ClusterV2, evaluated_at: datetime, *, cutoff: datetime,
    config: RankingConfig, ranking_run_id: int,
) -> None:
    """Record a policy zero, replacing any stale calculation and its explanation."""
    cluster.rank_score = 0.0
    cluster.ranked_at = evaluated_at
    cluster.ranking_run_id = ranking_run_id
    cluster.rank_version = "expired-v1"
    cluster.rank_category = None
    cluster.rank_components = {
        "status": "expired",
        "reason": "not_in_scored_cluster_run",
        "config_version": config.version,
        "score": 0.0,
        "cutoff": cutoff.isoformat(),
        "snapshot_created_at": cluster.created_at.isoformat(),
        "evaluated_at": evaluated_at.isoformat(),
    }
