import asyncio
import time
import logging
from datetime import datetime, timezone
from typing import cast
from langchain_core.embeddings import Embeddings
from langchain.chat_models import BaseChatModel
from tenacity import retry, stop_after_attempt, wait_exponential

from app.pipeline.discover_articles import discover_articles
from app.pipeline.analyzer import (
    analyze_articles,
    generate_embeddings,
    ArticleAnalysis,
    normalize_categories,
)
from app.pipeline.images import search_stock_images
from app.providers.news_provider import ExtractedArticle, ArticleMetadata, NewsProvider
from app.providers.fetch_guard import FetchSuppressed
from app.providers.providers import PROVIDERS
from database.schema import Article
from database.unit_of_work import UnitOfWork, database_session
from app import config
from app.services import ArticleService
from app.utils.concurrency import run_concurrently_with_limit


async def run_clustering(uow: UnitOfWork, model: BaseChatModel) -> None:
    # Imported here, not at module top: app.clusterer pulls in hdbscan, umap,
    # numba, pandas and scikit-learn (~400 MB RSS). The legacy pass is off by
    # default, so most processes never need them.
    from app.clusterer.run_clustering import run_clustering as _run_clustering

    await _run_clustering(uow, model)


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
        existing_urls = uow.articles.get_by_urls(article_urls)

        new_article_metadatas: list[ArticleMetadata] = [
            article_metadata
            for article_metadata in article_metadatas
            if article_metadata.link not in existing_urls
        ]

        logging.info(f"Found {len(new_article_metadatas)} new articles")

        tasks = [
            extract_article(article_metadata, providers_map[article_metadata.provider_key])
            for article_metadata in new_article_metadatas
        ]
        extracted_articles, _ = await run_concurrently_with_limit(tasks, limit=4)

        article_analyses = await analyze_articles(
            new_article_metadatas, extracted_articles, analysis_model
        )

        successful_indices = [i for i, a in enumerate(article_analyses) if a is not None]
        failed_analyses = len(article_analyses) - len(successful_indices)
        if failed_analyses:
            logging.warning(
                "analysis failed %d/%d",
                failed_analyses,
                len(article_analyses),
            )

        s_metadatas = [new_article_metadatas[i] for i in successful_indices]
        s_extracted = [extracted_articles[i] for i in successful_indices]
        s_analyses = cast(list[ArticleAnalysis], [article_analyses[i] for i in successful_indices])

        articles_embeddings, stock_image_urls = await asyncio.gather(
            generate_embeddings(s_metadatas, s_analyses, embeddings),
            search_stock_images(s_metadatas, s_extracted, s_analyses),
        )

        articles: list[Article] = []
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
            image_urls = []
            if article_analysis.mentions_minors is not True:
                image_urls = (
                    extracted_article.image_urls if extracted_article else []
                ) + article_metadata.image_urls
            if not image_urls and stock_image_url:
                image_urls = [stock_image_url]

            article = Article(
                url=article_metadata.link,
                title=article_metadata.title
                or (extracted_article.title if extracted_article else ""),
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
                categories=normalize_categories(article_analysis.categories),
                is_paywalled=article_analysis.is_paywalled,
            )
            logging.debug("prepared article %s", article_metadata.link)
            articles.append(article)

        ArticleService.bulk_create_articles(articles, uow)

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
