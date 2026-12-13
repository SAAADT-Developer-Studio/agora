from datetime import datetime, timedelta, timezone
import math

import pytest

from database.dedup import (
    REASON_CANONICAL_URL,
    REASON_CONTENT,
    REASON_EMBEDDING,
    REASON_TITLE,
    DedupArticle,
    DedupIndex,
    canonicalize_url,
    compare_articles,
    normalize_title,
)
from scripts.deduplicate_stories import find_story_duplicates

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def _body(prefix: str, words: int) -> str:
    return " ".join(f"{prefix}w{i}" for i in range(words))


def _unit_at(cosine: float) -> list[float]:
    return [cosine, math.sqrt(max(0.0, 1.0 - cosine * cosine))]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://www.rtvslo.si/slovenija/novica/123/?utm_source=rss&utm_medium=feed#comments",
            "https://rtvslo.si/slovenija/novica/123",
        ),
        (
            "http://RTVSLO.SI/slovenija//novica/123/",
            "https://rtvslo.si/slovenija/novica/123",
        ),
        (
            "https://example.com/article.php?b=2&fbclid=abc&id=101&a=1",
            "https://example.com/article.php?a=1&b=2&id=101",
        ),
        (
            "https://example.com/article.php?id=102",
            "https://example.com/article.php?id=102",
        ),
    ],
)
def test_canonicalize_url(raw: str, expected: str):
    assert canonicalize_url(raw) == expected


def test_canonicalize_url_preserves_meaningful_query_ids():
    assert canonicalize_url("https://example.com/news?id=101") != canonicalize_url(
        "https://example.com/news?id=102"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Vlada sprejela predlog zakona (DOPOLNJENO)",
            "vlada sprejela predlog zakona",
        ),
        (
            "FOTO, VIDEO: Vlada sprejela predlog zakona (V ŽIVO)",
            "vlada sprejela predlog zakona",
        ),
        (
            "V ŽIVO: Prenos seje državnega zbora - posodobljeno",
            "prenos seje drzavnega zbora",
        ),
        (
            "Poslanec (SDS) kritiziral vlado (2. dopolnitev)",
            "poslanec sds kritiziral vlado",
        ),
        (
            "Slovenija premagala Dansko (2:1) [VIDEO]",
            "slovenija premagala dansko 2 1",
        ),
    ],
)
def test_normalize_title_strips_editorial_tags_only(raw: str, expected: str):
    assert normalize_title(raw) == expected


def test_different_providers_are_never_marked_duplicate():
    body = _body("sta", 150)
    sta = DedupArticle(
        article_id=1,
        url="https://www.sta.si/100",
        provider_key="sta",
        title="Vlada potrdila spremembe zakona o zdravstvu",
        summary="Vlada je na današnji seji potrdila spremembe zakona.",
        content=body,
        embedding=[1.0, 0.0],
    )
    rtv = DedupArticle(
        article_id=2,
        url="https://www.rtvslo.si/100",
        provider_key="rtv",
        title="Vlada potrdila spremembe zakona o zdravstvu",
        summary="Vlada je na današnji seji potrdila spremembe zakona.",
        content=body,
        embedding=[1.0, 0.0],
    )
    assert compare_articles(rtv, sta) is None


def test_canonical_url_match_detected():
    existing = DedupArticle(
        article_id=10,
        url="https://www.24ur.com/novice/slovenija/clanek.html",
        provider_key="24ur",
        title="Naslov",
    )
    incoming = DedupArticle(
        article_id=None,
        url="http://24ur.com/novice/slovenija/clanek.html/?utm_campaign=rss#vrh",
        provider_key="24ur",
        title="Drug naslov",
    )
    match = compare_articles(incoming, existing)
    assert match is not None
    assert match.reason == REASON_CANONICAL_URL
    assert match.canonical_article_id == 10


