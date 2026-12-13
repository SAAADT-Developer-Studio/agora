import os
import dotenv
from dataclasses import dataclass
from typing import List, TypedDict

from app.utils.ensure_env_var import ensure_env_var

dotenv.load_dotenv(dotenv.find_dotenv())


class TimeDict(TypedDict, total=False):
    days: float
    seconds: float
    microseconds: float
    milliseconds: float
    minutes: float
    hours: float
    weeks: float


# Default time window for fetching recent articles, can be overridden by individual providers
TIME_WINDOW: TimeDict = {
    "minutes": 30,
}

APP_ENV = ensure_env_var("APP_ENV")
OPENAI_API_KEY = ensure_env_var("OPENAI_API_KEY")
OPENROUTER_API_KEY = ensure_env_var("OPENROUTER_API_KEY")
OPENROUTER_FALLBACK_API_KEY = os.getenv("OPENROUTER_FALLBACK_API_KEY") or os.getenv(
    "OPENROUTER_API_KEY_FALLBACK"
)
OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
DATABASE_URL = ensure_env_var("DATABASE_URL")
PEXELS_API_KEY = ensure_env_var("PEXELS_API_KEY")

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


def parse_bool_env(name: str, *, default: bool = False) -> bool:
    """Read a boolean environment variable. Unset or blank uses ``default``."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(f"'{name}' must be true or false (also 1/0, yes/no, on/off), got {raw!r}.")


# Old cluster_v2 pass inside this scraper. Off unless the deploy config says so.
# The story clusterer is a separate service and does not read this flag.
LEGACY_CLUSTERING_ENABLED = parse_bool_env("LEGACY_CLUSTERING_ENABLED", default=False)


def parse_list_env(name: str) -> frozenset[str]:
    """Comma-separated values, trimmed and lowercased. Unset or blank is empty."""
    raw = os.getenv(name) or ""
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


# Provider keys the scraper skips entirely, e.g. a site that blocks the
# server's IP and has no proxy configured.
SCRAPER_DISABLED_PROVIDERS = parse_list_env("SCRAPER_DISABLED_PROVIDERS")
# Optional HTTP(S) proxy for providers that block datacenter IPs. Used only for
# the provider keys in SCRAPER_PROXY_PROVIDERS. Never logged: it may carry a
# password.
SCRAPER_PROXY_URL = (os.getenv("SCRAPER_PROXY_URL") or "").strip() or None
SCRAPER_PROXY_PROVIDERS = parse_list_env("SCRAPER_PROXY_PROVIDERS")


@dataclass
class Category:
    name: str
    key: str


CATEGORIES: List[Category] = [
    Category(name="POLITIKA", key="politika"),
    Category(name="GOSPODARSTVO", key="gospodarstvo"),
    Category(name="KRIMINAL", key="kriminal"),
    Category(name="ŠPORT", key="sport"),
    Category(name="KULTURA", key="kultura"),
    Category(name="ZDRAVJE", key="zdravje"),
    Category(name="OKOLJE", key="okolje"),
    Category(name="LOKALNO", key="lokalno"),
    Category(name="TEHNOLOGIJA & ZNANOST", key="tehnologija-znanost"),
]
