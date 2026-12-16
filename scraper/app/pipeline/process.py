import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import cast

from langchain.chat_models import BaseChatModel
from langchain_core.embeddings import Embeddings
from tenacity import retry, stop_after_attempt, wait_exponential

from app import config
from app.pipeline.analyzer import (
    ArticleAnalysis,
    analyze_articles,
    generate_embeddings,
)
from app.pipeline.discover_articles import discover_articles
from app.pipeline.images import search_stock_images
from app.providers.fetch_guard import FetchSuppressed
from app.providers.news_provider import ArticleMetadata, ExtractedArticle, NewsProvider
from app.providers.providers import PROVIDERS
from app.services import ArticleService
from app.utils.concurrency import run_concurrently_with_limit
from database.dedup import (
    DEDUP_WINDOW_DAYS,
    REASON_CANONICAL_URL,
    DedupArticle,
    DedupIndex,
    canonicalize_url,
    find_duplicate_across,
    make_fingerprint,
)
from database.schema import Article, ArticleDuplicate
from database.unit_of_work import UnitOfWork, database_session


async def run_clustering(uow: UnitOfWork, model: BaseChatModel) -> None:
    # Imported here, not at module top: app.clusterer pulls in hdbscan, umap,
    # numba, pandas and scikit-learn (~400 MB RSS). The legacy pass is off by
    # default, so most processes never need them.
    from app.clusterer.run_clustering import run_clustering as _run_clustering

    await _run_clustering(uow, model)


@dataclass(frozen=True)
class _PendingDuplicate:
    url: str
    news_provider_key: str
    canonical_article_id: int | None
    canonical_url: str
    reason: str
    similarity: float | None


def _resolve_duplicates(
    pending: list[_PendingDuplicate],
    saved_ids_by_url: dict[str, int],
) -> list[ArticleDuplicate]:
    """Resolve pending duplicate links (including transitive batch chains) into DB rows."""
    parent_by_url: dict[str, _PendingDuplicate] = {item.url: item for item in pending}

    def resolve_id(item: _PendingDuplicate) -> int | None:
        visited: set[str] = {item.url}
        current: _PendingDuplicate | None = item
        while current is not None:
            if current.canonical_article_id is not None:
                return current.canonical_article_id
            saved_id = saved_ids_by_url.get(current.canonical_url)
            if saved_id is not None:
                return saved_id
            if current.canonical_url in visited:
                return None
            visited.add(current.canonical_url)
            current = parent_by_url.get(current.canonical_url)
        return None

    resolved: list[ArticleDuplicate] = []
    seen_urls: set[str] = set()
    for item in pending:
        if item.url in seen_urls or item.url in saved_ids_by_url:
            continue
        canonical_id = resolve_id(item)
        if canonical_id is None:
            continue
        seen_urls.add(item.url)
        resolved.append(
            ArticleDuplicate(
                url=item.url,
                canonical_article_id=canonical_id,
                news_provider_key=item.news_provider_key,
                reason=item.reason,
                similarity=item.similarity,
            )
        )
    return resolved


def _dedup_article_from_db(row) -> DedupArticle:
    return DedupArticle(
        article_id=row.id,
        url=row.url,
        provider_key=row.news_provider_key,
        title=row.title,
        deck=row.deck,
        summary=row.summary,
        content=row.content,
        embedding=row.embedding,
        published_at=row.published_at,
    )


def _batch_sort_key(
    pair: tuple[ArticleMetadata, ExtractedArticle | None],
) -> tuple[float, int]:
    metadata, extracted = pair
    content_len = len(extracted.content) if extracted and extracted.content else 0
    return (metadata.published_at.timestamp(), -content_len)


