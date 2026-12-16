"""The scraper cycle must skip cluster_v2 clustering unless the flag is on."""

import logging
import os
from contextlib import nullcontext
from importlib import import_module, reload
from unittest.mock import AsyncMock, Mock

import pytest

# config.py requires the scraper secrets at import. These stand-ins are enough
# for the flag parser and the process() tests; they are not used as credentials.
for _name, _value in {
    "APP_ENV": "test",
    "OPENAI_API_KEY": "test",
    "OPENROUTER_API_KEY": "test",
    "DATABASE_URL": "postgresql://test.invalid/example",
    "PEXELS_API_KEY": "test",
}.items():
    os.environ.setdefault(_name, _value)

from app.pipeline.analyzer import ArticleAnalysis
from app.providers.news_provider import ArticleMetadata, ExtractedArticle

process_module = import_module("app.pipeline.process")
config = import_module("app.config")


def test_legacy_clustering_defaults_off_when_unset(monkeypatch):
    monkeypatch.delenv("LEGACY_CLUSTERING_ENABLED", raising=False)
    assert config.parse_bool_env("LEGACY_CLUSTERING_ENABLED", default=False) is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("", False),
        ("  ", False),
        (" true ", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
    ],
)
def test_legacy_clustering_flag_parses_booleans(monkeypatch, raw, expected):
    monkeypatch.setenv("LEGACY_CLUSTERING_ENABLED", raw)
    assert config.parse_bool_env("LEGACY_CLUSTERING_ENABLED") is expected


def test_legacy_clustering_flag_rejects_unknown_values(monkeypatch):
    monkeypatch.setenv("LEGACY_CLUSTERING_ENABLED", "maybe")
    with pytest.raises(ValueError, match="LEGACY_CLUSTERING_ENABLED"):
        config.parse_bool_env("LEGACY_CLUSTERING_ENABLED")


def test_reloaded_settings_follow_the_environment(monkeypatch):
    original = os.environ.get("LEGACY_CLUSTERING_ENABLED")
    monkeypatch.delenv("LEGACY_CLUSTERING_ENABLED", raising=False)
    try:
        reloaded = reload(config)
        assert reloaded.LEGACY_CLUSTERING_ENABLED is False

        monkeypatch.setenv("LEGACY_CLUSTERING_ENABLED", "true")
        reloaded = reload(config)
        assert reloaded.LEGACY_CLUSTERING_ENABLED is True
    finally:
        if original is None:
            os.environ.pop("LEGACY_CLUSTERING_ENABLED", None)
        else:
            os.environ["LEGACY_CLUSTERING_ENABLED"] = original
        reload(config)


def _article_inputs():
    metadata = ArticleMetadata(
        link="https://example.com/news",
        provider_key=process_module.PROVIDERS[0].key,
        title="Seja občinskega sveta",
        image_urls=[],
    )
    extracted = ExtractedArticle(
        url=metadata.link,
        title=metadata.title,
        content=metadata.title,
        image_urls=[],
    )
    analysis = ArticleAnalysis.model_validate(
        dict(
            summary=metadata.title,
            rank=5,
            categories=["lokalno"],
            stock_image_search="local news",
            is_paywalled=False,
            mentions_minors=False,
        )
    )
    return metadata, extracted, analysis


def _patch_cycle(monkeypatch, *, enabled: bool):
    metadata, extracted, analysis = _article_inputs()
    model = Mock()
    structured = model.bind.return_value.with_structured_output.return_value
    structured.abatch = AsyncMock(return_value=[analysis])
    embeddings = Mock(aembed_documents=AsyncMock(return_value=[[0.1]]))
    uow = Mock()
    uow.articles.get_known_urls.return_value = set()
    uow.articles.get_recent_for_dedup.return_value = []
    clustering = AsyncMock()
    titles = AsyncMock()

    monkeypatch.setattr(config, "LEGACY_CLUSTERING_ENABLED", enabled)
    monkeypatch.setattr(process_module, "database_session", lambda: nullcontext(uow))
    monkeypatch.setattr(process_module, "discover_articles", AsyncMock(return_value=[metadata]))
    monkeypatch.setattr(process_module, "extract_article", AsyncMock(return_value=extracted))
    monkeypatch.setattr(process_module, "run_clustering", clustering)
    monkeypatch.setattr(process_module, "search_stock_images", AsyncMock(return_value=[None]))
    monkeypatch.setattr(
        "app.clusterer.run_clustering.generate_cluster_titles",
        titles,
    )
    return uow, model, embeddings, clustering, titles


@pytest.mark.asyncio
async def test_disabled_cycle_skips_clustering_and_titles(monkeypatch, caplog):
    uow, model, embeddings, clustering, titles = _patch_cycle(monkeypatch, enabled=False)

    with caplog.at_level(logging.INFO):
        await process_module.process(None, embeddings, model)

    clustering.assert_not_awaited()
    titles.assert_not_awaited()
    uow.articles.bulk_create.assert_called_once()
    assert caplog.text.count("legacy clustering disabled") == 1


@pytest.mark.asyncio
async def test_enabled_cycle_runs_clustering_as_before(monkeypatch, caplog):
    uow, model, embeddings, clustering, titles = _patch_cycle(monkeypatch, enabled=True)

    with caplog.at_level(logging.INFO):
        await process_module.process(None, embeddings, model)

    clustering.assert_awaited_once_with(uow, model)
    titles.assert_not_awaited()
    uow.articles.bulk_create.assert_called_once()
    assert "legacy clustering disabled" not in caplog.text
