"""Guards against the scraper's memory regressions.

The scraper and agora-ranking share a 2 GB host. Loading the legacy clustering
stack (hdbscan, umap, numba, pandas, scikit-learn) costs ~400 MB RSS, and
building new API clients every cycle kept memory growing.
"""

import asyncio
import os
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

SCRAPER_DIR = Path(__file__).resolve().parents[3]
HEAVY_MODULES = ("hdbscan", "umap", "numba", "pynndescent", "pandas", "sklearn")


@pytest.mark.parametrize("module", ["app.main", "app.pipeline.process"])
def test_import_does_not_load_legacy_clustering_stack(module):
    # A fresh interpreter: this test session may already have imported them.
    env = {
        **os.environ,
        "APP_ENV": "test",
        "OPENAI_API_KEY": "test",
        "OPENROUTER_API_KEY": "test",
        "DATABASE_URL": "postgresql://test.invalid/example",
        "PEXELS_API_KEY": "test",
    }
    code = (
        "import importlib, sys\n"
        f"importlib.import_module({module!r})\n"
        f"print(','.join(m for m in {HEAVY_MODULES!r} if m in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=SCRAPER_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == ""


def test_main_builds_api_clients_once_across_cycles(monkeypatch):
    main_module = import_module("app.main")

    embeddings_cls = Mock()
    chat_factory = Mock()

    async def noop():
        return None

    run = AsyncMock(side_effect=lambda *args: asyncio.create_task(noop()))
    cycles = 0

    async def fake_sleep(_seconds):
        nonlocal cycles
        cycles += 1
        if cycles == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(sys, "argv", ["app.main"])
    monkeypatch.setattr(main_module.NewsProviderService, "sync_providers", Mock())
    monkeypatch.setattr(main_module, "OpenAIEmbeddings", embeddings_cls)
    monkeypatch.setattr(main_module, "create_openrouter_chat_model", chat_factory)
    monkeypatch.setattr(main_module, "run", run)
    monkeypatch.setattr(main_module.asyncio, "sleep", fake_sleep)

    asyncio.run(main_module.main())

    assert run.await_count == 3
    embeddings_cls.assert_called_once()
    chat_factory.assert_called_once()
    for call in run.await_args_list:
        assert call.args[1] is embeddings_cls.return_value
        assert call.args[2] is chat_factory.return_value
