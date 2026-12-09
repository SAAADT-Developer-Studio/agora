from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.clusterer.generate_cluster_titles import generate_cluster_titles


def _articles(*titles: str):
    published = datetime(2026, 11, 1, tzinfo=timezone.utc)
    return [SimpleNamespace(title=title, published_at=published) for title in titles]


class _Message:
    def __init__(self, content: str, finish_reason: str | None = "stop"):
        self.content = content
        self.response_metadata = {"finish_reason": finish_reason}


@pytest.mark.asyncio
async def test_binds_max_tokens_and_returns_generated_title():
    model = MagicMock()
    model.bind.return_value = model
    model.abatch = AsyncMock(return_value=[_Message("Skupni naslov")])

    titles = await generate_cluster_titles([_articles("Prvi", "Drugi")], model)

    assert titles == ["Skupni naslov"]
    model.bind.assert_called_once_with(max_tokens=200)


@pytest.mark.asyncio
async def test_truncated_title_falls_back_to_first_article_title(caplog):
    model = MagicMock()
    model.bind.return_value = model
    model.abatch = AsyncMock(return_value=[_Message("Obrezan naslov", "length")])

    with caplog.at_level("WARNING"):
        titles = await generate_cluster_titles([_articles("Prvi", "Drugi")], model)

    assert titles == ["Prvi"]
    assert "finish_reason=length" in caplog.text


@pytest.mark.asyncio
async def test_exception_falls_back_to_first_article_title():
    model = MagicMock()
    model.bind.return_value = model
    model.abatch = AsyncMock(return_value=[RuntimeError("boom")])

    titles = await generate_cluster_titles([_articles("Prvi")], model)

    assert titles == ["Prvi"]
