"""Decide which stories need a full score, and recompute the rest from stored pieces.

A full score reads article bodies and embeddings and runs syndication. The
clock-dependent part of an unchanged story is smaller than that: freshness is
an exponential decay from a stored anchor, momentum rebuckets stored
per-article facts into the windows around the new evaluation time, and
coverage decays stored per-publisher credit from each publisher's latest
report. Authority, newsworthiness, confidence, and article strength do not
move until an input changes.

Inputs that feed the score, and where change detection reads them:

- member article ids, added or removed (re-cluster)
- ``story_article.story_similarity`` (membership confidence)
- title, summary, categories, ``llm_rank``, ``published_at``, ``first_seen_at``
- ``news_provider_key`` and ``news_provider.rank`` (authority)
- article content and embedding, via PostgreSQL ``xmin`` (a body revision).
  Updating either column changes ``xmin``. The worker does not read those
  columns unless the story is fully rescored. Vacuum freeze can also change
  ``xmin`` and causes one extra full score, which is safe.
- ``story_like`` row count. Likes are the only engagement signal stored for a
  story. The formula does not read them today; a count change still forces a
  full score so a later formula cannot skip them. The recomputed score matches
  a full score because likes are not a term.
- ranking config version and resolved parameters
- component algorithm versions, including this module's state shape

Not score inputs, so they are not in the fingerprint: story title, story
summary, nearest-article similarity, social posts, and Moss reach.

``RANKING_FORCE_FULL_RESCORE`` and ``--full-rescore`` score every story.
``RANKING_FULL_RESCORE_HOURS`` (default 24) and
``RANKING_FULL_RESCORE_EVERY_N_RUNS`` (default off) periodically do the same.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import fsum
from typing import Literal

from app.ranking.article_contribution import ALGORITHM_VERSION as ARTICLE_CONTRIBUTION_VERSION
from app.ranking.cluster_confidence import (
    ALGORITHM_VERSION as CONFIDENCE_VERSION, finalize_ranking,
)
from app.ranking.contracts import RankingComponentScores, RankingConfig
from app.ranking.coverage import (
    ALGORITHM_VERSION as COVERAGE_VERSION, CoverageConfig, coverage_score_from_facts,
)
from app.ranking.engine import ALGORITHM_VERSION as ENGINE_VERSION
from app.ranking.freshness import (
    ALGORITHM_VERSION as FRESHNESS_VERSION, FreshnessConfig, max_age_cap,
)
from app.ranking.momentum import (
    ALGORITHM_VERSION as MOMENTUM_VERSION, MomentumConfig, momentum_score_from_facts,
)
from app.ranking.newsworthiness import ALGORITHM_VERSION as NEWSWORTHINESS_VERSION
from app.ranking.publisher_authority import ALGORITHM_VERSION as AUTHORITY_VERSION
from app.ranking.syndication import ALGORITHM_VERSION as SYNDICATION_VERSION


# Bump when the stored component shape changes so old rows take a full score.
STATE_VERSION = "3"
_FALSE = {"0", "false", "no", "off"}
_TRUE = {"1", "true", "yes", "on"}
_SUMMARY_KEYS = (
    "article_contribution_score", "coverage_score", "momentum_score",
    "semantic_importance_score", "publisher_authority_score", "freshness_score",
    "cluster_confidence_score", "base_score", "freshness_factor", "confidence_factor",
    "terms", "last_meaningful_update_at", "decay_started_at", "freshness_first_report_at",
    "freshness_anchor_basis",
    "category_half_life_hours", "algorithm_versions", "syndication_algorithm_version",
    "category_policy",
)
_TERM_NAMES = (
    "article_contribution_score", "coverage_score", "momentum_score", "semantic_importance_score",
)


@dataclass(frozen=True)
class MemberScoringInput:
    """One member's score inputs, without the article body or its embedding."""

    article_id: int
    story_similarity: float | None
    title: str
    published_at: datetime
    first_seen_at: datetime | None
    summary: str | None
    categories: tuple[str, ...]
    llm_rank: int | None
    publisher_key: str
    publisher_rank: int | None
    body_revision: str


@dataclass(frozen=True)
class StoredScore:
    """Last saved fingerprint and the pieces a cheap update replays."""

    scored_at: datetime
    input_fingerprint: str
    config_fingerprint: str
    algorithm_stamp: str
    components: dict


