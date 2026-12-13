"""Incremental rescoring: change detection and cheap time updates.

No database. The equivalence test scores the same story twice in memory, once
through the full engine and once from the stored components.
"""

from datetime import timedelta

import pytest

from app.ranking.contracts import RankingConfig
from app.ranking.engine import explain_cluster_ranking
from app.ranking.incremental import (
    MemberScoringInput, RescoreSettings, StoredScore, cheap_observation,
    decide_rescore, input_fingerprint, rescore_settings_from_env, run_should_fully_rescore,
    state_is_reusable,
)
from app.ranking.persistence import (
    _summary_components, prepare_story, resolve_ranking_config, story_score_state,
)
from app.tests.ranking.samples import PARAPHRASE, REPORT, UPDATE
from app.tests.ranking.test_persistence import NOW, stored_story


def _member(**overrides) -> MemberScoringInput:
    values = dict(
        article_id=1, story_similarity=0.9, title="Council approves station",
        published_at=NOW - timedelta(hours=3), first_seen_at=None,
        summary="A new railway station.", categories=("sport",), llm_rank=8,
        publisher_key="publisher-1", publisher_rank=0, body_revision="100",
    )
    values.update(overrides)
    return MemberScoringInput(**values)


def _components() -> dict:
    published = (NOW - timedelta(hours=3)).isoformat()
    terms = [
        {"component": name, "score": 0.2, "weight": 0.25, "weighted_score": 0.05}
        for name in (
            "article_contribution_score", "coverage_score", "momentum_score",
            "semantic_importance_score",
        )
    ]
    return {
        "summary": {
            "article_contribution_score": 0.2,
            "coverage_score": 0.3,
            "momentum_score": 0.1,
            "semantic_importance_score": 0.4,
            "publisher_authority_score": 0.5,
            "freshness_score": 0.8,
            "cluster_confidence_score": 0.7,
            "base_score": 0.25,
            "freshness_factor": 0.8,
            "confidence_factor": 0.7,
            "terms": terms,
            "last_meaningful_update_at": published,
            "decay_started_at": published,
            "freshness_first_report_at": published,
            "freshness_anchor_basis": "initial_report",
            "category_half_life_hours": 6.0,
            "algorithm_versions": {"freshness": "freshness-v2"},
            "syndication_algorithm_version": "syndication-v1",
            "category_policy": "earliest-report-per-publisher-excluding-family-copies-v1",
        },
        "rank_category": "sport",
        "rank_version": "cluster-ranking-v1",
        "momentum_facts": [{
            "publisher_key": "publisher-1", "published_at": published,
            "qualifies": True, "is_new": True,
        }],
        "coverage_facts": [{
            "publisher_key": "publisher-1", "weight": 1.0, "latest_report_at": published,
        }],
    }


def _stored(members, likes=0, **overrides) -> StoredScore:
    values = dict(
        scored_at=NOW,
        input_fingerprint=input_fingerprint(members, likes),
        config_fingerprint="config",
        algorithm_stamp="stamp",
        components=_components(),
    )
    values.update(overrides)
    return StoredScore(**values)


def _decide(members, stored, *, likes=0, evaluated_at=NOW, force_full=False, config_fingerprint="config", stamp="stamp"):
    return decide_rescore(
        stored=stored, fingerprint=input_fingerprint(members, likes),
        config_fingerprint=config_fingerprint, algorithm_stamp=stamp, members=members,
        evaluated_at=evaluated_at, force_full=force_full,
    )


def test_unchanged_story_uses_the_cheap_path():
    members = (_member(),)
    assert _decide(members, _stored(members)) == "cheap"


def test_new_or_removed_article_triggers_full_rescore():
    original = (_member(),)
    stored = _stored(original)
    added = (_member(), _member(article_id=2, title="Drainage", body_revision="200"))
    assert _decide(added, stored) == "full"
    assert _decide(original, _stored(added)) == "full"


def test_engagement_change_triggers_full_rescore():
    members = (_member(),)
    stored = _stored(members, likes=0)
    assert _decide(members, stored, likes=1) == "full"
    assert input_fingerprint(members, 0) != input_fingerprint(members, 2)


@pytest.mark.parametrize("overrides", [
    {"title": "Renamed"},
    {"summary": "A different deck."},
    {"llm_rank": 3},
    {"llm_rank": None},
    {"publisher_rank": 2},
    {"publisher_key": "other-publisher"},
    {"story_similarity": 0.5},
    {"story_similarity": None},
    {"categories": ("politika",)},
    {"body_revision": "101"},
    {"published_at": NOW - timedelta(hours=4)},
    {"first_seen_at": NOW - timedelta(hours=3)},
])
def test_score_input_change_triggers_full_rescore(overrides):
    original = (_member(),)
    changed = (_member(**overrides),)
    assert _decide(changed, _stored(original)) == "full"


