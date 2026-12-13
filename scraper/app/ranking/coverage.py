"""Publisher breadth with syndication discounts, diminishing returns, and recency."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from math import expm1, fsum
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from app.ranking.contracts import ContractModel, RankableArticle, RankableCluster, RankingConfig
from app.ranking.syndication import SyndicatedFamily, detect_syndication


ALGORITHM_VERSION = "coverage-v2"
CoverageBasis = Literal["independent", "family_representative", "syndicated", "unknown"]


class CoverageConfig(ContractModel):
    """Initial policy choices; weights represent fractions of one publisher."""

    normalization_scale: float = Field(default=5.0, gt=0.0)
    unknown_publisher_weight: float = Field(default=0.5, ge=0.0, lt=1.0)
    syndicated_publisher_weight: float = Field(default=0.15, ge=0.0, lt=1.0)
    family_distribution_credit: float = Field(default=0.15, ge=0.0, lt=1.0)
    family_distribution_decay: float = Field(default=0.5, gt=0.0, lt=1.0)
    # Recency of breadth. Off when None. Otherwise each publisher's credit
    # halves every this many hours since its latest report, so a story's
    # breadth reflects who still covers it, not everyone who ever did.
    recency_half_life_hours: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_weights(self) -> "CoverageConfig":
        if self.syndicated_publisher_weight > self.unknown_publisher_weight:
            raise ValueError("syndicated publisher weight must not exceed unknown publisher weight")
        return self


class PublisherCoverage(ContractModel):
    publisher_key: str = Field(min_length=1)
    article_ids: tuple[int, ...] = Field(min_length=1)
    basis: CoverageBasis
    # Credit after recency decay; this is what the score sums.
    coverage_weight: float = Field(ge=0.0, le=1.0)
    # Credit before recency decay, and the decay applied to it.
    breadth_weight: float = Field(ge=0.0, le=1.0)
    recency_factor: float = Field(default=1.0, ge=0.0, le=1.0)
    latest_report_at: AwareDatetime
    syndication_family_ids: tuple[str, ...] = ()


class CoverageResult(ContractModel):
    cluster_id: int = Field(gt=0)
    publishers: tuple[PublisherCoverage, ...]
    distinct_publisher_count: int = Field(ge=0)
    effective_publisher_count: float = Field(ge=0.0)
    coverage_score: float = Field(ge=0.0, le=1.0)
    syndicated_families: tuple[SyndicatedFamily, ...]
    excluded_article_ids: tuple[int, ...]
    config_version: str
    algorithm_version: str = ALGORITHM_VERSION
    syndication_algorithm_version: str
    evaluated_at: AwareDatetime


def recency_factor(
    latest_report_at: datetime, evaluated_at: datetime, policy: CoverageConfig,
) -> float:
    """Share of a publisher's credit left after its latest report, 1 when recency is off."""
    if policy.recency_half_life_hours is None:
        return 1.0
    hours = max(0.0, (evaluated_at - latest_report_at).total_seconds() / 3600.0)
    return 2.0 ** (-hours / policy.recency_half_life_hours)


def coverage_score_from_facts(
    facts: Iterable[tuple[float, datetime]], evaluated_at: datetime, policy: CoverageConfig,
) -> tuple[float, float]:
    """Effective publisher count and coverage score from (breadth weight, latest report) facts.

    The full scorer and the incremental cheap path both use this, so a stored
    story decays exactly like a freshly scored one.
    """
    effective = fsum(
        weight * recency_factor(latest, evaluated_at, policy) for weight, latest in facts
    )
    return effective, min(1.0, max(0.0, -expm1(-effective / policy.normalization_scale)))