@dataclass(frozen=True)
class Decision:
    """How to score one loaded story, plus what to store if the save succeeds."""

    mode: Literal["full", "cheap"]
    fingerprint: str | None
    config_fingerprint: str
    algorithm_stamp: str
    components: dict | None = None


@dataclass(frozen=True)
class RescoreSettings:
    """When a run scores every story instead of only the ones whose inputs moved."""

    force: bool
    interval_hours: float
    every_n_runs: int


def algorithm_stamp() -> str:
    """Identity of the scoring code, including the stored-state shape."""
    versions = (
        ("engine", ENGINE_VERSION),
        ("article_contribution", ARTICLE_CONTRIBUTION_VERSION),
        ("syndication", SYNDICATION_VERSION),
        ("coverage", COVERAGE_VERSION),
        ("authority", AUTHORITY_VERSION),
        ("freshness", FRESHNESS_VERSION),
        ("momentum", MOMENTUM_VERSION),
        ("newsworthiness", NEWSWORTHINESS_VERSION),
        ("confidence", CONFIDENCE_VERSION),
        ("state", STATE_VERSION),
    )
    return " ".join(f"{name}={version}" for name, version in versions)


def config_fingerprint(config: RankingConfig) -> str:
    """Hash the resolved config so a default and its explicit form compare equal."""
    from app.ranking.persistence import resolve_ranking_config

    resolved = resolve_ranking_config(config)
    return _digest({"version": resolved.version, "parameters": resolved.parameters})


def input_fingerprint(members: Sequence[MemberScoringInput], like_count: int) -> str:
    """Hash every score input except the evaluation clock."""
    payload = {
        "like_count": int(like_count),
        "members": [
            {
                "article_id": member.article_id,
                "body_revision": member.body_revision,
                "categories": list(member.categories),
                "first_seen_at": _iso(member.first_seen_at),
                "llm_rank": member.llm_rank,
                "published_at": _iso(member.published_at),
                "publisher_key": member.publisher_key,
                "publisher_rank": member.publisher_rank,
                "story_similarity": member.story_similarity,
                "summary": member.summary,
                "title": member.title,
            }
            for member in sorted(members, key=lambda item: item.article_id)
        ],
    }
    return _digest(payload)


def member_inputs(
    story, revisions: Mapping[int, str],
) -> tuple[MemberScoringInput, ...] | None:
    """Read cheap columns. Return None when a body revision is missing.

    A missing revision means content and embedding cannot be proven unchanged,
    so the caller fully scores the story and does not store a fingerprint.
    """
    found = []
    for membership in story.memberships:
        article = membership.article
        revision = revisions.get(article.id)
        if not revision:
            return None
        provider = getattr(article, "news_provider", None)
        found.append(MemberScoringInput(
            article_id=article.id,
            story_similarity=membership.story_similarity,
            title=article.title,
            published_at=article.published_at,
            first_seen_at=article.first_seen_at,
            summary=article.summary,
            categories=tuple(article.categories or ()),
            llm_rank=article.llm_rank,
            publisher_key=article.news_provider_key,
            publisher_rank=None if provider is None else provider.rank,
            body_revision=str(revision),
        ))
    return tuple(found)


def state_is_reusable(components: object) -> bool:
    """False when a saved row cannot rebuild the observation summary."""
    if not isinstance(components, dict):
        return False
    summary = components.get("summary")
    facts = components.get("momentum_facts")
    coverage_facts = components.get("coverage_facts")
    if not isinstance(summary, dict) or not isinstance(facts, list):
        return False
    if not isinstance(coverage_facts, list):
        return False
    for fact in coverage_facts:
        if not isinstance(fact, dict) or not isinstance(fact.get("latest_report_at"), str):
            return False
        weight = fact.get("weight")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0 <= weight <= 1:
            return False
    if not isinstance(components.get("rank_version"), str):
        return False
    category = components.get("rank_category")
    if category is not None and not isinstance(category, str):
        return False
    if any(key not in summary for key in _SUMMARY_KEYS):
        return False
    terms = summary.get("terms")
    if not isinstance(terms, list):
        return False
    names = [term.get("component") for term in terms if isinstance(term, dict)]
    if tuple(names) != _TERM_NAMES:
        return False
    if any(not isinstance(term.get("weight"), (int, float)) for term in terms):
        return False
    half_life = summary.get("category_half_life_hours")
    if not isinstance(half_life, (int, float)) or half_life <= 0:
        return False
    for fact in facts:
        if not isinstance(fact, dict):
            return False
        if not isinstance(fact.get("publisher_key"), str):
            return False
        if not isinstance(fact.get("published_at"), str):
            return False
        if not isinstance(fact.get("qualifies"), bool) or not isinstance(fact.get("is_new"), bool):
            return False
    return True


