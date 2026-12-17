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

from array import array
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
import html
import math
import operator
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Same-provider reposts, slug edits, and "(dopolnjeno)" updates happen within
# hours; a 1-day window keeps the scraper's in-memory index small under tight
# container memory caps.
DEDUP_WINDOW_DAYS = 1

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


# Python's ``hash()`` is a signed pointer-sized int. Masking keeps the same
# 64-bit value and lets it live in ``array('Q')`` instead of a boxed ``int``.
_HASH_MASK = (1 << 64) - 1


class _HashSet:
    """Sorted unique hashes packed as uint64.

    A ``frozenset`` of a few hundred Python ints is tens of kilobytes once the
    boxed ints and the hash table are counted. The clusterer keeps one of these
    for every article body in the clustering window, so the packed form is what
    keeps that index under the container memory cap. Iteration still yields
    plain ints. Comparison uses :func:`_overlap` and does not allocate.
    """

    __slots__ = ("values",)

    def __init__(self, hashes: Iterable[int]) -> None:
        self.values = array("Q", sorted(set(hashes)))

    def __len__(self) -> int:
        return len(self.values)

    def __iter__(self):
        return iter(self.values)

    def __bool__(self) -> bool:
        return bool(self.values)


def _hash_text(text: str) -> int:
    return hash(text) & _HASH_MASK


def _overlap(left: _HashSet, right: _HashSet) -> int:
    """Size of the intersection of two packed hash sets."""
    a = left.values
    b = right.values
    i = j = shared = 0
    la = len(a)
    lb = len(b)
    while i < la and j < lb:
        av = a[i]
        bv = b[j]
        if av == bv:
            shared += 1
            i += 1
            j += 1
        elif av < bv:
            i += 1
        else:
            j += 1
    return shared


@dataclass(frozen=True, slots=True)
class Fingerprint:
    """Compact per-article representation kept in memory for deduplication.

    Stores packed uint64 hash sets and an ``array('f')`` unit embedding instead
    of raw text, 5-tuples of strings, or boxed Python ints so thousands of
    articles fit in a few megabytes.
    """

    article_id: int | None
    url: str
    provider_key: str
    canonical_url: str
    norm_title: str
    title_token_count: int
    title_token_hashes: _HashSet
    body_token_count: int
    body_token_hashes: _HashSet
    body_shingles: _HashSet
    lead_token_count: int
    lead_token_hashes: _HashSet
    lead_shingles: _HashSet
    unit_embedding: array | None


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


def _make_shingle_hashes(tokens: tuple[str, ...], size: int) -> _HashSet:
    if len(tokens) < size:
        return _HashSet(())
    return _HashSet(
        hash(tokens[i : i + size]) & _HASH_MASK for i in range(len(tokens) - size + 1)
    )


def _normalize_embedding(embedding: Sequence[float] | None) -> array | None:
    if not embedding:
        return None
    vec = [float(v) for v in embedding]
    norm = math.sqrt(sum(map(operator.mul, vec, vec)))
    if norm == 0.0 or not math.isfinite(norm):
        return None
    inv = 1.0 / norm
    return array("f", (v * inv for v in vec))


def _jaccard(a: _HashSet, b: _HashSet) -> float:
    if not a or not b:
        return 0.0
    shared = _overlap(a, b)
    union = len(a) + len(b) - shared
    if union == 0:
        return 0.0
    return shared / union


def _shingle_containment(a: _HashSet, b: _HashSet) -> float:
    if not a or not b:
        return 0.0
    denom = min(len(a), len(b))
    if denom == 0:
        return 0.0
    return _overlap(a, b) / denom


def _title_similarity(a: Fingerprint, b: Fingerprint) -> float:
    if not a.norm_title or not b.norm_title:
        return 0.0
    if a.norm_title == b.norm_title:
        return 1.0
    tok = _jaccard(a.title_token_hashes, b.title_token_hashes)
    seq = SequenceMatcher(None, a.norm_title, b.norm_title).ratio()
    return max(tok, seq)


def _cosine(a: array | None, b: array | None) -> float | None:
    if a is None or b is None or len(a) != len(b):
        return None
    return float(sum(map(operator.mul, a, b)))


