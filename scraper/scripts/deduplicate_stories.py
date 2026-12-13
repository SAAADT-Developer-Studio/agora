"""Find and remove same-provider duplicate articles from existing stories.

Usage (from repo root):
    make deduplicate-stories ARGS="--days 14 --dry-run"
    make deduplicate-stories ARGS="--days 14"
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Sequence

import dotenv
from sqlalchemy import select

from database.dedup import DedupArticle, DedupIndex
from database.schema import Article, ArticleDuplicate, Story, StoryArticle
from database.unit_of_work import UnitOfWork, database_session

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoryDuplicateFinding:
    story_id: int
    article_id: int
    url: str
    provider_key: str
    canonical_article_id: int
    reason: str
    similarity: float


def find_story_duplicates(
    story_id: int, articles: Sequence[DedupArticle]
) -> list[StoryDuplicateFinding]:
    """Return same-provider duplicate articles inside one story, keeping the earliest."""
    ordered = sorted(
        articles,
        key=lambda item: (
            item.published_at or datetime.min.replace(tzinfo=timezone.utc),
            item.article_id or 0,
        ),
    )
    index = DedupIndex()
    findings: list[StoryDuplicateFinding] = []
    for article in ordered:
        match = index.find_duplicate(article)
        if (
            match is not None
            and match.canonical_article_id is not None
            and article.article_id is not None
        ):
            findings.append(
                StoryDuplicateFinding(
                    story_id=story_id,
                    article_id=article.article_id,
                    url=article.url,
                    provider_key=article.provider_key,
                    canonical_article_id=match.canonical_article_id,
                    reason=match.reason,
                    similarity=match.similarity,
                )
            )
            continue
        index.add(article)
    return findings


def deduplicate_stories(
    uow: UnitOfWork,
    *,
    days: int | None = 14,
    dry_run: bool = False,
) -> list[StoryDuplicateFinding]:
    """Scan stories and remove duplicate same-provider memberships."""
    stmt = (
        select(
            StoryArticle.story_id,
            Article.id,
            Article.url,
            Article.news_provider_key,
            Article.title,
            Article.deck,
            Article.summary,
            Article.content,
            Article.embedding,
            Article.published_at,
        )
        .join(Article, Article.id == StoryArticle.article_id)
        .join(Story, Story.id == StoryArticle.story_id)
        .where(Story.merged_into_story_id.is_(None))
    )
    if days is not None:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        stmt = stmt.where(Story.last_article_published_at >= since)
    stmt = stmt.order_by(StoryArticle.story_id.asc(), Article.published_at.asc(), Article.id.asc())

    by_story: dict[int, list[DedupArticle]] = defaultdict(list)
    for row in uow.session.execute(stmt).tuples().all():
        story_id, article_id, url, provider_key, title, deck, summary, content, embedding, published_at = row
        by_story[story_id].append(
            DedupArticle(
                article_id=article_id,
                url=url,
                provider_key=provider_key,
                title=title,
                deck=deck,
                summary=summary,
                content=content,
                embedding=embedding,
                published_at=published_at,
            )
        )

    all_findings: list[StoryDuplicateFinding] = []
    for story_id, members in by_story.items():
        if len(members) < 2:
            continue
        findings = find_story_duplicates(story_id, members)
        for finding in findings:
            logger.info(
                "Story %d duplicate: article %d -> %d [%s] (%s, sim=%.3f) %s",
                finding.story_id,
                finding.article_id,
                finding.canonical_article_id,
                finding.provider_key,
                finding.reason,
                finding.similarity,
                finding.url,
            )
        all_findings.extend(findings)

    if not dry_run and all_findings:
        uow.stories.remove_memberships([f.article_id for f in all_findings])
        uow.articles.record_duplicates(
            [
                ArticleDuplicate(
                    url=f.url,
                    canonical_article_id=f.canonical_article_id,
                    news_provider_key=f.provider_key,
                    reason=f.reason,
                    similarity=f.similarity,
                )
                for f in all_findings
            ]
        )

    logger.info(
        "Scanned %d stories; %s %d duplicate membership(s)",
        len(by_story),
        "would remove" if dry_run else "removed",
        len(all_findings),
    )
    return all_findings


def main() -> None:
    dotenv.load_dotenv(dotenv.find_dotenv())
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Remove duplicate articles from existing stories.")
    parser.add_argument(
        "--days",
        type=int,
        default=14,
        help="Only inspect stories active within the last N days (default: 14).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="scan_all",
        help="Inspect all non-merged stories regardless of age.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report duplicates without modifying the database.",
    )
    args = parser.parse_args()

    with database_session() as uow:
        deduplicate_stories(
            uow,
            days=None if args.scan_all else args.days,
            dry_run=args.dry_run,
        )


if __name__ == "__main__":
    main()
