"""Same-provider literal and near-duplicate article detection.

Shared by both the scraper (ingestion-time deduplication before and after
embedding) and the clusterer (defense-in-depth at story assignment and story
merge time).

Only articles from the **same** ``news_provider_key`` are ever compared.
Cross-provider wire reuse (e.g. multiple outlets republishing an STA dispatch)
is intentionally kept so stories retain full publisher coverage and bias
representation; syndication discounting belongs to ranking.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
import html
import math
import operator
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEDUP_WINDOW_DAYS = 3

REASON_CANONICAL_URL = "canonical_url"
REASON_TITLE = "title"
REASON_CONTENT = "content"
REASON_EMBEDDING = "embedding"

_REASON_PRIORITY = {
    REASON_CANONICAL_URL: 4,
    REASON_CONTENT: 3,
    REASON_TITLE: 2,
    REASON_EMBEDDING: 1,
}

# Body 5-gram shingling thresholds.
CONTENT_SHINGLE_SIZE = 5
MIN_CONTENT_SHINGLES = 25
CONTENT_SYMMETRIC_THRESHOLD = 0.75
CONTENT_CONTAINMENT_THRESHOLD = 0.85
# Short overlaps can come from shared paywall notices, so below these shared
# 5-gram counts we also require title corroboration.
CONTENT_STANDALONE_SYMMETRIC_SHARED = 80
CONTENT_STANDALONE_CONTAINMENT_SHARED = 100
CONTENT_CORROBORATED_TITLE_THRESHOLD = 0.45

# Title and lead/summary thresholds.
MIN_SPECIFIC_TITLE_TOKENS = 4
MIN_SPECIFIC_TITLE_CHARS = 25
NEAR_TITLE_THRESHOLD = 0.88
TITLE_DISJOINT_BODY_TOKENS = 30
TITLE_DISJOINT_BODY_JACCARD = 0.25
TITLE_DISJOINT_BODY_CONTAINMENT = 0.20
TITLE_DISJOINT_LEAD_TOKENS = 15
TITLE_DISJOINT_LEAD_JACCARD = 0.25
NEAR_TITLE_LEAD_MIN_TOKENS = 10
NEAR_TITLE_LEAD_JACCARD = 0.65
NEAR_TITLE_LEAD_SHINGLE_SIZE = 3
NEAR_TITLE_LEAD_SHINGLE_CONTAINMENT = 0.70
NEAR_TITLE_BODY_MIN_TOKENS = 25
NEAR_TITLE_BODY_JACCARD = 0.60

# Embedding cosine thresholds (same provider, within the dedup window).
EMBEDDING_STANDALONE_THRESHOLD = 0.95
EMBEDDING_CORROBORATED_THRESHOLD = 0.90
EMBEDDING_CORROBORATED_TITLE_THRESHOLD = 0.65
EMBEDDING_CORROBORATED_LEAD_JACCARD = 0.55
EMBEDDING_CORROBORATED_BODY_CONTAINMENT = 0.50
EMBEDDING_BODY_CONTRADICTION_SHINGLES = 50
EMBEDDING_BODY_CONTRADICTION_JACCARD = 0.25
EMBEDDING_BODY_CONTRADICTION_CONTAINMENT = 0.15
EMBEDDING_BODY_CONTRADICTION_TITLE = 0.70

_DIACRITICS = str.maketrans("čšžćđ", "cszcd")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_TOKEN_RE = re.compile(r"\w+")

_TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "yclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "ref",
        "source",
        "si",
        "_gl",
        "ns_mchannel",
        "ns_source",
        "ns_campaign",
        "ns_linkname",
        "ns_fee",
        "spm",
        "s",
        "share",
    }
)

# Editorial media/update tags stripped from headlines before comparison
# (matched after casefolding and folding čšžćđ -> cszcd).
_TAG_ATOM = (
    r"(?:"
    r"foto|video|avdio|audio|galerija|"
    r"dopolnjeno|posodobljeno|obnovljeno|razsirjeno|spremenjeno|popravljeno|"
    r"(?:\d+\.\s*)?dopolnitev|"
    r"v\s+zivo|live|updated|breaking|uradno|izredno|novo|ekskluzivno"
    r")"
)
_TAG_COMBO = rf"{_TAG_ATOM}(?:\s*(?:,|/|&|\+|in|and)\s*{_TAG_ATOM})*"
_TRAILING_BRACKET_TAG_RE = re.compile(rf"\s*[\(\[]\s*{_TAG_COMBO}\s*[\)\]]\s*$")
_LEADING_BRACKET_TAG_RE = re.compile(rf"^\s*[\(\[]\s*{_TAG_COMBO}\s*[\)\]]\s*")
_LEADING_PREFIX_TAG_RE = re.compile(rf"^\s*{_TAG_COMBO}\s*[:|–—-]\s*")
_TRAILING_SEP_TAG_RE = re.compile(rf"\s*[|–—/-]\s*{_TAG_COMBO}\s*$")


@dataclass(frozen=True)
class DedupArticle:
    """Article payload inspected by the deduplication index."""

    article_id: int | None
    url: str
    provider_key: str
    title: str
    deck: str | None = None
    summary: str | None = None
    content: str | None = None
    embedding: Sequence[float] | None = None
    published_at: datetime | None = None


@dataclass(frozen=True)
class DuplicateMatch:
    """Decision that an incoming article duplicates an existing same-provider article."""

    canonical_article_id: int | None
    canonical_url: str
    reason: str
    similarity: float


@dataclass(frozen=True)
class _Fingerprint:
    article_id: int | None
    url: str
    provider_key: str
    canonical_url: str
    norm_title: str
    title_tokens: tuple[str, ...]
    title_token_set: frozenset[str]
    body_tokens: tuple[str, ...]
    body_token_set: frozenset[str]
    body_shingles: frozenset[tuple[str, ...]]
    lead_tokens: tuple[str, ...]
    lead_token_set: frozenset[str]
    lead_shingles: frozenset[tuple[str, ...]]
    unit_embedding: tuple[float, ...] | None


def canonicalize_url(url: str) -> str:
    """Normalize a URL for duplicate comparison while preserving meaningful query params."""
    raw = url.strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme in ("http", "https"):
        scheme = "https"
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = parsed.port
    if port and not ((scheme == "https" and port in (80, 443))):
        netloc = f"{host}:{port}"
    else:
        netloc = host

    path = re.sub(r"/{2,}", "/", parsed.path or "")
    if path != "/":
        path = path.rstrip("/")
    else:
        path = ""

    kept_params = sorted(
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if not _is_tracking_param(key)
    )
    query = urlencode(kept_params, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def _is_tracking_param(key: str) -> bool:
    lowered = key.lower()
    return lowered.startswith("utm_") or lowered in _TRACKING_PARAMS


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().translate(_DIACRITICS)


def _strip_html(text: str | None) -> str:
    if not text:
        return ""
    return _HTML_TAG_RE.sub(" ", html.unescape(text))


def normalize_title(title: str) -> str:
    """Normalize a headline by folding diacritics, stripping editorial tags, and tokenizing."""
    cleaned = _fold(html.unescape(title or "")).strip()
    while cleaned:
        updated = _TRAILING_BRACKET_TAG_RE.sub("", cleaned)
        updated = _LEADING_BRACKET_TAG_RE.sub("", updated)
        updated = _LEADING_PREFIX_TAG_RE.sub("", updated)
        updated = _TRAILING_SEP_TAG_RE.sub("", updated)
        updated = updated.strip()
        if updated == cleaned:
            break
        cleaned = updated
    return " ".join(_TOKEN_RE.findall(cleaned))


def tokenize(text: str | None) -> tuple[str, ...]:
    """Tokenize plain or HTML-bearing text into folded alphanumeric word tokens."""
    stripped = _strip_html(text)
    if not stripped:
        return ()
    return tuple(_TOKEN_RE.findall(_fold(stripped)))


def _make_shingles(tokens: tuple[str, ...], size: int) -> frozenset[tuple[str, ...]]:
    if len(tokens) < size:
        return frozenset()
    return frozenset(tokens[i : i + size] for i in range(len(tokens) - size + 1))


def _normalize_embedding(embedding: Sequence[float] | None) -> tuple[float, ...] | None:
    if not embedding:
        return None
    vec = tuple(float(v) for v in embedding)
    norm = math.sqrt(sum(map(operator.mul, vec, vec)))
    if norm == 0.0 or not math.isfinite(norm):
        return None
    return tuple(v / norm for v in vec)


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    if union == 0:
        return 0.0
    return len(a & b) / union


def _shingle_containment(
    a: frozenset[tuple[str, ...]], b: frozenset[tuple[str, ...]]
) -> float:
    if not a or not b:
        return 0.0
    denom = min(len(a), len(b))
    if denom == 0:
        return 0.0
    return len(a & b) / denom


def _title_similarity(a: _Fingerprint, b: _Fingerprint) -> float:
    if not a.norm_title or not b.norm_title:
        return 0.0
    if a.norm_title == b.norm_title:
        return 1.0
    tok = _jaccard(a.title_token_set, b.title_token_set)
    seq = SequenceMatcher(None, a.norm_title, b.norm_title).ratio()
    return max(tok, seq)


def _cosine(a: tuple[float, ...] | None, b: tuple[float, ...] | None) -> float | None:
    if a is None or b is None or len(a) != len(b):
        return None
    return float(sum(map(operator.mul, a, b)))


def _fingerprint(article: DedupArticle) -> _Fingerprint:
    norm_title = normalize_title(article.title)
    title_tokens = tuple(norm_title.split()) if norm_title else ()
    body_tokens = tokenize(article.content)
    lead_parts = [part for part in (article.deck, article.summary) if part]
    lead_tokens = tokenize(" ".join(lead_parts)) if lead_parts else ()
    return _Fingerprint(
        article_id=article.article_id,
        url=article.url,
        provider_key=article.provider_key,
        canonical_url=canonicalize_url(article.url),
        norm_title=norm_title,
        title_tokens=title_tokens,
        title_token_set=frozenset(title_tokens),
        body_tokens=body_tokens,
        body_token_set=frozenset(body_tokens),
        body_shingles=_make_shingles(body_tokens, CONTENT_SHINGLE_SIZE),
        lead_tokens=lead_tokens,
        lead_token_set=frozenset(lead_tokens),
        lead_shingles=_make_shingles(lead_tokens, NEAR_TITLE_LEAD_SHINGLE_SIZE),
        unit_embedding=_normalize_embedding(article.embedding),
    )


def _compare_fingerprints(
    candidate: _Fingerprint, existing: _Fingerprint
) -> DuplicateMatch | None:
    if candidate.provider_key != existing.provider_key:
        return None

    # 1. Canonical URL match (tracking params, http/https, www, trailing slash, fragment).
    if candidate.canonical_url and candidate.canonical_url == existing.canonical_url:
        return DuplicateMatch(
            canonical_article_id=existing.article_id,
            canonical_url=existing.url,
            reason=REASON_CANONICAL_URL,
            similarity=1.0,
        )

    title_sim = _title_similarity(candidate, existing)

    # 2. Body 5-gram shingle match (literal repost, light edit, or "dopolnjeno" expansion).
    if (
        len(candidate.body_shingles) >= MIN_CONTENT_SHINGLES
        and len(existing.body_shingles) >= MIN_CONTENT_SHINGLES
    ):
        shared = len(candidate.body_shingles & existing.body_shingles)
        max_len = max(len(candidate.body_shingles), len(existing.body_shingles))
        min_len = min(len(candidate.body_shingles), len(existing.body_shingles))
        symmetric = shared / max_len
        containment = shared / min_len
        symmetric_hit = symmetric >= CONTENT_SYMMETRIC_THRESHOLD and (
            shared >= CONTENT_STANDALONE_SYMMETRIC_SHARED
            or title_sim >= CONTENT_CORROBORATED_TITLE_THRESHOLD
        )
        containment_hit = containment >= CONTENT_CONTAINMENT_THRESHOLD and (
            shared >= CONTENT_STANDALONE_CONTAINMENT_SHARED
            or title_sim >= CONTENT_CORROBORATED_TITLE_THRESHOLD
        )
        if symmetric_hit or containment_hit:
            return DuplicateMatch(
                canonical_article_id=existing.article_id,
                canonical_url=existing.url,
                reason=REASON_CONTENT,
                similarity=max(symmetric, containment),
            )

    # 3. Specific normalized title match (exact or near-identical with text corroboration).
    both_specific_titles = (
        len(candidate.title_tokens) >= MIN_SPECIFIC_TITLE_TOKENS
        and len(candidate.norm_title) >= MIN_SPECIFIC_TITLE_CHARS
        and len(existing.title_tokens) >= MIN_SPECIFIC_TITLE_TOKENS
        and len(existing.norm_title) >= MIN_SPECIFIC_TITLE_CHARS
    )
    if both_specific_titles:
        if candidate.norm_title == existing.norm_title:
            if (
                len(candidate.body_tokens) >= TITLE_DISJOINT_BODY_TOKENS
                and len(existing.body_tokens) >= TITLE_DISJOINT_BODY_TOKENS
            ):
                body_jaccard = _jaccard(candidate.body_token_set, existing.body_token_set)
                body_contain = _shingle_containment(
                    candidate.body_shingles, existing.body_shingles
                )
                if (
                    body_jaccard >= TITLE_DISJOINT_BODY_JACCARD
                    or body_contain >= TITLE_DISJOINT_BODY_CONTAINMENT
                ):
                    return DuplicateMatch(
                        canonical_article_id=existing.article_id,
                        canonical_url=existing.url,
                        reason=REASON_TITLE,
                        similarity=1.0,
                    )
            elif (
                len(candidate.lead_tokens) >= TITLE_DISJOINT_LEAD_TOKENS
                and len(existing.lead_tokens) >= TITLE_DISJOINT_LEAD_TOKENS
            ):
                lead_jaccard = _jaccard(candidate.lead_token_set, existing.lead_token_set)
                if lead_jaccard >= TITLE_DISJOINT_LEAD_JACCARD:
                    return DuplicateMatch(
                        canonical_article_id=existing.article_id,
                        canonical_url=existing.url,
                        reason=REASON_TITLE,
                        similarity=1.0,
                    )
            else:
                return DuplicateMatch(
                    canonical_article_id=existing.article_id,
                    canonical_url=existing.url,
                    reason=REASON_TITLE,
                    similarity=1.0,
                )
        elif title_sim >= NEAR_TITLE_THRESHOLD:
            lead_match = (
                len(candidate.lead_tokens) >= NEAR_TITLE_LEAD_MIN_TOKENS
                and len(existing.lead_tokens) >= NEAR_TITLE_LEAD_MIN_TOKENS
                and (
                    _jaccard(candidate.lead_token_set, existing.lead_token_set)
                    >= NEAR_TITLE_LEAD_JACCARD
                    or _shingle_containment(candidate.lead_shingles, existing.lead_shingles)
                    >= NEAR_TITLE_LEAD_SHINGLE_CONTAINMENT
                )
            )
            body_match = (
                len(candidate.body_tokens) >= NEAR_TITLE_BODY_MIN_TOKENS
                and len(existing.body_tokens) >= NEAR_TITLE_BODY_MIN_TOKENS
                and _jaccard(candidate.body_token_set, existing.body_token_set)
                >= NEAR_TITLE_BODY_JACCARD
            )
            if lead_match or body_match:
                return DuplicateMatch(
                    canonical_article_id=existing.article_id,
                    canonical_url=existing.url,
                    reason=REASON_TITLE,
                    similarity=title_sim,
                )

    # 4. Semantic near-duplicate via embedding cosine (same provider, within window).
    cos = _cosine(candidate.unit_embedding, existing.unit_embedding)
    if cos is not None and cos >= EMBEDDING_CORROBORATED_THRESHOLD:
        body_jaccard = _jaccard(candidate.body_token_set, existing.body_token_set)
        body_contain = _shingle_containment(candidate.body_shingles, existing.body_shingles)
        # Two long, differently written articles from the same provider are distinct
        # reports even when short summaries embed closely.
        body_contradicts = (
            len(candidate.body_shingles) >= EMBEDDING_BODY_CONTRADICTION_SHINGLES
            and len(existing.body_shingles) >= EMBEDDING_BODY_CONTRADICTION_SHINGLES
            and body_jaccard < EMBEDDING_BODY_CONTRADICTION_JACCARD
            and body_contain < EMBEDDING_BODY_CONTRADICTION_CONTAINMENT
            and title_sim < EMBEDDING_BODY_CONTRADICTION_TITLE
        )
        if not body_contradicts:
            if cos >= EMBEDDING_STANDALONE_THRESHOLD:
                return DuplicateMatch(
                    canonical_article_id=existing.article_id,
                    canonical_url=existing.url,
                    reason=REASON_EMBEDDING,
                    similarity=cos,
                )
            lead_jaccard = _jaccard(candidate.lead_token_set, existing.lead_token_set)
            if (
                title_sim >= EMBEDDING_CORROBORATED_TITLE_THRESHOLD
                or lead_jaccard >= EMBEDDING_CORROBORATED_LEAD_JACCARD
                or body_contain >= EMBEDDING_CORROBORATED_BODY_CONTAINMENT
            ):
                return DuplicateMatch(
                    canonical_article_id=existing.article_id,
                    canonical_url=existing.url,
                    reason=REASON_EMBEDDING,
                    similarity=cos,
                )

    return None


def compare_articles(
    candidate: DedupArticle, existing: DedupArticle
) -> DuplicateMatch | None:
    """Compare one incoming article against one existing article."""
    return _compare_fingerprints(_fingerprint(candidate), _fingerprint(existing))


class DedupIndex:
    """In-memory index of recent articles partitioned by news provider."""

    def __init__(self, articles: Sequence[DedupArticle] = ()) -> None:
        self._by_provider: dict[str, list[_Fingerprint]] = {}
        self._by_canonical_url: dict[tuple[str, str], _Fingerprint] = {}
        for article in articles:
            self.add(article)

    def add(self, article: DedupArticle) -> None:
        fp = _fingerprint(article)
        self._by_provider.setdefault(fp.provider_key, []).append(fp)
        if fp.canonical_url:
            self._by_canonical_url.setdefault((fp.provider_key, fp.canonical_url), fp)

    def find_canonical_url_duplicate(
        self, provider_key: str, url: str
    ) -> DuplicateMatch | None:
        """Fast O(1) pre-extraction canonical URL lookup for the same provider."""
        canonical = canonicalize_url(url)
        if not canonical:
            return None
        existing = self._by_canonical_url.get((provider_key, canonical))
        if existing is None:
            return None
        return DuplicateMatch(
            canonical_article_id=existing.article_id,
            canonical_url=existing.url,
            reason=REASON_CANONICAL_URL,
            similarity=1.0,
        )

    def find_duplicate(self, article: DedupArticle) -> DuplicateMatch | None:
        """Return the strongest same-provider duplicate match for ``article``, or None."""
        fp = _fingerprint(article)
        if fp.canonical_url:
            url_hit = self._by_canonical_url.get((fp.provider_key, fp.canonical_url))
            if url_hit is not None:
                return DuplicateMatch(
                    canonical_article_id=url_hit.article_id,
                    canonical_url=url_hit.url,
                    reason=REASON_CANONICAL_URL,
                    similarity=1.0,
                )

        best: DuplicateMatch | None = None
        for existing in self._by_provider.get(fp.provider_key, ()):
            match = _compare_fingerprints(fp, existing)
            if match is None:
                continue
            if best is None or (
                _REASON_PRIORITY[match.reason],
                match.similarity,
            ) > (
                _REASON_PRIORITY[best.reason],
                best.similarity,
            ):
                best = match
        return best