def test_config_version_or_algorithm_change_forces_full_rescore():
    members = (_member(),)
    stored = _stored(members)
    assert _decide(members, stored, config_fingerprint="other-config") == "full"
    assert _decide(members, stored, stamp="engine=next") == "full"


def test_force_flag_and_missing_or_corrupt_state_score_in_full():
    members = (_member(),)
    stored = _stored(members)
    assert _decide(members, stored, force_full=True) == "full"
    assert _decide(members, None) == "full"
    broken = _stored(members, components={"summary": {}})
    assert state_is_reusable(broken.components) is False
    assert _decide(members, broken) == "full"


def test_article_becoming_eligible_forces_full_rescore():
    members = (_member(first_seen_at=NOW + timedelta(hours=1)),)
    stored = _stored(members, scored_at=NOW)
    assert _decide(members, stored, evaluated_at=NOW + timedelta(hours=2)) == "full"
    assert _decide(members, stored, evaluated_at=NOW) == "cheap"


def test_rescore_schedule_and_environment():
    settings = RescoreSettings(force=False, interval_hours=24, every_n_runs=0)
    assert run_should_fully_rescore(
        evaluated_at=NOW, last_full_at=None, runs_since_full=0, settings=settings,
    ) == (True, "no prior full rescore")
    assert run_should_fully_rescore(
        evaluated_at=NOW, last_full_at=NOW - timedelta(hours=1), runs_since_full=1, settings=settings,
    ) == (False, "incremental")
    assert run_should_fully_rescore(
        evaluated_at=NOW, last_full_at=NOW - timedelta(hours=24), runs_since_full=0, settings=settings,
    ) == (True, "interval")
    counted = RescoreSettings(force=False, interval_hours=0, every_n_runs=48)
    assert run_should_fully_rescore(
        evaluated_at=NOW, last_full_at=NOW, runs_since_full=47, settings=counted,
    ) == (True, "every-n")
    assert run_should_fully_rescore(
        evaluated_at=NOW, last_full_at=NOW, runs_since_full=10, settings=counted,
    ) == (False, "incremental")
    forced = RescoreSettings(force=True, interval_hours=24, every_n_runs=0)
    assert run_should_fully_rescore(
        evaluated_at=NOW, last_full_at=NOW, runs_since_full=0, settings=forced,
    ) == (True, "forced")

    assert rescore_settings_from_env({}) == RescoreSettings(False, 24.0, 0)
    assert rescore_settings_from_env({"RANKING_FORCE_FULL_RESCORE": "yes"}).force is True
    assert rescore_settings_from_env({}, cli_force=True).force is True
    assert rescore_settings_from_env({"RANKING_FULL_RESCORE_HOURS": "0"}).interval_hours == 0
    assert rescore_settings_from_env({"RANKING_FULL_RESCORE_EVERY_N_RUNS": "48"}).every_n_runs == 48
    with pytest.raises(ValueError):
        rescore_settings_from_env({"RANKING_FORCE_FULL_RESCORE": "sometimes"})
    with pytest.raises(ValueError):
        rescore_settings_from_env({"RANKING_FULL_RESCORE_HOURS": "-1"})


def _reported_story():
    story = stored_story(
        story_id=1, published_at=NOW - timedelta(hours=30), article_id=1,
    )
    additions = (
        (2, NOW - timedelta(hours=10), "Drainage work", UPDATE, [0.2, 0.8], 6, 0.8),
        (3, NOW - timedelta(hours=2), "Revised timetable", PARAPHRASE, [0.6, 0.4], 9, 0.95),
    )
    for article_id, published_at, title, content, embedding, llm_rank, similarity in additions:
        member = stored_story(
            story_id=1, published_at=published_at, article_id=article_id, title=title,
            story_similarity=similarity,
        ).memberships[0]
        member.article.content = content
        member.article.embedding = embedding
        member.article.llm_rank = llm_rank
        story.memberships.append(member)
    story.memberships[0].article.content = REPORT
    return story


def _assert_close(actual, expected, path="score"):
    if isinstance(expected, float):
        assert actual == pytest.approx(expected, abs=1e-9, rel=1e-9), path
        return
    if isinstance(expected, dict):
        assert set(actual) == set(expected), path
        for key in expected:
            _assert_close(actual[key], expected[key], f"{path}.{key}")
        return
    if isinstance(expected, list):
        assert len(actual) == len(expected), path
        for index, (left, right) in enumerate(zip(actual, expected, strict=True)):
            _assert_close(left, right, f"{path}[{index}]")
        return
    assert actual == expected, path


