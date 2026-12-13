import httpx
import pytest

from app.pipeline import images
from app.pipeline.analyzer import ArticleAnalysis
from app.providers.news_provider import ArticleMetadata


def _analysis(query: str, mentions_minors: bool | None = True) -> ArticleAnalysis:
    return ArticleAnalysis(
        summary="Povzetek",
        rank=5,
        categories=["lokalno"],
        stock_image_search=query,
        is_paywalled=False,
        mentions_minors=mentions_minors,
    )


def _metadata() -> ArticleMetadata:
    return ArticleMetadata(
        link="https://example.com/a", provider_key="rtv", image_urls=[], title="Naslov"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", None),
        ("   ", None),
        ("\n\t", None),
        (None, None),
        ("  empty   classroom ", "empty classroom"),
        ("voting", "voting"),
    ],
)
def test_clean_stock_image_query(raw, expected):
    assert images.clean_stock_image_query(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "   "])
async def test_empty_query_never_calls_pexels(monkeypatch, query):
    def fail(*_args, **_kwargs):
        raise AssertionError("Pexels must not be called with an empty query")

    monkeypatch.setattr(httpx, "AsyncClient", fail)

    assert await images.search_pexels_image(query) is None


@pytest.mark.asyncio
async def test_search_sends_trimmed_query(monkeypatch):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"photos": [{"src": {"large": "https://img/x.jpg"}}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler))
    )

    assert await images.search_pexels_image("  business  meeting ") == "https://img/x.jpg"
    assert sent[0].url.params["query"] == "business meeting"


@pytest.mark.asyncio
async def test_stock_search_skips_empty_queries(monkeypatch):
    queries: list[str] = []

    async def fake_search(query):
        queries.append(query)
        return "https://img/stock.jpg"

    monkeypatch.setattr(images, "search_pexels_image", fake_search)

    results = await images.search_stock_images(
        [_metadata(), _metadata()],
        [None, None],
        [_analysis(""), _analysis(" voting ")],
    )

    assert results == [None, "https://img/stock.jpg"]
    assert queries == ["voting"]
