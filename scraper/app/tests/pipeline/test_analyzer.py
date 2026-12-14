from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import config
from app.pipeline.analyzer import (
    CATEGORY_DEFINITIONS, analyze_articles, category_guide, normalize_categories,
)
from app.providers.news_provider import ArticleMetadata


@pytest.mark.asyncio
async def test_analyze_articles_binds_max_tokens():
    structured = MagicMock()
    structured.abatch = AsyncMock(return_value=[])
    model = MagicMock()
    model.bind.return_value = model
    model.with_structured_output.return_value = structured

    results = await analyze_articles([], [], model)

    assert results == []
    model.bind.assert_called_once_with(max_tokens=1000)
    model.with_structured_output.assert_called_once()


def _capture_prompt_model():
    structured = MagicMock()
    structured.abatch = AsyncMock(return_value=[None])
    model = MagicMock()
    model.bind.return_value = model
    model.with_structured_output.return_value = structured
    return model, structured


def test_every_category_has_a_definition():
    assert set(CATEGORY_DEFINITIONS) == {category.key for category in config.CATEGORIES}


def test_category_guide_scopes_lokalno_to_slovenia_and_routes_disasters():
    guide = category_guide()
    for category in config.CATEGORIES:
        assert f"- {category.key}: " in guide
    assert "'lokalno' means Slovenia only" in guide
    assert "Foreign news has no category of its own" in guide
    assert "Disasters and accidents" in guide and "go in 'okolje'" in guide
    assert "Use 'kriminal' only if the article reports a suspected crime" in guide


@pytest.mark.asyncio
@pytest.mark.parametrize("title", [
    "Plaz na Tirolskem zasul skupino turnih smučarjev",  # cluster 23985
    "Makak v japonskem živalskem vrtu",  # cluster 23516
    "Eksplozija v Bariču: več mrtvih",  # cluster 23806
])
async def test_prompt_for_foreign_and_disaster_stories_carries_category_rules(title):
    model, structured = _capture_prompt_model()
    metadata = ArticleMetadata(
        title=title, link="https://example.test/a", provider_key="test", image_urls=[],
        published_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )

    await analyze_articles([metadata], [None], model)

    prompt = structured.abatch.call_args.kwargs["inputs"][0]
    assert category_guide() in prompt
    assert f"Title: {title}" in prompt
    assert "local news" not in prompt


def test_normalize_categories_drops_unknown_keys_and_duplicates():
    assert normalize_categories(["Okolje", "svet", "okolje", "nesrece", "politika", "kriminal", "sport"]) == [
        "okolje", "politika", "kriminal",
    ]
    assert normalize_categories(["svet"]) == []