def eligibility_changed(
    members: Sequence[MemberScoringInput], scored_at: datetime, evaluated_at: datetime,
) -> bool:
    """True when time alone lets a member enter or leave the score.

    An article published or first seen after the last score, and now inside
    the clock, changes syndication and every component. That is a full score,
    not a decay.
    """
    try:
        previous = {member.article_id for member in members if _eligible(member, scored_at)}
        current = {member.article_id for member in members if _eligible(member, evaluated_at)}
    except TypeError:
        return True
    return previous != current


def decide_rescore(
    *,
    stored: StoredScore | None,
    fingerprint: str,
    config_fingerprint: str,
    algorithm_stamp: str,
    members: Sequence[MemberScoringInput],
    evaluated_at: datetime,
    force_full: bool,
) -> Literal["full", "cheap"]:
    """Full when any score input, the config, the code, or eligibility moved."""
    if force_full or stored is None or not state_is_reusable(stored.components):
        return "full"
    if stored.input_fingerprint != fingerprint:
        return "full"
    if stored.config_fingerprint != config_fingerprint:
        return "full"
    if stored.algorithm_stamp != algorithm_stamp:
        return "full"
    if eligibility_changed(members, stored.scored_at, evaluated_at):
        return "full"
    return "cheap"


def classify_story(
    story,
    revisions: Mapping[int, str],
    like_count: int,
    stored: StoredScore | None,
    config_fingerprint: str,
    algorithm_stamp: str,
    evaluated_at: datetime,
    *,
    force_full: bool,
) -> Decision:
    """Pick a path for one story. Stories with no body revision stay on the full path."""
    members = member_inputs(story, revisions) if story.memberships else None
    if members is None:
        return Decision(
            "full", None, config_fingerprint, algorithm_stamp,
        )
    fingerprint = input_fingerprint(members, like_count)
    mode = decide_rescore(
        stored=stored, fingerprint=fingerprint, config_fingerprint=config_fingerprint,
        algorithm_stamp=algorithm_stamp, members=members, evaluated_at=evaluated_at,
        force_full=force_full,
    )
    return Decision(
        mode, fingerprint, config_fingerprint, algorithm_stamp,
        components=None if stored is None else stored.components,
    )


def cheap_observation(
    components: dict, evaluated_at: datetime, config: RankingConfig, *, story_id: int,
) -> dict:
    """Rebuild one story_rank observation without article text or syndication.

    The summary matches ``_summary_components`` for a full score at
    ``evaluated_at``: freshness, momentum, and coverage move, and the other
    stored components stay. ``finalize_ranking`` applies the same gates as the engine.
    """
    if evaluated_at.tzinfo is None or evaluated_at.utcoffset() is None:
        raise ValueError("evaluated_at must have a timezone")
    summary = dict(components["summary"])
    summary["terms"] = [dict(term) for term in summary["terms"]]
    policy = MomentumConfig.model_validate(config.parameters.get("momentum", {}))
    facts = tuple(
        (
            fact["publisher_key"],
            datetime.fromisoformat(fact["published_at"]),
            fact["qualifies"],
            fact["is_new"],
        )
        for fact in components["momentum_facts"]
    )
    momentum = momentum_score_from_facts(facts, evaluated_at, policy)
    freshness = _freshness(
        summary.get("decay_started_at"), summary.get("freshness_first_report_at"),
        float(summary["category_half_life_hours"]), evaluated_at,
        FreshnessConfig.model_validate(config.parameters.get("freshness", {})),
    )
    _effective, coverage = coverage_score_from_facts(
        (
            (float(fact["weight"]), _aware(fact["latest_report_at"], "latest report time"))
            for fact in components["coverage_facts"]
        ),
        evaluated_at.astimezone(timezone.utc),
        CoverageConfig.model_validate(config.parameters.get("coverage", {})),
    )
    scores = {
        "article_contribution_score": float(summary["article_contribution_score"]),
        "coverage_score": coverage,
        "momentum_score": momentum,
        "semantic_importance_score": float(summary["semantic_importance_score"]),
    }
    weighted = []
    for term in summary["terms"]:
        score = scores[term["component"]]
        weight = float(term["weight"])
        weighted_score = score * weight
        term["score"] = score
        term["weight"] = weight
        term["weighted_score"] = weighted_score
        weighted.append(weighted_score)
    base = min(1.0, max(0.0, fsum(weighted)))
    summary["momentum_score"] = momentum
    summary["coverage_score"] = coverage
    summary["freshness_score"] = freshness
    summary["freshness_factor"] = freshness
    summary["base_score"] = base
    result = finalize_ranking(
        cluster_id=story_id,
        base_score=base,
        components=RankingComponentScores(
            article_contribution_score=scores["article_contribution_score"],
            coverage_score=scores["coverage_score"],
            momentum_score=momentum,
            semantic_importance_score=scores["semantic_importance_score"],
            publisher_authority_score=float(summary["publisher_authority_score"]),
            freshness_score=freshness,
            cluster_confidence_score=float(summary["cluster_confidence_score"]),
        ),
        evaluated_at=evaluated_at,
        config=config,
    )
    return {
        "score": result.score,
        "ranked_at": result.evaluated_at,
        "rank_version": components["rank_version"],
        "rank_category": components.get("rank_category"),
        "rank_components": summary,
    }


