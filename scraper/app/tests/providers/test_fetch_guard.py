import logging
from importlib import import_module
from unittest.mock import AsyncMock

import httpx
import pytest

from app import config
from app.providers import fetch_guard as guard_module
from app.providers import news_provider as news_provider_module
from app.providers.fetch_guard import (
    BLOCK_BACKOFF_MAX_SECONDS,
    BLOCK_BACKOFF_START_SECONDS,
    RATE_LIMIT_MAX_SECONDS,
    RATE_LIMIT_MIN_SECONDS,
    FetchGuard,
    FetchSuppressed,
    HostPaused,
)
from app.providers.news_provider import DEFAULT_HEADERS, REQUEST_TIMEOUT, NewsProvider

FEED = "https://www.sta.si/rss-0"
RSS = "<rss><channel></channel></rss>"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _ours(caplog) -> list[logging.LogRecord]:
    """Records from the scraper, without httpx's own request log lines."""
    return [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]


async def _no_sleep(_seconds: float) -> None:
    return None


def _guard(clock: Clock) -> FetchGuard:
    return FetchGuard(clock=clock, sleep=_no_sleep)


def _client(responses: list) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    """A client that answers with ``responses`` in order (an exception is raised)."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), sent


async def _get(guard: FetchGuard, client: httpx.AsyncClient, url: str = FEED) -> httpx.Response:
    return await guard.get(
        client, url, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT, what="RSS feed"
    )


@pytest.mark.asyncio
async def test_timeout_is_retried_and_success_logs_nothing(caplog):
    guard = _guard(Clock())
    client, sent = _client([httpx.ReadTimeout("slow"), httpx.Response(200, text=RSS)])

    with caplog.at_level(logging.INFO):
        response = await _get(guard, client, "https://www.domovina.je/feed")

    assert response.text == RSS
    assert len(sent) == 2
    assert not [r for r in _ours(caplog) if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_server_error_is_retried():
    guard = _guard(Clock())
    client, sent = _client([httpx.Response(502), httpx.Response(200, text=RSS)])

    assert (await _get(guard, client)).status_code == 200
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_transient_failures_warn_then_escalate_to_error(caplog):
    guard = _guard(Clock())
    url = "https://www.24ur.com/rss"
    levels = []
    for _cycle in range(3):
        client, sent = _client([httpx.ConnectTimeout("")] * 3)
        caplog.clear()
        with caplog.at_level(logging.WARNING), pytest.raises(FetchSuppressed):
            await _get(guard, client, url)
        assert len(sent) == 3
        [record] = _ours(caplog)
        assert "ConnectTimeout" in record.getMessage()
        levels.append(record.levelno)

    assert levels == [logging.WARNING, logging.WARNING, logging.ERROR]

    client, _ = _client([httpx.Response(200, text=RSS)])
    await _get(guard, client, url)
    assert guard.state(url).transient_failures == 0


@pytest.mark.asyncio
async def test_blocked_host_backs_off_and_warns_once(caplog):
    clock = Clock()
    guard = _guard(clock)

    client, sent = _client([httpx.Response(403)])
    with caplog.at_level(logging.INFO), pytest.raises(FetchSuppressed):
        await _get(guard, client)
    assert len(sent) == 1, "403 is not retried"
    [record] = _ours(caplog)
    assert record.levelno == logging.WARNING
    assert "HTTP 403" in record.getMessage()
    assert guard.is_paused(FEED)

    # Every cycle during the pause skips the request without logging.
    caplog.clear()
    client, sent = _client([])
    with caplog.at_level(logging.INFO), pytest.raises(HostPaused):
        await _get(guard, client)
    assert sent == []
    assert not _ours(caplog)

    # The next probe is blocked again: backoff doubles, the log is quiet.
    clock.now += BLOCK_BACKOFF_START_SECONDS
    caplog.clear()
    client, _ = _client([httpx.Response(403)])
    with caplog.at_level(logging.INFO), pytest.raises(FetchSuppressed):
        await _get(guard, client)
    assert [r.levelno for r in _ours(caplog)] == [logging.INFO]
    assert guard.state(FEED).paused_until == clock.now + 2 * BLOCK_BACKOFF_START_SECONDS


@pytest.mark.asyncio
async def test_blocked_backoff_is_capped_and_reminds_daily(caplog):
    clock = Clock()
    guard = _guard(clock)
    warnings = 0
    for _probe in range(12):
        client, _ = _client([httpx.Response(403)])
        caplog.clear()
        with caplog.at_level(logging.WARNING), pytest.raises(FetchSuppressed):
            await _get(guard, client)
        warnings += len(_ours(caplog))
        clock.now = guard.state(FEED).paused_until

    assert guard.state(FEED).block_backoff == BLOCK_BACKOFF_MAX_SECONDS
    # Probes span about two days: the first warning plus one reminder a day.
    assert warnings == 3


@pytest.mark.asyncio
async def test_blocked_host_recovers(caplog):
    clock = Clock()
    guard = _guard(clock)
    client, _ = _client([httpx.Response(403)])
    with pytest.raises(FetchSuppressed):
        await _get(guard, client)

    clock.now += BLOCK_BACKOFF_START_SECONDS
    client, _ = _client([httpx.Response(200, text=RSS)])
    with caplog.at_level(logging.INFO):
        await _get(guard, client)

    assert any("reachable again" in r.getMessage() for r in _ours(caplog))
    state = guard.state(FEED)
    assert state.block_backoff == 0 and state.blocked_since is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        (None, RATE_LIMIT_MIN_SECONDS),
        ("5", RATE_LIMIT_MIN_SECONDS),
        ("1800", 1800),
        ("999999", RATE_LIMIT_MAX_SECONDS),
        ("not a date", RATE_LIMIT_MIN_SECONDS),
    ],
)
async def test_rate_limit_pauses_for_retry_after(caplog, retry_after, expected):
    clock = Clock()
    guard = _guard(clock)
    url = "https://ljnovice.si/feed/"
    headers = {"Retry-After": retry_after} if retry_after else {}
    client, sent = _client([httpx.Response(429, headers=headers)])

    with caplog.at_level(logging.WARNING), pytest.raises(FetchSuppressed):
        await _get(guard, client, url)

    assert len(sent) == 1
    assert guard.state(url).paused_until == clock.now + expected
    [record] = _ours(caplog)
    assert "HTTP 429" in record.getMessage()


@pytest.mark.asyncio
async def test_other_client_errors_still_raise():
    guard = _guard(Clock())
    client, _ = _client([httpx.Response(404)])

    with pytest.raises(httpx.HTTPStatusError):
        await _get(guard, client)
    assert not guard.is_paused(FEED)


def _provider(key: str = "sta") -> NewsProvider:
    return NewsProvider(key=key, name="STA", url="https://www.sta.si", rss_feeds=[FEED])


@pytest.mark.asyncio
async def test_blocked_feed_does_not_log_an_error(monkeypatch, caplog):
    guard = _guard(Clock())
    monkeypatch.setattr(news_provider_module, "FETCH_GUARD", guard)
    responses = [httpx.Response(403)]
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        news_provider_module.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(lambda _r: responses.pop(0))),
    )
    provider = _provider()

    with caplog.at_level(logging.INFO):
        assert await provider.fetch_articles() == []
        assert await provider.fetch_articles() == []

    assert not [r for r in _ours(caplog) if r.levelno >= logging.ERROR]
    assert [r.levelno for r in _ours(caplog) if r.levelno >= logging.WARNING] == [logging.WARNING]


@pytest.mark.asyncio
async def test_blocked_article_is_skipped_without_error(monkeypatch, caplog):
    process_module = import_module("app.pipeline.process")
    provider = _provider("nova24tv")
    monkeypatch.setattr(provider, "extract_article", AsyncMock(side_effect=FetchSuppressed("x")))
    metadata = news_provider_module.ArticleMetadata(
        link="https://nova24tv.si/a", provider_key="nova24tv", image_urls=[], title="Naslov"
    )

    with caplog.at_level(logging.ERROR):
        assert await process_module.extract_article(metadata, provider) is None

    assert not _ours(caplog)
    provider.extract_article.assert_awaited_once()


@pytest.mark.parametrize(
    ("proxy_url", "proxy_providers", "key", "expected"),
    [
        (None, frozenset(), "sta", False),
        (None, frozenset({"sta"}), "sta", False),
        ("http://proxy.invalid:8080", frozenset(), "sta", False),
        ("http://proxy.invalid:8080", frozenset({"sta"}), "rtv", False),
        ("http://proxy.invalid:8080", frozenset({"sta"}), "sta", True),
    ],
)
def test_proxy_only_for_configured_providers(
    monkeypatch, proxy_url, proxy_providers, key, expected
):
    monkeypatch.setattr(config, "SCRAPER_PROXY_URL", proxy_url)
    monkeypatch.setattr(config, "SCRAPER_PROXY_PROVIDERS", proxy_providers)
    captured: list[dict] = []
    monkeypatch.setattr(news_provider_module.httpx, "AsyncClient", lambda **kw: captured.append(kw))

    provider = _provider(key)
    provider.http_client()

    assert provider.uses_proxy is expected
    assert captured == ([{"proxy": proxy_url}] if expected else [{}])


def test_parse_list_env(monkeypatch):
    monkeypatch.setenv("SCRAPER_DISABLED_PROVIDERS", " STA, primorskenovice ,,")
    assert config.parse_list_env("SCRAPER_DISABLED_PROVIDERS") == {"sta", "primorskenovice"}
    monkeypatch.setenv("SCRAPER_DISABLED_PROVIDERS", "  ")
    assert config.parse_list_env("SCRAPER_DISABLED_PROVIDERS") == frozenset()
    monkeypatch.delenv("SCRAPER_DISABLED_PROVIDERS")
    assert config.parse_list_env("SCRAPER_DISABLED_PROVIDERS") == frozenset()


@pytest.mark.asyncio
async def test_discover_skips_disabled_providers(monkeypatch):
    discover = import_module("app.pipeline.discover_articles")
    monkeypatch.setattr(config, "SCRAPER_DISABLED_PROVIDERS", frozenset({"sta"}))
    fetched: list[str] = []

    async def fake_fetch(provider):
        fetched.append(provider.key)
        return []

    monkeypatch.setattr(discover, "fetch", fake_fetch)

    await discover.discover_articles(["sta", "rtv"])
    assert fetched == ["rtv"]

    fetched.clear()
    await discover.discover_articles(None)
    assert "sta" not in fetched and "rtv" in fetched


def test_module_guard_is_shared():
    assert news_provider_module.FETCH_GUARD is guard_module.FETCH_GUARD
