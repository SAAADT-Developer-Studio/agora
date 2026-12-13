"""Shared HTTP policy for provider feed and article requests.

Three kinds of failure, three treatments:

- Transient (timeouts, connection errors, 5xx): retried a couple of times
  inside the same request. A single failed cycle logs a warning; only a host
  that keeps failing several cycles in a row logs an error.
- Rate limited (429): the host is paused for its ``Retry-After`` (with a floor
  and a cap) and skipped quietly until then.
- Blocked (401/403/451): Cloudflare blocks some sites for datacenter IPs. The
  host is paused with exponential backoff, so a blocked site costs a few probes
  and one warning a day instead of an error every cycle.

State is per host and lives in memory. The scraper is one long-running process
that scrapes every few minutes, so that is enough; a restart starts clean.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

BLOCKED_STATUSES = frozenset({401, 403, 451})
RATE_LIMITED_STATUS = 429

ATTEMPTS = 3
RETRY_DELAYS_SECONDS = (1.0, 3.0)

# A host that fails this many cycles in a row is no longer "transient".
TRANSIENT_ERROR_AFTER = 3

BLOCK_BACKOFF_START_SECONDS = 30 * 60
BLOCK_BACKOFF_MAX_SECONDS = 6 * 60 * 60
# While a host stays blocked, repeat the warning at most this often.
BLOCK_REMINDER_SECONDS = 24 * 60 * 60

RATE_LIMIT_MIN_SECONDS = 10 * 60
RATE_LIMIT_MAX_SECONDS = 2 * 60 * 60

TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)


class FetchSuppressed(Exception):
    """The request was skipped or failed, and the guard already logged it.

    Callers treat this as "no data this cycle" and log nothing more.
    """


class HostPaused(FetchSuppressed):
    """The host is in backoff, so no request was sent."""


@dataclass
class HostState:
    paused_until: float = 0.0
    block_backoff: float = 0.0
    blocked_since: float | None = None
    last_block_warning: float | None = None
    transient_failures: int = 0


class FetchGuard:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._hosts: dict[str, HostState] = {}

    def reset(self) -> None:
        self._hosts.clear()

    def state(self, url: str) -> HostState:
        host = _host(url)
        return self._hosts.setdefault(host, HostState())

    def is_paused(self, url: str) -> bool:
        return self.state(url).paused_until > self._clock()

    async def get(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str],
        timeout: httpx.Timeout,
        what: str,
    ) -> httpx.Response:
        """GET ``url`` under the policy. ``what`` labels it in logs ("RSS feed")."""
        host = _host(url)
        state = self.state(url)
        now = self._clock()
        if state.paused_until > now:
            logger.debug(
                "Skipping %s %s: %s paused for %.0fs more",
                what,
                url,
                host,
                state.paused_until - now,
            )
            raise HostPaused(url)

        last_error: BaseException | None = None
        for attempt in range(ATTEMPTS):
            if attempt:
                await self._sleep(RETRY_DELAYS_SECONDS[min(attempt, len(RETRY_DELAYS_SECONDS)) - 1])
            try:
                response = await client.get(url, headers=headers, timeout=timeout)
            except TRANSIENT_ERRORS as exc:
                last_error = exc
                continue

            status = response.status_code
            if status in BLOCKED_STATUSES:
                self._record_blocked(host, state, url, what, status)
                raise FetchSuppressed(url)
            if status == RATE_LIMITED_STATUS:
                self._record_rate_limited(host, state, url, what, response)
                raise FetchSuppressed(url)
            if status >= 500:
                last_error = httpx.HTTPStatusError(
                    f"HTTP {status}", request=response.request, response=response
                )
                continue
            response.raise_for_status()
            self._record_success(host, state)
            return response

        assert last_error is not None
        self._record_transient(host, state, url, what, last_error)
        raise FetchSuppressed(url) from last_error

    def _record_success(self, host: str, state: HostState) -> None:
        if state.blocked_since is not None:
            logger.info("%s reachable again after being blocked", host)
        state.paused_until = 0.0
        state.block_backoff = 0.0
        state.blocked_since = None
        state.last_block_warning = None
        state.transient_failures = 0

    def _record_blocked(
        self, host: str, state: HostState, url: str, what: str, status: int
    ) -> None:
        now = self._clock()
        state.block_backoff = (
            BLOCK_BACKOFF_START_SECONDS
            if state.block_backoff <= 0
            else min(state.block_backoff * 2, BLOCK_BACKOFF_MAX_SECONDS)
        )
        state.paused_until = now + state.block_backoff
        if state.blocked_since is None:
            state.blocked_since = now
        warn = (
            state.last_block_warning is None
            or now - state.last_block_warning >= BLOCK_REMINDER_SECONDS
        )
        message = (
            "%s %s returned HTTP %d (likely blocking this server's IP); "
            "pausing %s for %d min. Set SCRAPER_PROXY_URL/SCRAPER_PROXY_PROVIDERS "
            "or SCRAPER_DISABLED_PROVIDERS to handle it."
        )
        args = (what, url, status, host, round(state.block_backoff / 60))
        if warn:
            state.last_block_warning = now
            logger.warning(message, *args)
        else:
            logger.info(message, *args)

    def _record_rate_limited(
        self, host: str, state: HostState, url: str, what: str, response: httpx.Response
    ) -> None:
        delay = _retry_after_seconds(response.headers.get("Retry-After"))
        delay = min(max(delay or 0, RATE_LIMIT_MIN_SECONDS), RATE_LIMIT_MAX_SECONDS)
        state.paused_until = self._clock() + delay
        logger.warning(
            "%s %s returned HTTP 429; pausing %s for %d min", what, url, host, round(delay / 60)
        )

    def _record_transient(
        self, host: str, state: HostState, url: str, what: str, error: BaseException
    ) -> None:
        state.transient_failures += 1
        level = (
            logging.ERROR if state.transient_failures >= TRANSIENT_ERROR_AFTER else logging.WARNING
        )
        logger.log(
            level,
            "Error fetching %s %s after %d attempts (%d failed cycles in a row): %s: %r",
            what,
            url,
            ATTEMPTS,
            state.transient_failures,
            type(error).__name__,
            error,
        )


def _host(url: str) -> str:
    return (urlsplit(url).hostname or url).lower()


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)


FETCH_GUARD = FetchGuard()