def rescore_settings_from_env(environ: Mapping[str, str], *, cli_force: bool = False) -> RescoreSettings:
    """Read the rollback flag and the periodic full-rescore schedule.

    ``RANKING_FORCE_FULL_RESCORE`` accepts 1/true/yes/on and 0/false/no/off.
    ``RANKING_FULL_RESCORE_HOURS`` defaults to 24. Zero turns the timer off.
    ``RANKING_FULL_RESCORE_EVERY_N_RUNS`` defaults to 0, which turns that
    counter off. Any other value is a configuration error.
    """
    return RescoreSettings(
        force=cli_force or _env_flag(environ, "RANKING_FORCE_FULL_RESCORE"),
        interval_hours=_env_nonnegative(environ, "RANKING_FULL_RESCORE_HOURS", 24.0),
        every_n_runs=int(_env_nonnegative(environ, "RANKING_FULL_RESCORE_EVERY_N_RUNS", 0.0)),
    )


def run_should_fully_rescore(
    *,
    evaluated_at: datetime,
    last_full_at: datetime | None,
    runs_since_full: int,
    settings: RescoreSettings,
) -> tuple[bool, str]:
    """Whether this invocation scores every story, and the reason to log."""
    if settings.force:
        return True, "forced"
    if last_full_at is None:
        return True, "no prior full rescore"
    if settings.interval_hours > 0 and evaluated_at - last_full_at >= timedelta(hours=settings.interval_hours):
        return True, "interval"
    if settings.every_n_runs > 0 and runs_since_full + 1 >= settings.every_n_runs:
        return True, "every-n"
    return False, "incremental"


def _digest(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _eligible(member: MemberScoringInput, at: datetime) -> bool:
    if member.published_at > at:
        return False
    if member.first_seen_at is not None and member.first_seen_at > at:
        return False
    return True


def _freshness(
    anchor_raw: str | None, first_report_raw: str | None, half_life_hours: float,
    evaluated_at: datetime, policy: FreshnessConfig,
) -> float:
    """Same decay and story-age cap ``score_freshness`` applies once its anchors are known."""
    if anchor_raw is None:
        return 0.0
    anchor = _aware(anchor_raw, "decay anchor")
    evaluated_at = evaluated_at.astimezone(timezone.utc)
    age_hours = (evaluated_at - anchor).total_seconds() / 3600.0
    freshness = 2.0 ** (-age_hours / half_life_hours)
    first_report = _aware(first_report_raw, "first report time") if first_report_raw else None
    cap = max_age_cap(first_report, evaluated_at, policy)
    return freshness if cap is None else min(freshness, cap)


def _aware(raw: str, name: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must have a timezone")
    return value.astimezone(timezone.utc)


def _env_flag(environ: Mapping[str, str], name: str) -> bool:
    raw = environ.get(name, "").strip().lower()
    if raw == "" or raw in _FALSE:
        return False
    if raw in _TRUE:
        return True
    raise ValueError(f"{name} must be true or false, not {environ.get(name)!r}")


def _env_nonnegative(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a non-negative number, not {raw!r}") from exc
    if value < 0:
        raise ValueError(f"{name} must be a non-negative number, not {raw!r}")
    return value

