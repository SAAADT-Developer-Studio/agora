import asyncio
import dotenv
import logging
import argparse
import openai
from langchain.chat_models import BaseChatModel
from langchain_core.embeddings import Embeddings
from langchain_openai import OpenAIEmbeddings

from app.services import NewsProviderService
from app.pipeline import process
from app.providers.providers import PROVIDERS
from app import config
from app.openrouter import create_openrouter_chat_model

import httpx


async def main() -> None:
    dotenv.load_dotenv(dotenv.find_dotenv())
    logging.basicConfig(level=logging.INFO)

    parser = argparse.ArgumentParser(description="Article Scraper")

    parser.add_argument(
        "--providers",
        type=lambda s: s.split(","),
        help="Comma-separated list of providers (e.g., provider1,provider2,provider3)",
    )

    args = parser.parse_args()

    providers: list[str] | None = args.providers

    NewsProviderService.sync_providers(PROVIDERS)
    log_fetch_settings()

    # TODO: implement recovering from a checkpoint timestamp
    # in case the scraper crashes, so we don't miss any articles

    # Keep track of background cache population tasks
    background_tasks = set()

    # Build the API clients once. A new OpenAIEmbeddings per cycle opened a new
    # AsyncOpenAI client and httpx connection pool every 10 minutes and never
    # closed it. We own the embeddings pool so it is closed on shutdown. The chat
    # model uses langchain-openai's process-wide cached httpx client.
    async with openai.DefaultAsyncHttpxClient() as embeddings_http_client:
        embeddings = OpenAIEmbeddings(
            model="text-embedding-3-small",
            dimensions=768,
            http_async_client=embeddings_http_client,
        )
        analysis_model = create_openrouter_chat_model()

        try:
            while True:
                cache_task = await run(providers, embeddings, analysis_model)
                # Keep reference to prevent task from being garbage collected
                background_tasks.add(cache_task)
                cache_task.add_done_callback(background_tasks.discard)

                await asyncio.sleep(10 * 60)  # 10 minutes
        except KeyboardInterrupt:
            logging.info("Shutting down...")


def log_fetch_settings() -> None:
    known = {provider.key for provider in PROVIDERS}
    for name, keys in (
        ("SCRAPER_DISABLED_PROVIDERS", config.SCRAPER_DISABLED_PROVIDERS),
        ("SCRAPER_PROXY_PROVIDERS", config.SCRAPER_PROXY_PROVIDERS),
    ):
        unknown = sorted(keys - known)
        if unknown:
            logging.warning(f"{name} has unknown provider keys: {', '.join(unknown)}")
    if config.SCRAPER_DISABLED_PROVIDERS:
        logging.info(f"Disabled providers: {', '.join(sorted(config.SCRAPER_DISABLED_PROVIDERS))}")
    if config.SCRAPER_PROXY_PROVIDERS:
        if config.SCRAPER_PROXY_URL:
            logging.info(f"Proxy enabled for: {', '.join(sorted(config.SCRAPER_PROXY_PROVIDERS))}")
        else:
            logging.warning("SCRAPER_PROXY_PROVIDERS is set but SCRAPER_PROXY_URL is not")


async def run(
    providers: list[str] | None,
    embeddings: Embeddings,
    analysis_model: BaseChatModel,
) -> asyncio.Task:
    await process(
        providers=providers,
        embeddings=embeddings,
        analysis_model=analysis_model,
    )

    # Populate cache after processing - non-blocking with error handling
    return asyncio.create_task(populate_cache())


async def populate_cache() -> None:
    if config.APP_ENV == "development":
        logging.info("Skipping cache population in development environment")
        return
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            response = await client.post("https://vidik.si/api/populate-cache")
            response.raise_for_status()
            logging.info("Successfully populated cache")
    except httpx.TimeoutException:
        logging.error("Timeout while populating cache")
    except httpx.HTTPStatusError as e:
        logging.error(f"HTTP error while populating cache: {e.response.status_code}")
    except Exception as e:
        logging.error(f"Unexpected error while populating cache: {e}")


if __name__ == "__main__":
    asyncio.run(main())
