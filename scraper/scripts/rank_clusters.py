"""Record observation scores for recent streaming stories.

The score is observation-only. It is not an input to feed ordering, and this
command does not update story rows or any cluster table. Each run inserts
``story_rank`` rows and one ``ranking_run`` row with ``source='story'``.

Stories whose score inputs are unchanged since they were last scored are not
fully scored. Their observation is a freshness and momentum update from stored
components. ``--full-rescore`` or ``RANKING_FORCE_FULL_RESCORE=1`` scores
every story. A full sweep also runs when the last one is older than
``RANKING_FULL_RESCORE_HOURS`` (default 24) or when
``RANKING_FULL_RESCORE_EVERY_N_RUNS`` succeeded story runs have finished.

Full component summaries are kept only on the latest row per story. After
scoring, the run deletes ``story_rank`` rows older than the retention window
and finished ``source='story'`` runs that no longer have any. Cluster rows,
story rows, and ``source='cluster'`` ranking runs are left in place.

Settings come from ``scraper/config/ranking.yaml`` unless ``--config`` points
at another YAML or JSON file. A missing file is logged and the run uses the
hardcoded Python defaults. An invalid file exits non-zero and is logged.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import signal
import time


# Transaction-scoped, so it also works through transaction-pooling proxies.
# A dedicated connection holds it while batch connections commit their results.
RANKING_LOCK_KEY = 726_264_001

# Same horizon /novo uses: story.last_article_published_at within 14 days.
DEFAULT_STORY_WINDOW_DAYS = 14
# Independent of --days. A one-off shorter window must not delete the history
# the scheduled 14-day run still records.
STORY_RANK_RETENTION_DAYS = DEFAULT_STORY_WINDOW_DAYS
STORY_RANK_RETENTION_BATCH = 1000


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


@contextmanager
def ranking_session():
    from database.unit_of_work import database_session
    from sqlalchemy import text

    with database_session() as uow:
        uow.session.execute(text("SET LOCAL statement_timeout = '120s'"))
        yield uow


def finish_run(run_id: int, status: str, *, error: str | None = None,
               failed_story_id: int | None = None, expired_count: int | None = None) -> None:
    from database.schema import RankingRun
    from sqlalchemy import update

    values = dict(
        status=status, finished_at=datetime.now(timezone.utc),
        error=error, failed_story_id=failed_story_id,
    )
    if expired_count is not None:
        values["expired_count"] = expired_count
    with ranking_session() as uow:
        uow.session.execute(update(RankingRun).where(RankingRun.id == run_id).values(**values))


def _deleted_rows(result) -> int:
    count = getattr(result, "rowcount", None)
    if count is None or count < 0:
        return 0
    return count


def _delete_batches(sql: str, params: dict, *, guard) -> int:
    """Run a bounded DELETE until a batch removes fewer rows than the limit.

    Each batch commits on its own. ``guard`` holds the advisory lock; touching
    it keeps that transaction inside its idle timeout.
    """
    from sqlalchemy import text

    removed_total = 0
    while True:
        with ranking_session() as uow:
            removed = _deleted_rows(uow.session.execute(text(sql), params))
        removed_total += removed
        guard.session.execute(text("SELECT 1"))
        if removed < STORY_RANK_RETENTION_BATCH:
            return removed_total


def retain_story_observations(cutoff: datetime, *, guard) -> int:
    """Delete old story observations. Return how many story_rank rows went.

    Only ``story_rank`` and finished ``ranking_run`` rows with ``source='story'``
    are deleted. A ``running`` story run is left for abandoned-run recovery.
    ``source='cluster'`` runs, stories, and cluster rows are not modified.
    """
    expired = _delete_batches(
        """
        DELETE FROM story_rank
        WHERE (ranking_run_id, story_id) IN (
            SELECT ranking_run_id, story_id
            FROM story_rank
            WHERE ranked_at < :cutoff
            ORDER BY ranked_at
            LIMIT :batch
        )
        """,
        {"cutoff": cutoff, "batch": STORY_RANK_RETENTION_BATCH},
        guard=guard,
    )
    _delete_batches(
        """
        DELETE FROM ranking_run
        WHERE id IN (
            SELECT id FROM ranking_run
            WHERE source = 'story'
              AND status <> 'running'
              AND evaluated_at < :cutoff
              AND NOT EXISTS (
                  SELECT 1 FROM story_rank
                  WHERE story_rank.ranking_run_id = ranking_run.id
              )
            ORDER BY id
            LIMIT :batch
        )
        """,
        {"cutoff": cutoff, "batch": STORY_RANK_RETENTION_BATCH},
        guard=guard,
    )
    return expired


def _score_pages(
    args, config, *, run_id, evaluated_at, since, guard, scored, skipped, failure,
    force_full, config_fingerprint, stamp,
):
    """Score stories one committed page at a time. There is no cluster expiry pass.

    Unchanged stories take the cheap path and are not counted as full rescores.
    Returns scored, skipped, full, incremental, and seconds spent looking up
    inputs, fully scoring, and incrementally updating.
    """
    from sqlalchemy import text, update
    from database.schema import RankingRun
    from app.ranking.incremental import classify_story
    from app.ranking.job import score_story
    from app.ranking.stories import (
        load_article_bodies, load_body_revisions, load_like_counts, load_stored_scores,
        load_story_batch,
    )

    after_id = 0
    full_count = incremental_count = 0
    lookup_seconds = full_seconds = incremental_seconds = 0.0
    while True:
        batch_scored = batch_skipped = 0
        batch_full = batch_incremental = 0
        with ranking_session() as uow:
            stories = load_story_batch(
                uow.session, since=since, after_id=after_id, limit=args.batch_size,
                ranking_run_id=run_id,
            )
            if not stories:
                break
            started = time.perf_counter()
            article_ids = [
                membership.article.id
                for story in stories for membership in story.memberships
                if membership.article is not None and membership.article.id is not None
            ]
            story_ids = [story.id for story in stories]
            revisions = load_body_revisions(uow.session, article_ids)
            likes = load_like_counts(uow.session, story_ids)
            states = load_stored_scores(uow.session, story_ids)
            decisions = [
                classify_story(
                    story, revisions, likes.get(story.id, 0), states.get(story.id),
                    config_fingerprint, stamp, evaluated_at, force_full=force_full,
                )
                for story in stories
            ]
            lookup_seconds += time.perf_counter() - started
            full_stories = [
                (story, decision)
                for story, decision in zip(stories, decisions, strict=True)
                if decision.mode == "full"
            ]
            cheap_stories = [
                (story, decision)
                for story, decision in zip(stories, decisions, strict=True)
                if decision.mode == "cheap"
            ]
            started = time.perf_counter()
            load_article_bodies(uow.session, [
                story for story, _decision in full_stories
                if story.memberships and story.merged_into_story_id is None
            ])
            for story, decision in full_stories:
                failure["story_id"] = story.id
                outcome = score_story(
                    story, evaluated_at, config,
                    dry_run=args.dry_run, ranking_run_id=run_id, decision=decision,
                )
                if outcome == "scored":
                    batch_scored += 1
                    batch_full += 1
                    if batch_scored % 25 == 0:
                        logging.info("Calculated %d scores so far", scored + batch_scored)
                elif outcome == "skipped":
                    batch_skipped += 1
            full_seconds += time.perf_counter() - started
            started = time.perf_counter()
            for story, decision in cheap_stories:
                failure["story_id"] = story.id
                outcome = score_story(
                    story, evaluated_at, config,
                    dry_run=args.dry_run, ranking_run_id=run_id, decision=decision,
                )
                if outcome == "scored":
                    batch_scored += 1
                    batch_incremental += 1
                    if batch_scored % 25 == 0:
                        logging.info("Calculated %d scores so far", scored + batch_scored)
                elif outcome == "skipped":
                    batch_skipped += 1
            incremental_seconds += time.perf_counter() - started
            failure["story_id"] = None
            after_id = stories[-1].id
            if run_id is not None:
                # Counts and their scores commit together. A failed batch
                # cannot inflate the persisted progress counters.
                uow.session.execute(update(RankingRun).where(RankingRun.id == run_id).values(
                    scored_count=scored + batch_scored,
                    skipped_count=skipped + batch_skipped,
                ))
            # Abort this batch if the connection holding the lock died.
            guard.session.execute(text("SELECT 1"))
        scored += batch_scored
        skipped += batch_skipped
        full_count += batch_full
        incremental_count += batch_incremental
        logging.info(
            "Run %s%s: %d scored, %d skipped, %d full, %d incremental",
            run_id, " (dry run; no writes)" if args.dry_run else "",
            scored, skipped, full_count, incremental_count,
        )
    return (
        scored, skipped, full_count, incremental_count,
        full_seconds, incremental_seconds, lookup_seconds,
    )


def run_ranking(args, config) -> None:
    from sqlalchemy import text, update
    from database.schema import RankingRun
    from app.ranking.engine import ALGORITHM_VERSION
    from app.ranking.persistence import RANKING_SOURCE_STORY

    with ranking_session() as guard:
        if not guard.session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                    {"key": RANKING_LOCK_KEY}):
            logging.info("Another ranking run is active; skipping this invocation")
            return
        # The worker is bounded to 25 minutes by the deployed service. Keep its
        # lock transaction alive between batches, including expensive scoring.
        guard.session.execute(text("SET LOCAL idle_in_transaction_session_timeout = '30min'"))
        # A failed migration leaves the timer enabled. Exit 0 instead of
        # raising every half hour until story_rank exists. Do this before
        # inserting a ranking_run: that insert needs the source column too.
        if guard.session.scalar(text("SELECT to_regclass('story_rank')")) is None:
            logging.error(
                "story_rank is missing; skipping this ranking run until migrations create it"
            )
            return
        if guard.session.scalar(text("SELECT to_regclass('story_rank_state')")) is None:
            logging.error(
                "story_rank_state is missing; skipping this ranking run until migrations create it"
            )
            return
        from app.ranking.incremental import (
            algorithm_stamp, config_fingerprint, run_should_fully_rescore,
        )
        from app.ranking.persistence import last_full_rescore_at, succeeded_story_runs_since

        evaluated_at = datetime.now(timezone.utc)
        since = evaluated_at - timedelta(days=args.days)
        settings = args.rescore
        last_full = last_full_rescore_at(guard.session)
        runs_since = (
            succeeded_story_runs_since(guard.session, last_full)
            if last_full is not None and settings.every_n_runs > 0 else 0
        )
        force_full, reason = run_should_fully_rescore(
            evaluated_at=evaluated_at, last_full_at=last_full,
            runs_since_full=runs_since, settings=settings,
        )
        fingerprint = config_fingerprint(config)
        stamp = algorithm_stamp()
        run_id = None
        if not args.dry_run:
            with ranking_session() as uow:
                # Owning the lock proves a previous running record was abandoned.
                uow.session.execute(update(RankingRun).where(RankingRun.status == "running").values(
                    status="interrupted", finished_at=evaluated_at,
                    error="Worker disappeared; detected by the next ranking run. Actual stop time unknown.",
                ))
                run = RankingRun(
                    evaluated_at=evaluated_at, started_at=evaluated_at, window_days=args.days,
                    algorithm_version=ALGORITHM_VERSION, config=config.model_dump(mode="json"),
                    source=RANKING_SOURCE_STORY, full_rescore=force_full,
                )
                uow.session.add(run)
                uow.session.flush()
                run_id = run.id

        logging.info(
            "Ranking run %s scores stories with last_article_published_at >= %s (%s)",
            run_id if run_id is not None else "dry-run", since, reason,
        )
        scored = skipped = expired = 0
        full_count = incremental_count = 0
        full_seconds = incremental_seconds = lookup_seconds = 0.0
        failure = {"story_id": None}
        try:
            (
                scored, skipped, full_count, incremental_count,
                full_seconds, incremental_seconds, lookup_seconds,
            ) = _score_pages(
                args, config, run_id=run_id, evaluated_at=evaluated_at, since=since,
                guard=guard, scored=scored, skipped=skipped, failure=failure,
                force_full=force_full, config_fingerprint=fingerprint, stamp=stamp,
            )
            if run_id is not None:
                guard.session.execute(text("SELECT 1"))
                finish_run(run_id, "succeeded")
        except BaseException as exc:
            if run_id is not None:
                try:
                    finish_run(
                        run_id, "failed" if isinstance(exc, Exception) else "interrupted",
                        error=f"{type(exc).__name__}: {exc}"[:2000],
                        failed_story_id=failure["story_id"],
                    )
                except Exception:
                    logging.exception("Could not finalize ranking run %s; next run will recover it", run_id)
            logging.exception("Ranking run %s stopped; current batch rolled back", run_id)
            raise
        if run_id is not None:
            # Scores are already committed. Retention must not turn that into
            # a failed run, or the timer looks like scoring broke.
            try:
                cutoff = evaluated_at - timedelta(days=STORY_RANK_RETENTION_DAYS)
                expired = retain_story_observations(cutoff, guard=guard)
                with ranking_session() as uow:
                    uow.session.execute(update(RankingRun).where(RankingRun.id == run_id).values(
                        expired_count=expired,
                    ))
            except Exception:
                logging.exception(
                    "Retention for ranking run %s failed; scored rows are already saved",
                    run_id,
                )
                expired = 0
        logging.info(
            "Finished run %s%s: %d scored, %d expired, %d skipped. "
            "Full rescores: %d in %.3fs. Incremental updates: %d in %.3fs. "
            "Input lookup: %.3fs. Evaluation time: %s",
            run_id, " (dry run; no writes)" if args.dry_run else "",
            scored, expired, skipped, full_count, full_seconds, incremental_count,
            incremental_seconds, lookup_seconds, evaluated_at,
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days", type=positive_int, default=DEFAULT_STORY_WINDOW_DAYS,
        help="Score stories whose latest article was published within this many days (default: 14)",
    )
    parser.add_argument("--batch-size", type=positive_int, default=100, help="Stories per transaction (default: 100)")
    parser.add_argument(
        "--config", type=Path, default=None,
        help=(
            "YAML or JSON {version, parameters} file "
            "(default: scraper/config/ranking.yaml). "
            "A missing file is logged and the run falls back to hardcoded defaults. "
            "An invalid file fails the run."
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview scores without any database writes")
    parser.add_argument(
        "--full-rescore", action="store_true",
        help="Score every story, ignoring input fingerprints. Same as RANKING_FORCE_FULL_RESCORE=1",
    )
    args = parser.parse_args(argv)

    # --help requires neither a database URL nor any LLM/API credentials.
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from app.ranking.config_file import (
        RankingConfigFileError, load_ranking_job_config, packaged_ranking_config_path,
    )

    config_path = args.config if args.config is not None else packaged_ranking_config_path()
    args.config = config_path
    try:
        config = load_ranking_job_config(config_path)
    except RankingConfigFileError as exc:
        logging.error("%s", exc)
        raise SystemExit(1) from exc
    if config_path.is_file():
        logging.info("Loaded ranking config %s version %s", config_path, config.version)
    from app.ranking.incremental import rescore_settings_from_env

    try:
        args.rescore = rescore_settings_from_env(os.environ, cli_force=args.full_rescore)
    except ValueError as exc:
        logging.error("%s", exc)
        raise SystemExit(1) from exc
    run_ranking(args, config)


def handle_termination(signum, frame) -> None:
    # GNU timeout/docker stop send SIGTERM. Unwind the active transaction and
    # persist interruption before exiting; SIGKILL is recovered on the next run.
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, handle_termination)
    main()