def test_literal_and_expanded_body_content_duplicates_detected():
    original_body = _body("dogodek", 120)
    existing = DedupArticle(
        article_id=11,
        url="https://siol.net/novice/prva",
        provider_key="siol",
        title="Požar v industrijski coni v Mariboru",
        content=original_body,
    )
    # Expanded ("dopolnjeno") repost containing original body + 80 new words.
    expanded = DedupArticle(
        article_id=None,
        url="https://siol.net/novice/druga",
        provider_key="siol",
        title="Požar v industrijski coni v Mariboru (dopolnjeno)",
        content=original_body + " " + _body("odziv", 80),
    )
    match = compare_articles(expanded, existing)
    assert match is not None
    assert match.reason == REASON_CONTENT
    assert match.canonical_article_id == 11

    # Rewritten clickbait headline on the exact same long article body (>80 shared 5-grams).
    rewritten_headline = DedupArticle(
        article_id=None,
        url="https://siol.net/novice/tretja",
        provider_key="siol",
        title="Gasilci posredovali pozno v noč: kaj je povzročilo dim?",
        content=original_body,
    )
    match_rewritten = compare_articles(rewritten_headline, existing)
    assert match_rewritten is not None
    assert match_rewritten.reason == REASON_CONTENT


def test_shared_short_paywall_boilerplate_does_not_false_positive():
    paywall = _body("narocnina", 40)
    existing = DedupArticle(
        article_id=12,
        url="https://delo.si/novica-1",
        provider_key="delo",
        title="Novi davek na nepremičnine razburil občine",
        content=_body("davek", 10) + " " + paywall,
    )
    unrelated = DedupArticle(
        article_id=None,
        url="https://delo.si/novica-2",
        provider_key="delo",
        title="Mariborski rokometaši zmagali v Celju",
        content=_body("rokomet", 10) + " " + paywall,
    )
    assert compare_articles(unrelated, existing) is None


def test_generic_short_title_and_recurring_column_do_not_false_positive():
    # Short generic title "Vreme" with different body.
    vreme_1 = DedupArticle(
        article_id=20,
        url="https://rtvslo.si/vreme-1",
        provider_key="rtv",
        title="Vreme",
        content=_body("sonce", 50),
    )
    vreme_2 = DedupArticle(
        article_id=None,
        url="https://rtvslo.si/vreme-2",
        provider_key="rtv",
        title="Vreme",
        content=_body("dez", 50),
    )
    assert compare_articles(vreme_2, vreme_1) is None

    # Long recurring column title with totally different bodies on two days.
    col_1 = DedupArticle(
        article_id=21,
        url="https://rtvslo.si/pregled-pon",
        provider_key="rtv",
        title="Dnevni pregled najpomembnejših dogodkov doma in po svetu",
        content=_body("ponedeljek", 80),
    )
    col_2 = DedupArticle(
        article_id=None,
        url="https://rtvslo.si/pregled-tor",
        provider_key="rtv",
        title="Dnevni pregled najpomembnejših dogodkov doma in po svetu",
        content=_body("torek", 80),
    )
    assert compare_articles(col_2, col_1) is None


def test_sta_no_body_near_duplicate_title_and_html_summary_detected():
    existing = DedupArticle(
        article_id=30,
        url="https://www.sta.si/1001",
        provider_key="sta",
        title="Vlada potrdila predlog sprememb zakona o zdravstvu",
        summary=(
            "<p>Vlada je na današnji redni seji potrdila predlog sprememb zakona o "
            "zdravstvu, ki prinaša krajše čakalne vrste v javnih bolnišnicah.</p>"
        ),
        content=None,
    )
    # Slightly tweaked title + expanded RSS summary with HTML markup.
    incoming = DedupArticle(
        article_id=None,
        url="https://www.sta.si/1002",
        provider_key="sta",
        title="Vlada je potrdila predlog sprememb zakona o zdravstvu (dopolnjeno)",
        summary=(
            '<img src="https://sta.si/img.jpg"/><p>Vlada je na današnji redni seji '
            "potrdila predlog sprememb zakona o zdravstvu, ki prinaša krajše čakalne "
            "vrste v javnih bolnišnicah. Minister je dodal pojasnila.</p>"
        ),
        content=None,
    )
    match = compare_articles(incoming, existing)
    assert match is not None
    assert match.reason == REASON_TITLE
    assert match.canonical_article_id == 30


