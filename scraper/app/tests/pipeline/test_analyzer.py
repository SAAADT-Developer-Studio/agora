from unittest.mock import AsyncMock, MagicMock

import pytest

from app.pipeline.analyzer import analyze_articles


@pytest.mark.asyncio
async def test_analyze_articles_binds_max_tokens():
    structured = MagicMock()
    structured.abatch = AsyncMock(return_value=[])
    model = MagicMock()
    model.bind.return_value = model
    model.with_structured_output.return_value = structured

    results = await analyze_articles([], [], model)

    assert results == []
    model.bind.assert_called_once_with(max_tokens=1000)
    model.with_structured_output.assert_called_once()
