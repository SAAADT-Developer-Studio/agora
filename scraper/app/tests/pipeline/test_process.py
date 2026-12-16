from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from importlib import import_module
from unittest.mock import AsyncMock, Mock

import pytest

from app.pipeline import images
from app.pipeline.analyzer import ArticleAnalysis
from app.providers.news_provider import ArticleMetadata, ExtractedArticle
from database.dedup import (
    REASON_CANONICAL_URL,
    REASON_CONTENT,
    REASON_EMBEDDING,
    REASON_TITLE,
)
from database.repositories import RecentDedupArticle


process_module = import_module("app.pipeline.process")

FEED_IMAGE = "https://example.com/feed.jpg"
ARTICLE_IMAGE = "https://example.com/article.jpg"
STOCK_IMAGE = "https://example.com/stock.jpg"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def _make_uow(
    *,
    known_urls: set[str] | None = None,
    recent_rows: list[RecentDedupArticle] | None = None,
    next_id: int = 100,
):
    uow = Mock()
    uow.articles.get_known_urls.return_value = known_urls or set()
    uow.articles.get_recent_for_dedup.return_value = recent_rows or []
    created: list = []

    def bulk_create(items):
        created.extend(items)

    def flush():
        nonlocal next_id
        for item in created:
            if getattr(item, "id", None) is None:
                item.id = next_id
                next_id += 1

    uow.articles.bulk_create.side_effect = bulk_create
    uow.session.flush.side_effect = flush
    return uow, created


def _make_analysis(summary: str) -> ArticleAnalysis:
    return ArticleAnalysis.model_validate(
        dict(
            summary=summary,
            rank=6,
            categories=["politika"],
            stock_image_search="parliament",
            is_paywalled=False,
            mentions_minors=False,
        )
    )


def _long_body(seed: str, count: int = 120) -> str:
    return " ".join(f"{seed}beseda{i}" for i in range(count))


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
    uow, _ = _make_uow()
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


@pytest.mark.asyncio
async def test_process_deduplicates_exact_and_canonical_urls_before_extraction(monkeypatch):
    provider = process_module.PROVIDERS[0].key
    existing_db = RecentDedupArticle(
        id=42,
        url="https://example.com/already-saved",
        news_provider_key=provider,
        title="Obstoječi članek o davkih",
        deck=None,
        summary="Povzetek",
        content=_long_body("davki"),
        embedding=[1.0, 0.0],
        published_at=NOW - timedelta(hours=1),
    )
    metadatas = [
        # Tracking-param duplicate of existing DB article.
        ArticleMetadata(
            link="https://www.example.com/already-saved?utm_source=rss#top",
            provider_key=provider,
            title="Obstoječi članek o davkih",
            published_at=NOW,
            image_urls=[],
        ),
        # Same exact URL repeated across two feeds in the same batch.
        ArticleMetadata(
            link="https://example.com/fresh-article",
            provider_key=provider,
            title="Povsem nova novica o prometu v Ljubljani",
            published_at=NOW,
            image_urls=[],
        ),
        ArticleMetadata(
            link="https://example.com/fresh-article",
            provider_key=provider,
            title="Povsem nova novica o prometu v Ljubljani",
            published_at=NOW,
            image_urls=[],
        ),
        # Tracking-param duplicate of the fresh article in the same batch.
        ArticleMetadata(
            link="https://example.com/fresh-article?fbclid=xyz",
            provider_key=provider,
            title="Povsem nova novica o prometu v Ljubljani",
            published_at=NOW,
            image_urls=[],
        ),
    ]
    extracted = ExtractedArticle(
        url="https://example.com/fresh-article",
        title="Povsem nova novica o prometu v Ljubljani",
        content=_long_body("promet"),
        image_urls=[ARTICLE_IMAGE],
    )
    analysis = _make_analysis("Povzetek nove novice o prometu.")
    model = Mock()
    structured = model.bind.return_value.with_structured_output.return_value
    structured.abatch = AsyncMock(return_value=[analysis])
    embeddings = Mock(aembed_documents=AsyncMock(return_value=[[0.0, 1.0]]))
    extract_mock = AsyncMock(return_value=extracted)
    uow, created = _make_uow(recent_rows=[existing_db])

    monkeypatch.setattr(process_module, "database_session", lambda: nullcontext(uow))
    monkeypatch.setattr(process_module, "discover_articles", AsyncMock(return_value=metadatas))
    monkeypatch.setattr(process_module, "extract_article", extract_mock)
    monkeypatch.setattr(process_module, "run_clustering", AsyncMock())

    await process_module.process(None, embeddings, model)

    assert extract_mock.await_count == 1
    assert [a.url for a in created] == ["https://example.com/fresh-article"]

    uow.articles.record_duplicates.assert_called_once()
    recorded = uow.articles.record_duplicates.call_args.args[0]
    by_url = {dup.url: dup for dup in recorded}
    assert by_url["https://www.example.com/already-saved?utm_source=rss#top"].canonical_article_id == 42
    assert by_url["https://www.example.com/already-saved?utm_source=rss#top"].reason == REASON_CANONICAL_URL
    assert by_url["https://example.com/fresh-article?fbclid=xyz"].canonical_article_id == created[0].id
    assert by_url["https://example.com/fresh-article?fbclid=xyz"].reason == REASON_CANONICAL_URL