def test_embedding_near_duplicate_and_distinct_followup_behavior():
    # Without body (e.g. STA), standalone cosine >= 0.95 flags near-duplicate.
    existing = DedupArticle(
        article_id=40,
        url="https://www.sta.si/2001",
        provider_key="sta",
        title="Vlada potrdila spremembe davčne zakonodaje",
        summary="Vlada je potrdila spremembe davkov.",
        embedding=[1.0, 0.0],
    )
    rewritten = DedupArticle(
        article_id=None,
        url="https://www.sta.si/2002",
        provider_key="sta",
        title="Davčne spremembe dobile zeleno luč izvršne oblasti",
        summary="Izvršna oblast je dala soglasje davčnim spremembam.",
        embedding=_unit_at(0.96),
    )
    match = compare_articles(rewritten, existing)
    assert match is not None
    assert match.reason == REASON_EMBEDDING

    # Distinct same-provider follow-up in the same story (cosine 0.84) is NOT dropped.
    followup = DedupArticle(
        article_id=None,
        url="https://www.sta.si/2003",
        provider_key="sta",
        title="Opozicija ostra do vladnih davčnih sprememb",
        summary="Opozicijske stranke so napovedale amandmaje v parlamentu.",
        embedding=_unit_at(0.84),
    )
    assert compare_articles(followup, existing) is None

    # Corroborated band (0.92 + matching summary) IS caught.
    corroborated = DedupArticle(
        article_id=None,
        url="https://www.sta.si/2004",
        provider_key="sta",
        title="Spremembe davčne zakonodaje potrjene na vladi",
        summary="Vlada je potrdila spremembe davkov v parlamentarnem postopku.",
        embedding=_unit_at(0.92),
    )
    match_corr = compare_articles(corroborated, existing)
    assert match_corr is not None
    assert match_corr.reason == REASON_EMBEDDING


def test_long_disjoint_bodies_prevent_embedding_false_positive():
    report = DedupArticle(
        article_id=50,
        url="https://24ur.com/porocilo",
        provider_key="24ur",
        title="Vlada potrdila zakon o zdravstvu",
        summary="Vlada je potrdila zakon o zdravstvu.",
        content=_body("porocilo", 100),
        embedding=[1.0, 0.0],
    )
    explainer = DedupArticle(
        article_id=None,
        url="https://24ur.com/analiza",
        provider_key="24ur",
        title="Kaj spremembe v zdravstvu pomenijo za bolnike in zdravnike",
        summary="Analiza zakona o zdravstvu, ki ga je potrdila vlada.",
        content=_body("analiza", 100),
        embedding=_unit_at(0.96),
    )
    assert compare_articles(explainer, report) is None


def test_dedup_index_prioritizes_stronger_reason():
    idx = DedupIndex(
        [
            DedupArticle(
                article_id=1,
                url="https://24ur.com/a",
                provider_key="24ur",
                title="Vlada sprejela proračun za prihodnje leto",
                embedding=[1.0, 0.0],
            ),
            DedupArticle(
                article_id=2,
                url="https://24ur.com/b",
                provider_key="24ur",
                title="Drug naslov",
                content=_body("proracun", 120),
                embedding=[0.0, 1.0],
            ),
        ]
    )
    incoming = DedupArticle(
        article_id=None,
        url="https://24ur.com/c",
        provider_key="24ur",
        title="Vlada sprejela proračun za prihodnje leto",
        content=_body("proracun", 120),
        embedding=[1.0, 0.0],
    )
    match = idx.find_duplicate(incoming)
    assert match is not None
    assert match.reason == REASON_CONTENT
    assert match.canonical_article_id == 2


def test_find_story_duplicates_keeps_earliest_and_distinct_articles():
    body = _body("novica", 100)
    members = [
        DedupArticle(
            article_id=2,
            url="https://24ur.com/dup",
            provider_key="24ur",
            title="Vlada sprejela zakon o zdravstvu (dopolnjeno)",
            content=body,
            published_at=NOW + timedelta(minutes=20),
        ),
        DedupArticle(
            article_id=1,
            url="https://24ur.com/orig",
            provider_key="24ur",
            title="Vlada sprejela zakon o zdravstvu",
            content=body,
            published_at=NOW,
        ),
        DedupArticle(
            article_id=3,
            url="https://24ur.com/reaction",
            provider_key="24ur",
            title="Opozicija kritična do zakona o zdravstvu",
            content=_body("opozicija", 100),
            published_at=NOW + timedelta(hours=1),
        ),
        DedupArticle(
            article_id=4,
            url="https://rtvslo.si/same-wire",
            provider_key="rtv",
            title="Vlada sprejela zakon o zdravstvu",
            content=body,
            published_at=NOW + timedelta(minutes=10),
        ),
    ]
    findings = find_story_duplicates(story_id=99, articles=members)
    assert len(findings) == 1
    assert findings[0].article_id == 2
    assert findings[0].canonical_article_id == 1
    assert findings[0].reason == REASON_CONTENT
