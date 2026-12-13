from abc import ABC, abstractmethod
import httpx
import feedparser
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
import logging
from pydantic import BaseModel, Field
from readability import parse
import app.config as config
from app.providers.fetch_guard import FETCH_GUARD, FetchSuppressed


# Cloudflare rejects the scraper's old Chrome/91 user agent. Keep this aligned
# with current desktop Chrome.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8,"
        "application/signed-exchange;v=b3;q=0.7"
    ),
    "Accept-Language": "sl-SI,sl;q=0.9,en;q=0.8",
}

REQUEST_TIMEOUT = httpx.Timeout(20, connect=10)


@dataclass
class ArticleMetadata:
    """Metadata for an article."""

    link: str
    provider_key: str
    image_urls: list[str]
    title: str
    published_at: datetime = field(default_factory=datetime.now)
    summary: Optional[str] = None


class ExtractedArticle(BaseModel):
    """Class representing an article with its attributes."""

    url: str = Field(description="URL of the article")
    title: str = Field(description="Title of the article")
    author: str | None = Field(description="Author of the article", default=None)
    deck: str | None = Field(
        description="Deck of the article, a summary or brief description",
        default=None,
    )
    content: str = Field(description="Full content of the article")
    published_at: str | None = Field(
        description="Date when the article was published", default=None
    )
    image_urls: list[str] = Field(description="List of image URLs in the article", default=[])


class NewsProvider(ABC):
    """Abstract base class for news providers."""

    def __init__(
        self,
        key: str,
        name: str,
        url: str,
        rss_feeds: list[str],
        rss_date_format: str = "%a, %d %b %Y %H:%M:%S %z",
        rank: int = 0,
        bias_rating: Optional[str] = None,
        time_window: Optional[config.TimeDict] = None,  # how far back to process rss articles
    ):
        self.key = key
        self.name = name
        self.url = url
        self.rss_feeds = rss_feeds
        self.rss_date_format = rss_date_format
        self.rank = rank
        self.bias_rating = bias_rating
        self.time_window = time_window

    @property
    def uses_proxy(self) -> bool:
        return bool(config.SCRAPER_PROXY_URL) and self.key in config.SCRAPER_PROXY_PROVIDERS

    def http_client(self) -> httpx.AsyncClient:
        """Client for this provider's requests, through the proxy when configured."""
        if self.uses_proxy:
            return httpx.AsyncClient(proxy=config.SCRAPER_PROXY_URL)
        return httpx.AsyncClient()

    async def fetch_articles(self) -> list[ArticleMetadata]:
        articles: list[ArticleMetadata] = []
        async with self.http_client() as client:
            for feed_url in self.rss_feeds:
                try:
                    articles.extend(await self.fetch_rss_feed(client, feed_url))
                except FetchSuppressed:
                    # Skipped or failed; the fetch guard already logged why.
                    continue
                except Exception as e:
                    logging.error(f"Error fetching RSS feed {feed_url}: {type(e).__name__}: {e!r}")
        return articles

    async def fetch_rss_feed(
        self, client: httpx.AsyncClient, feed_url: str
    ) -> list[ArticleMetadata]:
        client.follow_redirects = True
        response = await FETCH_GUARD.get(
            client,
            feed_url,
            headers=DEFAULT_HEADERS,
            timeout=REQUEST_TIMEOUT,
            what="RSS feed",
        )
        feed = feedparser.parse(response.text)

        articles = []
        for entry in feed["entries"]:
            articles.append(self.parse_rss_feed_entry(entry))
        return articles

    def parse_rss_feed_entry(self, entry: dict) -> ArticleMetadata:
        date = datetime.now()
        if "published" in entry:
            date = datetime.strptime(entry["published"], self.rss_date_format)
        entry["summary"] = entry.get("summary")
        image_urls = []
        try:
            image_urls = self.parse_rss_entry_image_urls(entry)
        except Exception as e:
            logging.error(f"Error extracting image URLs for {self.name}: {type(e).__name__}: {e!r}")

        return ArticleMetadata(
            title=entry["title"],
            link=self.get_link(entry["link"]).rstrip("/"),
            published_at=date,
            summary=entry["summary"],
            provider_key=self.key,
            image_urls=image_urls,
        )

    def parse_rss_entry_image_urls(self, entry: dict) -> list[str]:
        return [enclosure["href"] for enclosure in entry.get("enclosures", [])]

    def get_link(self, link: str) -> str:
        if link.startswith("http"):
            return link
        return f"{self.url}{link}"

    async def fetch_article_html(self, url: str) -> str:
        async with self.http_client() as client:
            client.follow_redirects = True
            response = await FETCH_GUARD.get(
                client,
                url,
                headers=DEFAULT_HEADERS,
                timeout=REQUEST_TIMEOUT,
                what="article",
            )
            return response.text

    def extract_article_from_html(self, html: str, url: str) -> ExtractedArticle:
        doc = parse(html)

        image_urls = []
        try:
            image_urls = self.extract_image_urls_from_html(html)
        except Exception as e:
            logging.error(
                f"Error extracting image URLs from article HTML: {type(e).__name__}: {e!r}"
            )

        return ExtractedArticle(
            title=doc.title,
            deck=doc.excerpt,
            content=doc.text_content,
            author=doc.byline,
            url=url,
            published_at=doc.published_time,
            image_urls=image_urls,
        )

    def extract_image_urls_from_html(self, html: str) -> list[str]:
        return []

    async def extract_article(self, url: str) -> ExtractedArticle:
        html = await self.fetch_article_html(url)
        return self.extract_article_from_html(html, url)