def make_fingerprint(article: DedupArticle) -> Fingerprint:
    """Build a compact deduplication fingerprint for ``article``."""
    norm_title = normalize_title(article.title)
    title_tokens = tuple(norm_title.split()) if norm_title else ()
    body_tokens = tokenize(article.content)
    lead_parts = [part for part in (article.deck, article.summary) if part]
    lead_tokens = tokenize(" ".join(lead_parts)) if lead_parts else ()
    return Fingerprint(
        article_id=article.article_id,
        url=article.url,
        provider_key=article.provider_key,
        canonical_url=canonicalize_url(article.url),
        norm_title=norm_title,
        title_token_count=len(title_tokens),
        title_token_hashes=_HashSet(_hash_text(t) for t in title_tokens),
        body_token_count=len(body_tokens),
        body_token_hashes=_HashSet(_hash_text(t) for t in body_tokens),
        body_shingles=_make_shingle_hashes(body_tokens, CONTENT_SHINGLE_SIZE),
        lead_token_count=len(lead_tokens),
        lead_token_hashes=_HashSet(_hash_text(t) for t in lead_tokens),
        lead_shingles=_make_shingle_hashes(lead_tokens, NEAR_TITLE_LEAD_SHINGLE_SIZE),
        unit_embedding=_normalize_embedding(article.embedding),
    )


def _pick_stronger(
    first: DuplicateMatch | None, second: DuplicateMatch | None
) -> DuplicateMatch | None:
    if first is None:
        return second
    if second is None:
        return first
    if (_REASON_PRIORITY[second.reason], second.similarity) > (
        _REASON_PRIORITY[first.reason],
        first.similarity,
    ):
        return second
    return first


def _compare_fingerprints(
    candidate: Fingerprint, existing: Fingerprint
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
        shared = _overlap(candidate.body_shingles, existing.body_shingles)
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
        candidate.title_token_count >= MIN_SPECIFIC_TITLE_TOKENS
        and len(candidate.norm_title) >= MIN_SPECIFIC_TITLE_CHARS
        and existing.title_token_count >= MIN_SPECIFIC_TITLE_TOKENS
        and len(existing.norm_title) >= MIN_SPECIFIC_TITLE_CHARS
    )
    if both_specific_titles:
        if candidate.norm_title == existing.norm_title:
            if (
                candidate.body_token_count >= TITLE_DISJOINT_BODY_TOKENS
                and existing.body_token_count >= TITLE_DISJOINT_BODY_TOKENS
            ):
                body_jaccard = _jaccard(candidate.body_token_hashes, existing.body_token_hashes)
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
                candidate.lead_token_count >= TITLE_DISJOINT_LEAD_TOKENS
                and existing.lead_token_count >= TITLE_DISJOINT_LEAD_TOKENS
            ):
                lead_jaccard = _jaccard(candidate.lead_token_hashes, existing.lead_token_hashes)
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
                candidate.lead_token_count >= NEAR_TITLE_LEAD_MIN_TOKENS
                and existing.lead_token_count >= NEAR_TITLE_LEAD_MIN_TOKENS
                and (
                    _jaccard(candidate.lead_token_hashes, existing.lead_token_hashes)
                    >= NEAR_TITLE_LEAD_JACCARD
                    or _shingle_containment(candidate.lead_shingles, existing.lead_shingles)
                    >= NEAR_TITLE_LEAD_SHINGLE_CONTAINMENT
                )
            )
            body_match = (
                candidate.body_token_count >= NEAR_TITLE_BODY_MIN_TOKENS
                and existing.body_token_count >= NEAR_TITLE_BODY_MIN_TOKENS
                and _jaccard(candidate.body_token_hashes, existing.body_token_hashes)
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
        body_jaccard = _jaccard(candidate.body_token_hashes, existing.body_token_hashes)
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
            lead_jaccard = _jaccard(candidate.lead_token_hashes, existing.lead_token_hashes)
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
    return _compare_fingerprints(make_fingerprint(candidate), make_fingerprint(existing))


class DedupIndex:
    """In-memory index of recent article fingerprints partitioned by news provider."""

    def __init__(self, articles: Sequence[DedupArticle] = ()) -> None:
        self._by_provider: dict[str, list[Fingerprint]] = {}
        self._by_canonical_url: dict[tuple[str, str], Fingerprint] = {}
        for article in articles:
            self.add(article)

    def add(self, article: DedupArticle) -> Fingerprint:
        fp = make_fingerprint(article)
        self.add_fingerprint(fp)
        return fp

    def add_fingerprint(self, fp: Fingerprint) -> None:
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

    def find_duplicate(
        self, article: DedupArticle | Fingerprint
    ) -> DuplicateMatch | None:
        """Return the strongest same-provider duplicate match for ``article``, or None."""
        fp = article if isinstance(article, Fingerprint) else make_fingerprint(article)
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
            best = _pick_stronger(best, _compare_fingerprints(fp, existing))
        return best


def find_duplicate_across(
    article: DedupArticle | Fingerprint, *indexes: DedupIndex
) -> DuplicateMatch | None:
    """Fingerprint ``article`` once and return the strongest match across ``indexes``."""
    fp = article if isinstance(article, Fingerprint) else make_fingerprint(article)
    best: DuplicateMatch | None = None
    for index in indexes:
        match = index.find_duplicate(fp)
        if match is not None and match.reason == REASON_CANONICAL_URL:
            return match
        best = _pick_stronger(best, match)
    return best
