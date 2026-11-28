"""Record which story each legacy cluster_v2 page should redirect to.

Writes ``clanek_story_map``: one row per ``cluster_v2`` row with the story that
holds most of the cluster's articles (``one_story`` / ``majority``), or
``no_story`` and the cluster's own category. The web app reads it to 301
``/<category>/clanek/<slug>`` pages to ``/zgodba/<id>``.

Reads ``cluster_v2``, ``article_cluster``, ``article`` and ``story_article``;
writes only ``clanek_story_map``. Safe to re-run: rows are upserted, and a row
whose decision did not change is left alone (``decided_at`` keeps its time).

Clusters whose newest article is younger than ``--settle-days`` are skipped:
the story clusterer still assigns articles from its 3-day window, so their
story links are not final yet. Run again after that window has passed.

Scope:
  default          every cluster_v2 row, in id order, ``--batch-size`` at a time
  --keys-file F    only the URLs / slugs / ids in F (one per line, or a CSV
                   with a ``url`` column, e.g. a Search Console export)

``--dry-run`` reads and reports the same summary without writing. ``--pause``
waits between batches; on the 1-vCPU production database a full run (about
7M clusters) is best done at night with a short pause, e.g. ``--pause 0.2``.
"""

import argparse
import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import io
import logging
from pathlib import Path
import re
import sys
import time
from typing import Iterable, Iterator
from urllib.parse import unquote, urlparse

logger = logging.getLogger("map_clanek_stories")

# Same as the story clusterer's WINDOW_DAYS: after this, a cluster's articles
# have had their one chance at a story.
DEFAULT_SETTLE_DAYS = 3
DEFAULT_BATCH_SIZE = 2000
# The upsert binds 10 values per row; Postgres takes at most 65535 per statement.
MAX_BATCH_SIZE = 5000
STATEMENT_TIMEOUT = "120s"

INT4_MAX = 2_147_483_647
# The web app's parseArticleClusterKey: a canonical positive int4 is a cluster
# id; anything else (leading zeros included) is a slug.
_CLUSTER_ID = re.compile(r"^[1-9]\d{0,9}$")
_CLANEK_PATH = re.compile(r"^/[^/]+/clanek/([^/]+)/?$")


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def batch_size(value: str) -> int:
    number = positive_int(value)
    if number > MAX_BATCH_SIZE:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_BATCH_SIZE}")
    return number


