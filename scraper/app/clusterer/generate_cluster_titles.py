import logging
from typing import Sequence

from database.schema import Article
from langchain.chat_models import BaseChatModel

from app.utils.llm_errors import log_llm_exceptions

# Caps a runaway completion. Title replies measure p50 25, p99 38, max 46.
MAX_TOKENS = 200

logger = logging.getLogger(__name__)


def _finish_reason(result: object) -> str | None:
    metadata = getattr(result, "response_metadata", None)
    if not isinstance(metadata, dict):
        return None
    reason = metadata.get("finish_reason") or metadata.get("finishReason")
    return reason if isinstance(reason, str) else None


def _content(result: object) -> str | None:
    content = getattr(result, "content", result)
    return content if isinstance(content, str) else None


async def generate_cluster_titles(
    article_lists: list[list[Article]], base_model: BaseChatModel
) -> list[str]:
    # TODO: don't generate titles for clusters with only 1 article
    model = base_model.bind(max_tokens=MAX_TOKENS)

    inputs: list[str] = [
        "You are a professional Slovenian news editor. "
        + "Generate a descriptive and engaging collective title for the following news article titles. "
        + "Write it in slovenian, output only a single title, don't include any other text or try to output markdown. Use natural capitalization (capitalize first letter only).\n\n"
        + "\n".join(
            article.title
            for article in sorted(articles[:5], key=lambda a: a.published_at, reverse=True)
        )
        for articles in article_lists
    ]
    results: Sequence[object] = await model.abatch(
        inputs=list(inputs), return_exceptions=True
    )
    titles = []
    failures: list[object] = []
    for result, articles in zip(results, article_lists):
        content = _content(result)
        if isinstance(result, BaseException):
            titles.append(articles[0].title)
            failures.append(result)
        elif _finish_reason(result) == "length":
            logger.warning("Cluster title generation truncated (finish_reason=length)")
            titles.append(articles[0].title)
        elif content is not None:
            titles.append(content)
        else:
            titles.append(articles[0].title)
            failures.append(result)
    log_llm_exceptions("Failed to generate cluster titles", failures)
    return titles