@pytest.mark.asyncio
async def test_process_skips_stage1_content_duplicate_before_llm_analysis(monkeypatch):
    provider = process_module.PROVIDERS[0].key
    body = _long_body("vlada", count=140)
    existing_db = RecentDedupArticle(
        id=77,
        url="https://example.com/original",
        news_provider_key=provider,
        title="Vlada potrdila spremembe zakona o zdravstvu",
        deck=None,
        summary="Vlada je potrdila spremembe zakona.",
        content=body,
        embedding=[1.0, 0.0],
        published_at=NOW - timedelta(hours=2),
    )
    duplicate_meta = ArticleMetadata(
        link="https://example.com/reposted-with-new-slug",
        provider_key=provider,
        title="Vlada potrdila spremembe zakona o zdravstvu (DOPOLNJENO)",
        published_at=NOW,
        image_urls=[],
    )
    extracted = ExtractedArticle(
        url=duplicate_meta.link,
        title=duplicate_meta.title,
        content=body + " " + _long_body("dodatek", count=10),
        image_urls=[],
    )
    model = Mock()
    structured = model.bind.return_value.with_structured_output.return_value
    structured.abatch = AsyncMock()
    embeddings = Mock(aembed_documents=AsyncMock())
    uow, created = _make_uow(recent_rows=[existing_db])

    monkeypatch.setattr(process_module, "database_session", lambda: nullcontext(uow))
    monkeypatch.setattr(
        process_module, "discover_articles", AsyncMock(return_value=[duplicate_meta])
    )
    monkeypatch.setattr(process_module, "extract_article", AsyncMock(return_value=extracted))
    monkeypatch.setattr(process_module, "run_clustering", AsyncMock())

    await process_module.process(None, embeddings, model)

    assert created == []
    structured.abatch.assert_not_awaited()
    embeddings.aembed_documents.assert_not_awaited()
    uow.articles.record_duplicates.assert_called_once()
    [recorded] = uow.articles.record_duplicates.call_args.args[0]
    assert recorded.url == duplicate_meta.link
    assert recorded.canonical_article_id == 77
    assert recorded.reason == REASON_CONTENT


