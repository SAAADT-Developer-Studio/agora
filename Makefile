.PHONY: scraper scraper-dev test run migrate migrate-rev migrate-check \
	rank-clusters map-clanek-stories export-ranking-sample export-articles sync-images clusterer clusterer-dev \
	replay-export replay

# All targets assume the repo root. One .venv lives here.

scraper:
	uv sync --package scraper

scraper-dev:
	uv sync --package scraper --group dev --group test

clusterer:
	uv sync --package clusterer

clusterer-dev:
	uv sync --package clusterer --group test

# Replay the clusterer over past articles. See clusterer/replay.py.
#   make replay-export start=2026-10-19T00:00 hours=24 name=oct19
#   make replay name=oct19 [ARGS="--no-llm"]
replay-export:
	uv run --package clusterer python -m clusterer.replay export --start "$(start)" --hours "$(or $(hours),24)" --out "$(name)"

replay:
	uv run --package clusterer python -m clusterer.replay run "$(name)" $(ARGS)

test:
	uv run --package scraper --directory scraper pytest
	uv run --package clusterer --directory clusterer pytest

run:
	uv run --package scraper --directory scraper python3 -m app.main

migrate:
	uv run --package database alembic -c packages/database/alembic.ini upgrade head

migrate-rev:
	uv run --package database alembic -c packages/database/alembic.ini revision --autogenerate -m "$(m)"

migrate-check:
	uv run --package database alembic -c packages/database/alembic.ini check

rank-clusters:
	uv run --package scraper --directory scraper python3 -m scripts.rank_clusters $(ARGS)

# ARGS="--dry-run", "--keys-file urls.csv", "--limit 1000" (see the script docstring)
map-clanek-stories:
	uv run --package scraper --directory scraper python3 -m scripts.map_clanek_stories $(ARGS)

export-ranking-sample: export-articles

export-articles: DAYS ?= 5
export-articles:
	uv run --package scraper --directory scraper python3 -m scripts.export_articles --days "$(DAYS)" $(if $(OUTPUT),--output "$(OUTPUT)") $(ARGS)

sync-images:
	uv run --package scraper --directory scraper python3 -m scripts.sync_images_script