def non_negative_float(value: str) -> float:
    number = float(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return number


def non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return number


@dataclass(frozen=True)
class ClanekKeys:
    ids: frozenset[int]
    slugs: frozenset[str]
    # Non-blank lines that are not a clanek URL or key (e.g. "/", "/zgodba/1").
    skipped: int = field(default=0, compare=False)

    def __len__(self) -> int:
        return len(self.ids) + len(self.slugs)


def clanek_key(text: str) -> str | None:
    """The ``:articleId`` part of a clanek URL, or the text itself if it is a bare key."""
    text = text.strip()
    if not text or text.startswith("#"):
        return None
    if "://" in text or text.startswith("/"):
        match = _CLANEK_PATH.match(urlparse(text).path)
        return unquote(match.group(1)) if match else None
    return text if "/" not in text else None


# Header names of the URL column: our exports say "url", Search Console's
# Pages export "Top pages" (or "Page" in older reports).
_URL_COLUMNS = {"url", "top pages", "page", "pages"}


def _url_values(lines: list[str]) -> list[str]:
    """The URL column of a CSV, or the lines themselves when there is no CSV header."""
    rows = list(csv.reader(io.StringIO("".join(lines))))
    if not rows:
        return []
    header = [cell.strip().lstrip("\ufeff").strip().lower() for cell in rows[0]]
    column = next((i for i, name in enumerate(header) if name in _URL_COLUMNS), None)
    if column is not None:
        return [row[column] for row in rows[1:] if len(row) > column]
    # No header: one key per line, but tolerate trailing CSV columns.
    return [row[0] for row in rows if row]


def parse_keys(lines: Iterable[str]) -> ClanekKeys:
    """Cluster ids and slugs from URLs, bare keys, or a CSV with a URL column."""
    values = _url_values(list(lines))
    ids: set[int] = set()
    slugs: set[str] = set()
    skipped = 0
    for value in values:
        key = clanek_key(value)
        if key is None:
            if value.strip() and not value.strip().startswith("#"):
                skipped += 1
            continue
        if _CLUSTER_ID.match(key) and int(key) <= INT4_MAX:
            ids.add(int(key))
        else:
            slugs.add(key)
    return ClanekKeys(frozenset(ids), frozenset(slugs), skipped)


def resolution_for(story_count: int) -> str:
    if story_count == 0:
        return "no_story"
    if story_count == 1:
        return "one_story"
    return "majority"


@dataclass
class Summary:
    resolutions: dict[str, int] = field(
        default_factory=lambda: {"one_story": 0, "majority": 0, "no_story": 0}
    )
    written: int = 0
    unchanged: int = 0
    unsettled: int = 0
    keys_not_found: int = 0

    @property
    def decided(self) -> int:
        return sum(self.resolutions.values())

    def lines(self, *, dry_run: bool) -> list[str]:
        out = [f"clusters decided: {self.decided}"]
        out += [f"  {name}: {count}" for name, count in self.resolutions.items()]
        if not dry_run:
            out.append(f"written (new or changed): {self.written}, unchanged: {self.unchanged}")
        out.append(f"skipped, newest article too recent: {self.unsettled}")
        if self.keys_not_found:
            out.append(f"keys with no cluster_v2 row: {self.keys_not_found}")
        return out


# One batch of clusters → one decision row each. Members are article_cluster
# rows; story_article has one row per article (uq_story_article_article_id),
# so the LEFT JOIN cannot fan out.
DECIDE_SQL = """
WITH clusters AS (
    SELECT c.id, c.slug FROM cluster_v2 c WHERE c.id = ANY(:ids)
),
members AS (
    SELECT ac.cluster_id, a.id AS article_id, a.published_at, a.categories, sa.story_id
    FROM article_cluster ac
    JOIN article a ON a.id = ac.article_id
    LEFT JOIN story_article sa ON sa.article_id = a.id
    WHERE ac.cluster_id = ANY(:ids)
),
totals AS (
    SELECT cluster_id,
           count(DISTINCT article_id) AS articles,
           count(DISTINCT article_id) FILTER (WHERE story_id IS NOT NULL) AS mapped,
           count(DISTINCT story_id) AS stories,
           max(published_at) AS newest
    FROM members GROUP BY cluster_id
),
top_story AS (
    SELECT DISTINCT ON (cluster_id) cluster_id, story_id, n
    FROM (
        SELECT cluster_id, story_id, count(DISTINCT article_id) AS n,
               max(published_at) AS newest
        FROM members WHERE story_id IS NOT NULL
        GROUP BY cluster_id, story_id
    ) per_story
    -- Most articles wins; then the story with the newest article; then the
    -- lowest id, so the same data always gives the same answer.
    ORDER BY cluster_id, n DESC, newest DESC, story_id
),
own_category AS (
    SELECT DISTINCT ON (m.cluster_id) m.cluster_id, lower(cat.value) AS category
    FROM members m
    CROSS JOIN LATERAL unnest(m.categories) WITH ORDINALITY AS cat(value, ord)
    WHERE lower(cat.value) = ANY(:category_keys)
    ORDER BY m.cluster_id, m.published_at DESC NULLS LAST, m.article_id DESC, cat.ord
)
SELECT c.id AS cluster_id,
       c.slug,
       top_story.story_id,
       coalesce(totals.articles, 0) AS cluster_article_count,
       coalesce(totals.mapped, 0) AS mapped_article_count,
       coalesce(totals.stories, 0) AS story_count,
       coalesce(top_story.n, 0) AS top_story_article_count,
       own_category.category,
       totals.newest AS newest_article_published_at
FROM clusters c
LEFT JOIN totals ON totals.cluster_id = c.id
LEFT JOIN top_story ON top_story.cluster_id = c.id
LEFT JOIN own_category ON own_category.cluster_id = c.id
ORDER BY c.id
"""

# Columns compared to decide whether an existing row changed.
_DECISION_COLUMNS = (
    "slug",
    "story_id",
    "resolution",
    "cluster_article_count",
    "mapped_article_count",
    "story_count",
    "top_story_article_count",
    "category",
    "newest_article_published_at",
)


def upsert_statement(decisions: list[dict]):
    """One multi-row upsert. RETURNING lists only rows inserted or changed."""
    from sqlalchemy import text
    from sqlalchemy.dialects.postgresql import insert
    from database.schema import ClanekStoryMap

    table = ClanekStoryMap.__table__
    stmt = insert(table).values(decisions)
    existing = ", ".join(f"clanek_story_map.{c}" for c in _DECISION_COLUMNS)
    excluded = ", ".join(f"EXCLUDED.{c}" for c in _DECISION_COLUMNS)
    return stmt.on_conflict_do_update(
        index_elements=[table.c.cluster_id],
        set_={
            **{c: getattr(stmt.excluded, c) for c in _DECISION_COLUMNS},
            "decided_at": text("now()"),
        },
        where=text(f"({existing}) IS DISTINCT FROM ({excluded})"),
    ).returning(table.c.cluster_id)


# app.config.CATEGORIES keys (a test keeps them equal). Copied rather than
# imported: app.config requires every scraper secret, and this script only
# needs DATABASE_URL.
CATEGORY_KEYS = (
    "politika",
    "gospodarstvo",
    "kriminal",
    "sport",
    "kultura",
    "zdravje",
    "okolje",
    "lokalno",
    "tehnologija-znanost",
)


def category_keys() -> list[str]:
    return list(CATEGORY_KEYS)


def next_cluster_ids(session, after: int, size: int) -> list[int]:
    from sqlalchemy import text

    return list(
        session.execute(
            text("SELECT id FROM cluster_v2 WHERE id > :after ORDER BY id LIMIT :size"),
            {"after": after, "size": size},
        ).scalars()
    )


def keyed_cluster_ids(session, keys: ClanekKeys) -> tuple[list[int], int]:
    """Cluster ids for the keys, and how many keys matched no cluster_v2 row."""
    from sqlalchemy import text

    rows = session.execute(
        text("SELECT id, slug FROM cluster_v2 WHERE id = ANY(:ids) OR slug = ANY(:slugs)"),
        {"ids": sorted(keys.ids), "slugs": sorted(keys.slugs)},
    ).all()
    found_ids = {row.id for row in rows}
    found_slugs = {row.slug for row in rows if row.slug is not None}
    # Counted per key: the id URL and the slug URL of one cluster are two keys.
    missing = len(keys.ids - found_ids) + len(keys.slugs - found_slugs)
    return sorted(found_ids), missing


def chunks(values: list[int], size: int, limit: int | None) -> Iterator[list[int]]:
    values = values if limit is None else values[:limit]
    for start in range(0, len(values), size):
        yield values[start : start + size]


def decide_batch(session, ids: list[int], *, settled_before: datetime, keys: list[str]):
    """Decision rows for settled clusters, and how many were too recent."""
    from sqlalchemy import text

    rows = session.execute(text(DECIDE_SQL), {"ids": ids, "category_keys": keys}).mappings()
    decided, unsettled = [], 0
    for row in rows:
        newest = row["newest_article_published_at"]
        if newest is not None and newest >= settled_before:
            unsettled += 1
            continue
        decision = dict(row)
        decision["resolution"] = resolution_for(decision["story_count"])
        decided.append(decision)
    return decided, unsettled


def run(
    session_factory,
    *,
    keys: ClanekKeys | None,
    batch_size: int,
    limit: int | None,
    settle_days: int,
    dry_run: bool,
    now: datetime | None = None,
    pause: float = 0.0,
) -> Summary:
    from sqlalchemy import text

    summary = Summary()
    settled_before = (now or datetime.now(timezone.utc)) - timedelta(days=settle_days)
    category_list = category_keys()

    keyed: Iterator[list[int]] | None = None
    if keys is not None:
        with session_factory() as session:
            session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
            ids, summary.keys_not_found = keyed_cluster_ids(session, keys)
        keyed = chunks(ids, batch_size, limit)

    after, seen, number = 0, 0, 0
    while limit is None or seen < limit:
        # One short transaction per batch: an interrupted run keeps its work,
        # and nothing holds a snapshot open across the whole table.
        with session_factory() as session:
            session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
            if keyed is not None:
                ids = next(keyed, [])
            else:
                size = batch_size if limit is None else min(batch_size, limit - seen)
                ids = next_cluster_ids(session, after, size)
            if not ids:
                break
            number += 1
            after, seen = ids[-1], seen + len(ids)

            decided, unsettled = decide_batch(
                session, ids, settled_before=settled_before, keys=category_list
            )
            summary.unsettled += unsettled
            for decision in decided:
                summary.resolutions[decision["resolution"]] += 1
            if dry_run:
                session.rollback()
            elif decided:
                written = len(session.execute(upsert_statement(decided)).all())
                summary.written += written
                summary.unchanged += len(decided) - written
        logger.info(
            "batch %d: %d clusters (ids %d-%d), %d decided, %d too recent",
            number,
            len(ids),
            ids[0],
            ids[-1],
            len(decided),
            unsettled,
        )
        if pause:
            # The database has one vCPU shared with the scraper and the site.
            time.sleep(pause)
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Map legacy cluster_v2 (clanek) pages to stories.",
    )
    parser.add_argument("--dry-run", action="store_true", help="report without writing")
    parser.add_argument(
        "--keys-file",
        type=Path,
        help="only these URLs / slugs / ids (one per line, or a CSV with a url column)",
    )
    parser.add_argument("--limit", type=positive_int, help="stop after this many clusters")
    parser.add_argument(
        "--batch-size",
        type=batch_size,
        default=DEFAULT_BATCH_SIZE,
        help=f"clusters per transaction, at most {MAX_BATCH_SIZE} (default %(default)s)",
    )
    parser.add_argument(
        "--settle-days",
        type=non_negative_int,
        default=DEFAULT_SETTLE_DAYS,
        help="skip clusters with an article newer than this (default %(default)s)",
    )
    parser.add_argument(
        "--pause",
        type=non_negative_float,
        default=0.0,
        help="seconds to wait between batches, to leave the database room (default 0)",
    )
    return parser.parse_args(argv)


def session_factory():
    from database.unit_of_work import database_session
    from contextlib import contextmanager

    @contextmanager
    def factory():
        with database_session() as uow:
            yield uow.session

    return factory


def main(argv: list[str] | None = None, *, sessions=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args(argv)

    keys = None
    if args.keys_file is not None:
        keys = parse_keys(args.keys_file.read_text(encoding="utf-8-sig").splitlines(keepends=True))
        logger.info(
            "%d keys from %s (%d lines skipped: not a clanek URL)",
            len(keys),
            args.keys_file,
            keys.skipped,
        )
        if not keys:
            logger.error("no clanek keys found in %s", args.keys_file)
            return 2

    summary = run(
        sessions or session_factory(),
        keys=keys,
        batch_size=args.batch_size,
        limit=args.limit,
        settle_days=args.settle_days,
        dry_run=args.dry_run,
        pause=args.pause,
    )
    for line in summary.lines(dry_run=args.dry_run):
        logger.info(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