@pytest.mark.asyncio
async def test_process_skips_stage2_embedding_near_duplicate_and_keeps_cross_provider(monkeypatch):
    provider_a = process_module.PROVIDERS[0].key
    provider_b = process_module.PROVIDERS[1].key
    existing_db = RecentDedupArticle(
        id=88,
        url="https://provider-a.si/sta-original",
        news_provider_key=provider_a,
        title="Vlada sprejela spremembe davčne zakonodaje",
        deck=None,
        summary="Vlada je sprejela spremembe davčne zakonodaje za prihodnje leto.",
        content=None,
        embedding=[1.0, 0.0],
        published_at=NOW - timedelta(hours=1),
    )
    # Same provider, rewritten title, no extracted body (e.g. STA), very close embedding.
    near_dup_meta = ArticleMetadata(
        link="https://provider-a.si/sta-rewritten",
        provider_key=provider_a,
        title="Davčne spremembe dobile zeleno luč izvršne oblasti",
        summary="Kabinet je potrdil spremembe davčnih predpisov.",
        published_at=NOW,
        image_urls=[],
    )
    # Different provider with the exact same article — must be kept!
    other_provider_meta = ArticleMetadata(
        link="https://provider-b.si/sta-syndicated",
        provider_key=provider_b,
        title="Vlada sprejela spremembe davčne zakonodaje",
        summary="Vlada je sprejela spremembe davčne zakonodaje za prihodnje leto.",
        published_at=NOW,
        image_urls=[FEED_IMAGE],
    )
    analyses = [
        _make_analysis("Vlada je potrdila spremembe davčne zakonodaje za prihodnje leto."),
        _make_analysis("Vlada je sprejela spremembe davčne zakonodaje za prihodnje leto."),
    ]
    model = Mock()
    structured = model.bind.return_value.with_structured_output.return_value
    structured.abatch = AsyncMock(return_value=analyses)
    # Near-duplicate embeds at cosine ~0.999 with existing_db; other provider also 1.0 but different provider.
    embeddings = Mock(aembed_documents=AsyncMock(return_value=[[0.999, 0.044], [1.0, 0.0]]))
    uow, created = _make_uow(recent_rows=[existing_db])

    monkeypatch.setattr(process_module, "database_session", lambda: nullcontext(uow))
    monkeypatch.setattr(
        process_module,
        "discover_articles",
        AsyncMock(return_value=[near_dup_meta, other_provider_meta]),
    )
    monkeypatch.setattr(process_module, "extract_article", AsyncMock(return_value=None))
    monkeypatch.setattr(process_module, "run_clustering", AsyncMock())
    monkeypatch.setattr(images, "search_pexels_image", AsyncMock(return_value=None))

    await process_module.process(None, embeddings, model)

    assert [a.url for a in created] == ["https://provider-b.si/sta-syndicated"]
    uow.articles.record_duplicates.assert_called_once()
    [recorded] = uow.articles.record_duplicates.call_args.args[0]
    assert recorded.url == "https://provider-a.si/sta-rewritten"
    assert recorded.canonical_article_id == 88
    assert recorded.reason == REASON_EMBEDDING


@pytest.mark.asyncio
async def test_process_does_not_lock_out_batch_duplicate_if_canonical_analysis_fails(monkeypatch):
    provider = process_module.PROVIDERS[0].key
    meta_a = ArticleMetadata(
        link="https://example.com/a",
        provider_key=provider,
        title="Vlada potrdila predlog novega zakona o zdravstvu",
        published_at=NOW - timedelta(minutes=5),
        image_urls=[],
    )
    meta_b = ArticleMetadata(
        link="https://example.com/b",
        provider_key=provider,
        title="Vlada potrdila predlog novega zakona o zdravstvu (VIDEO)",
        published_at=NOW,
        image_urls=[],
    )
    model = Mock()
    structured = model.bind.return_value.with_structured_output.return_value
    structured.abatch = AsyncMock(return_value=[None])
    embeddings = Mock(aembed_documents=AsyncMock())
    uow, created = _make_uow()

    monkeypatch.setattr(process_module, "database_session", lambda: nullcontext(uow))
    monkeypatch.setattr(
        process_module, "discover_articles", AsyncMock(return_value=[meta_a, meta_b])
    )
    monkeypatch.setattr(process_module, "extract_article", AsyncMock(return_value=None))
    monkeypatch.setattr(process_module, "run_clustering", AsyncMock())

    await process_module.process(None, embeddings, model)

    assert created == []
    # Since meta_a failed analysis and was not saved, meta_b must not be recorded as a duplicate.
    uow.articles.record_duplicates.assert_not_called()


def test_resolve_duplicates_handles_transitive_batch_to_db_chain():
    pending = [
        process_module._PendingDuplicate(
            url="https://example.com/c",
            news_provider_key="rtv",
            canonical_article_id=None,
            canonical_url="https://example.com/b",
            reason=REASON_TITLE,
            similarity=1.0,
        ),
        process_module._PendingDuplicate(
            url="https://example.com/b",
            news_provider_key="rtv",
            canonical_article_id=55,
            canonical_url="https://example.com/a",
            reason=REASON_EMBEDDING,
            similarity=0.97,
        ),
    ]
    resolved = process_module._resolve_duplicates(pending, saved_ids_by_url={})
    assert {(row.url, row.canonical_article_id) for row in resolved} == {
        ("https://example.com/b", 55),
        ("https://example.com/c", 55),
    }
