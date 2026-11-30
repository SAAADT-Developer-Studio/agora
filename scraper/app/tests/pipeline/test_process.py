from contextlib import nullcontext
from importlib import import_module
from unittest.mock import AsyncMock, Mock

import pytest

from app.pipeline import images
from app.pipeline.analyzer import ArticleAnalysis
from app.providers.news_provider import ArticleMetadata, ExtractedArticle


process_module = import_module("app.pipeline.process")

FEED_IMAGE = "https://example.com/feed.jpg"
ARTICLE_IMAGE = "https://example.com/article.jpg"
STOCK_IMAGE = "https://example.com/stock.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mentions_minors", "has_publisher_images", "pexels_result", "expected_images"),
    [
        (True, True, STOCK_IMAGE, [STOCK_IMAGE]),
        (True, False, STOCK_IMAGE, [STOCK_IMAGE]),
        (True, True, None, []),
        (None, True, STOCK_IMAGE, [ARTICLE_IMAGE, FEED_IMAGE]),
        (None, False, STOCK_IMAGE, [STOCK_IMAGE]),
        (False, True, STOCK_IMAGE, [ARTICLE_IMAGE, FEED_IMAGE]),
        (False, False, STOCK_IMAGE, [STOCK_IMAGE]),
    ],
)
async def test_process_article_images(
    monkeypatch, mentions_minors, has_publisher_images, pexels_result, expected_images
):
    title = "Tekmovanje osnovnošolcev" if mentions_minors else "Seja občinskega sveta"
    metadata = ArticleMetadata(
        link="https://example.com/news",
        provider_key=process_module.PROVIDERS[0].key,
        title=title,
        image_urls=[FEED_IMAGE] if has_publisher_images else [],
    )
    extracted = ExtractedArticle(
        url=metadata.link,
        title=title,
        content=title,
        image_urls=[ARTICLE_IMAGE] if has_publisher_images else [],
    )
    analysis_fields = dict(
        summary=title,
        rank=5,
        categories=["lokalno"],
        stock_image_search="local news",
        is_paywalled=False,
    )
    if mentions_minors is not None:
        analysis_fields["mentions_minors"] = mentions_minors
    analysis = ArticleAnalysis.model_validate(analysis_fields)
    model = Mock()
    structured = model.bind.return_value.with_structured_output.return_value
    structured.abatch = AsyncMock(return_value=[analysis])
    embeddings = Mock(aembed_documents=AsyncMock(return_value=[[0.1]]))
    uow = Mock()
    uow.articles.get_by_urls.return_value = set()
    search_pexels = AsyncMock(return_value=pexels_result)

    monkeypatch.setattr(process_module, "database_session", lambda: nullcontext(uow))
    monkeypatch.setattr(process_module, "discover_articles", AsyncMock(return_value=[metadata]))
    monkeypatch.setattr(process_module, "extract_article", AsyncMock(return_value=extracted))
    monkeypatch.setattr(process_module, "run_clustering", AsyncMock())
    monkeypatch.setattr(images, "search_pexels_image", search_pexels)

    await process_module.process(None, embeddings, model)

    uow.articles.bulk_create.assert_called_once()
    [article] = uow.articles.bulk_create.call_args.args[0]
    assert article.image_urls == expected_images
    assert article.summary == analysis.summary
    if mentions_minors is True or not has_publisher_images:
        search_pexels.assert_awaited_once_with(analysis.stock_image_search)
    else:
        search_pexels.assert_not_awaited()