async def process(
    providers: list[str] | None,
    embeddings: Embeddings,
    analysis_model: BaseChatModel,
):
    start_time = time.perf_counter()
    article_metadatas = await discover_articles(providers)
    first_seen_at = datetime.now(timezone.utc)

    providers_map = {provider.key: provider for provider in PROVIDERS}

    with database_session() as uow:
        article_urls = [article_metadata.link for article_metadata in article_metadatas]
        known_urls = uow.articles.get_known_urls(article_urls)

        # Drop already-stored / already-suppressed URLs and intra-batch exact URL duplicates
        # (e.g. providers publishing the same item across multiple RSS feeds).
        seen_batch_urls: set[str] = set()
        new_article_metadatas: list[ArticleMetadata] = []
        for article_metadata in article_metadatas:
            if article_metadata.link in known_urls or article_metadata.link in seen_batch_urls:
                continue
            seen_batch_urls.add(article_metadata.link)
            new_article_metadatas.append(article_metadata)

        logging.info(f"Found {len(new_article_metadatas)} new articles")

        pending_duplicates: list[_PendingDuplicate] = []
        db_index = DedupIndex()

        if new_article_metadatas:
            since = first_seen_at - timedelta(days=DEDUP_WINDOW_DAYS)
            active_providers = sorted({m.provider_key for m in new_article_metadatas})
            recent_rows = uow.articles.get_recent_for_dedup(
                since, provider_keys=active_providers
            )
            for row in recent_rows:
                db_index.add(_dedup_article_from_db(row))
            del recent_rows

        # Pre-extraction canonical URL deduplication (tracking params, http/https, www, fragments).
        batch_canonical_urls: dict[tuple[str, str], str] = {}
        to_extract: list[ArticleMetadata] = []
        for article_metadata in new_article_metadatas:
            match = db_index.find_canonical_url_duplicate(
                article_metadata.provider_key, article_metadata.link
            )
            if match is not None:
                logging.info(
                    "Skipping duplicate article (%s) [%s] %s -> %s",
                    match.reason,
                    article_metadata.provider_key,
                    article_metadata.link,
                    match.canonical_url,
                )
                pending_duplicates.append(
                    _PendingDuplicate(
                        url=article_metadata.link,
                        news_provider_key=article_metadata.provider_key,
                        canonical_article_id=match.canonical_article_id,
                        canonical_url=match.canonical_url,
                        reason=match.reason,
                        similarity=match.similarity,
                    )
                )
                continue
            canonical = canonicalize_url(article_metadata.link)
            url_key = (article_metadata.provider_key, canonical)
            if canonical and url_key in batch_canonical_urls:
                canonical_url = batch_canonical_urls[url_key]
                logging.info(
                    "Skipping duplicate article (%s) [%s] %s -> %s",
                    REASON_CANONICAL_URL,
                    article_metadata.provider_key,
                    article_metadata.link,
                    canonical_url,
                )
                pending_duplicates.append(
                    _PendingDuplicate(
                        url=article_metadata.link,
                        news_provider_key=article_metadata.provider_key,
                        canonical_article_id=None,
                        canonical_url=canonical_url,
                        reason=REASON_CANONICAL_URL,
                        similarity=1.0,
                    )
                )
                continue
            if canonical:
                batch_canonical_urls[url_key] = article_metadata.link
            to_extract.append(article_metadata)
        del batch_canonical_urls

        tasks = [
            extract_article(article_metadata, providers_map[article_metadata.provider_key])
            for article_metadata in to_extract
        ]
        extracted_articles, _ = await run_concurrently_with_limit(tasks, limit=4)

        # Stage 1 (pre-LLM): deduplicate by body shingles and normalized title/lead
        # before spending LLM analysis, embedding, or stock-image calls.
        stage1_batch_index = DedupIndex()
        stage1_metadatas: list[ArticleMetadata] = []
        stage1_extracted: list[ExtractedArticle | None] = []
        for article_metadata, extracted_article in sorted(
            zip(to_extract, extracted_articles), key=_batch_sort_key
        ):
            title = article_metadata.title or (
                extracted_article.title if extracted_article else ""
            )
            fp = make_fingerprint(
                DedupArticle(
                    article_id=None,
                    url=article_metadata.link,
                    provider_key=article_metadata.provider_key,
                    title=title,
                    deck=extracted_article.deck if extracted_article else None,
                    summary=article_metadata.summary,
                    content=extracted_article.content if extracted_article else None,
                    embedding=None,
                    published_at=article_metadata.published_at,
                )
            )
            match = find_duplicate_across(fp, db_index, stage1_batch_index)
            if match is not None:
                logging.info(
                    "Skipping duplicate article (%s, sim=%.3f) [%s] %s -> %s",
                    match.reason,
                    match.similarity,
                    article_metadata.provider_key,
                    article_metadata.link,
                    match.canonical_url,
                )
                pending_duplicates.append(
                    _PendingDuplicate(
                        url=article_metadata.link,
                        news_provider_key=article_metadata.provider_key,
                        canonical_article_id=match.canonical_article_id,
                        canonical_url=match.canonical_url,
                        reason=match.reason,
                        similarity=match.similarity,
                    )
                )
                continue
            stage1_batch_index.add_fingerprint(fp)
            stage1_metadatas.append(article_metadata)
            stage1_extracted.append(extracted_article)
        del stage1_batch_index

        articles: list[Article] = []
        if stage1_metadatas:
            article_analyses = await analyze_articles(
                stage1_metadatas, stage1_extracted, analysis_model
            )

            successful_indices = [i for i, a in enumerate(article_analyses) if a is not None]
            failed_analyses = len(article_analyses) - len(successful_indices)
            if failed_analyses:
                logging.warning(
                    "analysis failed %d/%d",
                    failed_analyses,
                    len(article_analyses),
                )

            s_metadatas = [stage1_metadatas[i] for i in successful_indices]
            s_extracted = [stage1_extracted[i] for i in successful_indices]
            s_analyses = cast(
                list[ArticleAnalysis], [article_analyses[i] for i in successful_indices]
            )

            if s_metadatas:
                articles_embeddings, stock_image_urls = await asyncio.gather(
                    generate_embeddings(s_metadatas, s_analyses, embeddings),
                    search_stock_images(s_metadatas, s_extracted, s_analyses),
                )

                # Stage 2 (post-embedding): catch near-duplicates with rewritten headlines
                # or missing bodies (e.g. STA, paywalled teasers) using semantic similarity.
                stage2_batch_index = DedupIndex()
                for (
                    article_metadata,
                    extracted_article,
                    article_analysis,
                    embedding,
                    stock_image_url,
                ) in zip(
                    s_metadatas,
                    s_extracted,
                    s_analyses,
                    articles_embeddings,
                    stock_image_urls,
                ):
                    title = article_metadata.title or (
                        extracted_article.title if extracted_article else ""
                    )
                    fp = make_fingerprint(
                        DedupArticle(
                            article_id=None,
                            url=article_metadata.link,
                            provider_key=article_metadata.provider_key,
                            title=title,
                            deck=extracted_article.deck if extracted_article else None,
                            summary=article_analysis.summary,
                            content=extracted_article.content if extracted_article else None,
                            embedding=embedding,
                            published_at=article_metadata.published_at,
                        )
                    )
                    match = find_duplicate_across(fp, db_index, stage2_batch_index)
                    if match is not None:
                        logging.info(
                            "Skipping near-duplicate article (%s, sim=%.3f) [%s] %s -> %s",
                            match.reason,
                            match.similarity,
                            article_metadata.provider_key,
                            article_metadata.link,
                            match.canonical_url,
                        )
                        pending_duplicates.append(
                            _PendingDuplicate(
                                url=article_metadata.link,
                                news_provider_key=article_metadata.provider_key,
                                canonical_article_id=match.canonical_article_id,
                                canonical_url=match.canonical_url,
                                reason=match.reason,
                                similarity=match.similarity,
                            )
                        )
                        continue
                    stage2_batch_index.add_fingerprint(fp)

                    image_urls = []
                    if article_analysis.mentions_minors is not True:
                        image_urls = (
                            extracted_article.image_urls if extracted_article else []
                        ) + article_metadata.image_urls
                    if not image_urls and stock_image_url:
                        image_urls = [stock_image_url]

                    article = Article(
                        url=article_metadata.link,
                        title=title,
                        author=extracted_article.author if extracted_article else None,
                        deck=extracted_article.deck if extracted_article else None,
                        content=extracted_article.content if extracted_article else None,
                        summary=article_analysis.summary,
                        llm_rank=article_analysis.rank,
                        published_at=article_metadata.published_at,
                        first_seen_at=first_seen_at,
                        embedding=embedding,
                        news_provider_key=article_metadata.provider_key,
                        image_urls=image_urls,
                        categories=article_analysis.categories[:3],
                        is_paywalled=article_analysis.is_paywalled,
                    )
                    logging.debug("prepared article %s", article_metadata.link)
                    articles.append(article)
                del stage2_batch_index

        ArticleService.bulk_create_articles(articles, uow)
        uow.session.flush()

        saved_ids_by_url = {
            article.url: article.id
            for article in articles
            if getattr(article, "id", None) is not None
        }
        duplicate_rows = _resolve_duplicates(pending_duplicates, saved_ids_by_url)
        if duplicate_rows:
            uow.articles.record_duplicates(duplicate_rows)
            logging.info("Recorded %d suppressed duplicate article URL(s)", len(duplicate_rows))

        uow.commit()
        uow.session.flush()

        if config.LEGACY_CLUSTERING_ENABLED:
            await run_clustering(uow, analysis_model)
        else:
            logging.info("legacy clustering disabled")

        end_time = time.perf_counter()
        logging.info(
            f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Successfully processed {len(articles)} new articles in {(end_time - start_time):.3f} seconds!"
        )


@retry(
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=1, min=1, max=10),
)
async def extract_article(
    article_metadata: ArticleMetadata, provider: NewsProvider
) -> ExtractedArticle | None:
    logging.info(f"Extracting article: {article_metadata.link}")
    try:
        return await provider.extract_article(article_metadata.link)
    except FetchSuppressed:
        # Blocked, rate limited, or failed after retries; already logged.
        # The article still goes on with its RSS title and summary.
        return None
    except Exception as e:
        logging.error(f"Error extracting article from {article_metadata.link}: {e}")
        return None