def test_cheap_update_matches_full_rescore_after_time_passes(monkeypatch):
    story = _reported_story()
    config = resolve_ranking_config(RankingConfig(version="incremental-equiv-v1"))
    initial = explain_cluster_ranking(prepare_story(story, NOW, config), NOW, config)
    state = story_score_state(initial)
    same_time = cheap_observation(state, NOW, config, story_id=story.id)
    _assert_close(same_time["score"], initial.result.score)
    _assert_close(same_time["rank_components"], _summary_components(initial))

    later = NOW + timedelta(hours=8)
    snapshot = prepare_story(story, later, config)
    full = explain_cluster_ranking(snapshot, later, config)

    def explode(*args, **kwargs):
        raise AssertionError("cheap update loaded article text or embeddings")

    for module in (
        "app.ranking.syndication",
        "app.ranking.article_contribution",
        "app.ranking.coverage",
        "app.ranking.cluster_confidence",
        "app.ranking.newsworthiness",
        "app.ranking.persistence",
    ):
        monkeypatch.setattr(f"{module}.detect_syndication", explode)
    cheap = cheap_observation(state, later, config, story_id=story.id)
    assert full.result.score != pytest.approx(initial.result.score, abs=1e-6, rel=0)
    _assert_close(cheap["score"], full.result.score)
    _assert_close(cheap["rank_components"], _summary_components(full))
    assert cheap["rank_category"] == snapshot.category
    assert cheap["rank_version"] == full.algorithm_version
    assert cheap["ranked_at"] == full.result.evaluated_at


@pytest.mark.parametrize("hours_later", [0, 8])
def test_cheap_update_matches_full_rescore_with_partial_refresh_and_age_cap(hours_later):
    story = _reported_story()
    config = resolve_ranking_config(RankingConfig(
        version="incremental-equiv-v4",
        parameters={"freshness": {
            # A small grace and short half-life make the age cap the binding limit.
            "refresh_fraction": 0.3, "max_age_grace_hours": 24.0, "max_age_half_life_hours": 1.0,
        }},
    ))
    initial = explain_cluster_ranking(prepare_story(story, NOW, config), NOW, config)
    state = story_score_state(initial)
    later = NOW + timedelta(hours=hours_later)
    full = explain_cluster_ranking(prepare_story(story, later, config), later, config)
    cheap = cheap_observation(state, later, config, story_id=story.id)
    assert full.freshness.max_age_cap < 1.0
    assert full.freshness.freshness_score == pytest.approx(full.freshness.max_age_cap)
    _assert_close(cheap["score"], full.result.score)
    _assert_close(cheap["rank_components"], _summary_components(full))


@pytest.mark.parametrize("hours_later", [0, 8, 72])
def test_cheap_update_matches_full_rescore_with_coverage_recency(hours_later):
    story = _reported_story()
    config = resolve_ranking_config(RankingConfig(
        version="incremental-equiv-v6",
        parameters={
            "coverage": {"recency_half_life_hours": 48.0},
            "freshness": {"refresh_fraction": 0.15},
        },
    ))
    initial = explain_cluster_ranking(prepare_story(story, NOW, config), NOW, config)
    state = story_score_state(initial)
    later = NOW + timedelta(hours=hours_later)
    full = explain_cluster_ranking(prepare_story(story, later, config), later, config)
    cheap = cheap_observation(state, later, config, story_id=story.id)
    if hours_later:
        assert full.coverage.coverage_score < initial.coverage.coverage_score
    _assert_close(cheap["score"], full.result.score)
    _assert_close(cheap["rank_components"], _summary_components(full))


@pytest.mark.parametrize("coverage_facts", [
    None,
    "not-a-list",
    [{"publisher_key": "publisher-1", "weight": 1.0}],
    [{"publisher_key": "publisher-1", "weight": 1.5, "latest_report_at": "2026-09-13T12:00:00+00:00"}],
    [{"publisher_key": "publisher-1", "weight": True, "latest_report_at": "2026-09-13T12:00:00+00:00"}],
])
def test_state_without_usable_coverage_facts_takes_a_full_score(coverage_facts):
    components = _components()
    if coverage_facts is None:
        del components["coverage_facts"]
    else:
        components["coverage_facts"] = coverage_facts
    assert not state_is_reusable(components)


def test_state_without_first_report_time_takes_a_full_score():
    components = _components()
    del components["summary"]["freshness_first_report_at"]
    assert not state_is_reusable(components)