def score_coverage(
    cluster: RankableCluster,
    evaluated_at: datetime,
    config: RankingConfig,
) -> CoverageResult:
    """Score independent publisher breadth, never summing article contributions.

    RANK-3 provides the eligible articles and shared-writing families. Each
    case-insensitive publisher receives at most one unit across all its reports.
    Unknown reports cannot increase credit for a known syndicated publisher;
    genuinely independent writing can upgrade it to full credit.

    With ``recency_half_life_hours`` set, each publisher's credit decays from
    its latest eligible report, so a story nobody has written about for days
    loses breadth even though its lifetime publisher count never shrinks.
    """
    policy = CoverageConfig.model_validate(config.parameters.get("coverage", {}))
    detection = detect_syndication(cluster, evaluated_at, config)
    articles = {article.article_id: article for article in cluster.articles}
    outcomes = {outcome.article_id: outcome for outcome in detection.articles}
    by_publisher: dict[str, list[RankableArticle]] = defaultdict(list)
    for outcome in detection.articles:
        article = articles[outcome.article_id]
        by_publisher[article.publisher_key.casefold()].append(article)

    representatives = {
        articles[family.representative_article_id].publisher_key.casefold()
        for family in detection.families
    }
    bases: dict[str, CoverageBasis] = {}
    weights: dict[str, float] = {}
    for publisher, reports in by_publisher.items():
        independent = any(
            outcomes[article.article_id].status == "independently_written"
            and article.is_syndicated is not True
            for article in reports
        )
        syndicated = any(
            outcomes[article.article_id].family_id is not None or article.is_syndicated is True
            for article in reports
        )
        if independent:
            bases[publisher], weights[publisher] = "independent", 1.0
        elif publisher in representatives:
            bases[publisher], weights[publisher] = "family_representative", 1.0
        elif syndicated:
            bases[publisher] = "syndicated"
            # Known syndication without a matched family gets a publisher-level
            # discount. Matched families receive their bounded allowance below.
            standalone = any(
                article.is_syndicated is True and outcomes[article.article_id].family_id is None
                for article in reports
            )
            weights[publisher] = policy.syndicated_publisher_weight if standalone else 0.0
        else:
            bases[publisher], weights[publisher] = "unknown", policy.unknown_publisher_weight

    full_credit = {
        publisher for publisher, basis in bases.items()
        if basis in ("independent", "family_representative")
    }
    for family in detection.families:
        # dict preserves each publisher's first appearance in the ordered family.
        family_publishers = dict.fromkeys(
            articles[article_id].publisher_key.casefold() for article_id in family.article_ids
        )
        additional_publishers = [
            publisher for publisher in family_publishers if publisher not in full_credit
        ]
        for ordinal, publisher in enumerate(additional_publishers):
            allowance = min(
                policy.syndicated_publisher_weight,
                policy.family_distribution_credit * (1.0 - policy.family_distribution_decay)
                * policy.family_distribution_decay ** ordinal,
            )
            # A publisher can appear in many families; repeated appearances never
            # accumulate. Publishers already earning full credit don't consume
            # distribution allowance or receive any additional credit.
            weights[publisher] = max(weights[publisher], allowance)

    evaluated_at = detection.evaluated_at
    latest = {
        publisher: max(article.published_at for article in reports).astimezone(timezone.utc)
        for publisher, reports in by_publisher.items()
    }
    recency = {
        publisher: recency_factor(latest[publisher], evaluated_at, policy)
        for publisher in by_publisher
    }
    publishers = tuple(
        PublisherCoverage(
            publisher_key=publisher,
            article_ids=tuple(sorted(article.article_id for article in by_publisher[publisher])),
            basis=bases[publisher],
            coverage_weight=weights[publisher] * recency[publisher],
            breadth_weight=weights[publisher],
            recency_factor=recency[publisher],
            latest_report_at=latest[publisher],
            syndication_family_ids=tuple(sorted({
                outcomes[article.article_id].family_id
                for article in by_publisher[publisher]
                if outcomes[article.article_id].family_id is not None
            })),
        )
        for publisher in sorted(by_publisher)
    )
    effective_count, coverage = coverage_score_from_facts(
        ((publisher.breadth_weight, publisher.latest_report_at) for publisher in publishers),
        evaluated_at, policy,
    )
    return CoverageResult(
        cluster_id=cluster.cluster_id, publishers=publishers,
        distinct_publisher_count=len(publishers), effective_publisher_count=effective_count,
        coverage_score=coverage,
        syndicated_families=detection.families,
        excluded_article_ids=detection.excluded_article_ids,
        config_version=config.version, syndication_algorithm_version=detection.algorithm_version,
        evaluated_at=evaluated_at,
    )
