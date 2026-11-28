"""Key parsing and argument checks for scripts.map_clanek_stories (no database)."""

import argparse

import pytest

from app.config import CATEGORIES
from scripts.map_clanek_stories import (
    CATEGORY_KEYS,
    MAX_BATCH_SIZE,
    ClanekKeys,
    clanek_key,
    parse_args,
    parse_keys,
    resolution_for,
)


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "https://vidik.si/politika/clanek/vlada-sprejela-2026-09-14-05-26-4",
            "vlada-sprejela-2026-09-14-05-26-4",
        ),
        ("https://vidik.si/sport/clanek/123/", "123"),
        ("/kultura/clanek/odiseja%C5%BE-2026-07-18-18-16-1118", "odisejaž-2026-07-18-18-16-1118"),
        ("bare-slug-2026-10-01-10-00-1", "bare-slug-2026-10-01-10-00-1"),
        ("https://vidik.si/", None),
        ("https://vidik.si/zgodba/12", None),
        ("", None),
        ("# comment", None),
    ],
)
def test_clanek_key(text, expected):
    assert clanek_key(text) == expected


def test_parse_keys_splits_ids_and_slugs_like_the_web_app():
    keys = parse_keys(
        [
            "https://vidik.si/sport/clanek/42\n",
            "https://vidik.si/sport/clanek/007\n",  # leading zero: a slug, not id 7
            "https://vidik.si/sport/clanek/99999999999\n",  # beyond int4: a slug
            "nekaj-2026-10-01-10-00-3\n",
            "https://vidik.si/\n",
        ]
    )
    assert keys == ClanekKeys(
        ids=frozenset({42}),
        slugs=frozenset({"007", "99999999999", "nekaj-2026-10-01-10-00-3"}),
    )


def test_parse_keys_reads_a_search_console_csv():
    keys = parse_keys(
        [
            "url,status,clicks\n",
            "https://vidik.si/kriminal/clanek/napad-2026-09-14-05-26-4,200,54\n",
            "https://vidik.si/,200,31\n",
            "https://vidik.si/sport/clanek/5,404,1\n",
        ]
    )
    assert keys.slugs == {"napad-2026-09-14-05-26-4"}
    assert keys.ids == {5}
    assert len(keys) == 2
    assert keys.skipped == 1  # the home page row


@pytest.mark.parametrize(
    "stories,expected", [(0, "no_story"), (1, "one_story"), (2, "majority"), (7, "majority")]
)
def test_resolution_for(stories, expected):
    assert resolution_for(stories) == expected


def test_batch_size_is_capped_by_the_bind_parameter_limit():
    assert parse_args(["--batch-size", str(MAX_BATCH_SIZE)]).batch_size == MAX_BATCH_SIZE
    with pytest.raises(SystemExit):
        parse_args(["--batch-size", str(MAX_BATCH_SIZE + 1)])
    with pytest.raises(SystemExit):
        parse_args(["--settle-days", "-1"])


def test_defaults():
    args = parse_args([])
    assert args.dry_run is False
    assert args.keys_file is None
    assert args.limit is None
    assert args.settle_days == 3
    assert args.pause == 0.0
    assert parse_args(["--pause", "0.2"]).pause == 0.2
    with pytest.raises(SystemExit):
        parse_args(["--pause", "-1"])


def test_category_keys_match_the_scraper_config():
    assert set(CATEGORY_KEYS) == {category.key for category in CATEGORIES}


@pytest.mark.parametrize(
    "header",
    ["﻿url,clicks\n", "Top pages,Clicks,Impressions,CTR,Position\n", '"URL","Clicks"\n'],
)
def test_parse_keys_finds_the_url_column(header):
    keys = parse_keys([header, "https://vidik.si/sport/clanek/foo-2026-10-01-10-00-1,12,40\n"])
    assert keys.slugs == {"foo-2026-10-01-10-00-1"}


def test_parse_keys_without_header_ignores_trailing_columns():
    keys = parse_keys(["https://vidik.si/sport/clanek/foo-2026-10-01-10-00-1,12,40\n", "7\n"])
    assert keys == ClanekKeys(ids=frozenset({7}), slugs=frozenset({"foo-2026-10-01-10-00-1"}))
