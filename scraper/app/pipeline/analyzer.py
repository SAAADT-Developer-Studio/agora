from langchain_core.embeddings import Embeddings
from langchain.chat_models import BaseChatModel
from pydantic import BaseModel, Field
from langchain_core.language_models import LanguageModelInput

from app.providers.news_provider import ExtractedArticle, ArticleMetadata
from app.utils.llm_errors import log_llm_exceptions
from app import config

# Caps a runaway completion. Measured successful replies: p50 176, p99 247, max 384.
MAX_TOKENS = 1000
MAX_CATEGORIES = 3

# One definition per key in config.CATEGORIES. The web app (agora-web-app
# app/config.ts) has a closed set of category routes, so foreign news and
# disasters map onto these keys instead of getting keys of their own.
CATEGORY_DEFINITIONS: dict[str, str] = {
    "politika": (
        "Politics and government in Slovenia or abroad: elections, parties, parliament, "
        "government decisions, diplomacy, wars and international relations, and official "
        "responses to disasters."
    ),
    "gospodarstvo": (
        "Economy and business: companies, markets, prices, jobs, taxes, energy and trade."
    ),
    "kriminal": (
        "Crime and justice: suspected or proven crimes, arrests, police investigations of "
        "wrongdoing, charges, trials and verdicts. Not accidents or disasters unless the "
        "article reports a suspected crime behind them."
    ),
    "sport": "Sport: competitions, results, athletes, clubs and sporting events.",
    "kultura": (
        "Culture and entertainment: arts, film, music, books, heritage, celebrities and events."
    ),
    "zdravje": (
        "Health: medicine, hospitals, public health, diseases and the health system."
    ),
    "okolje": (
        "Environment, nature and disasters: weather, climate, animals, natural disasters "
        "(avalanches, floods, earthquakes, wildfires) and accidents such as explosions, "
        "fires, transport crashes and industrial accidents, in Slovenia or abroad."
    ),
    "lokalno": (
        "Local Slovenian news: events in a specific Slovenian town, municipality or region "
        "that matter mainly to people there. Use it only for places in Slovenia."
    ),
    "tehnologija-znanost": (
        "Technology and science: research, discoveries, space, IT, AI and digital services."
    ),
}

CATEGORY_RULES = (
    "Category rules:\n"
    "- 'lokalno' means Slovenia only. Never use it for a story that happens outside Slovenia, "
    "even if it is about a single town, region, person or animal abroad (for example a "
    "village in Austria, Serbia or Croatia, or a zoo in Japan).\n"
    "- Foreign news has no category of its own. Classify it by its topic (for example "
    "'politika', 'gospodarstvo', 'okolje' or 'kultura').\n"
    "- Disasters and accidents (avalanches, floods, earthquakes, explosions, fires, crashes) "
    "go in 'okolje'. Add 'lokalno' only if they happened in Slovenia, and 'politika' if the "
    "story is about the official response, aid or solidarity. Use 'kriminal' only if the "
    "article reports a suspected crime, an arrest or charges.\n"
    "- Put the category that best describes the main topic first."
)


def category_guide() -> str:
    """Prompt section listing every allowed key with its definition and the scope rules."""
    lines = [
        f"- {category.key}: {CATEGORY_DEFINITIONS[category.key]}"
        for category in config.CATEGORIES
    ]
    return "Categories:\n" + "\n".join(lines) + "\n" + CATEGORY_RULES


def normalize_categories(categories: list[str]) -> list[str]:
    """Keep known keys in the model's order, without duplicates, capped at MAX_CATEGORIES."""
    allowed = {category.key for category in config.CATEGORIES}
    result: list[str] = []
    for value in categories:
        key = value.strip().casefold()
        if key in allowed and key not in result:
            result.append(key)
    return result[:MAX_CATEGORIES]


class ArticleAnalysis(BaseModel):
    """Structured output for article analysis by LLM."""

    summary: str = Field(description="The summary of the article in Slovenian")
    rank: int = Field(description="The importance rank of the article from 1 to 10")
    categories: list[str] = Field(
        description="At most 3 applicable category keys from the predefined list, most relevant first"
    )
    stock_image_search: str = Field(
        description="A short, general concept in English suitable for finding a relevant "
        "stock image. Avoid specific people, places, brands, or details. "
        "Example: 'business meeting', 'summer landscape', 'voting'. "
        "For articles about minors, choose an object or an empty setting such as 'empty classroom'."
    )
    is_paywalled: bool = Field(
        description=(
            "Whether access to the full article content requires payment. "
            "Do not set to true if the article is temporarily unlocked, "
            "fully visible, or just urges you to subscribe."
        )
    )
    mentions_minors: bool | None = Field(
        default=None,
        strict=True,
        description=(
            "Whether the article discusses anyone under 18, including unnamed minors. "
            "Use null if the available text is too sparse to tell."
        ),
    )


async def analyze_articles(
    article_metadatas: list[ArticleMetadata],
    extracted_articles: list[ExtractedArticle | None],
    base_model: BaseChatModel,
) -> list[ArticleAnalysis | None]:
    model = base_model.bind(max_tokens=MAX_TOKENS).with_structured_output(ArticleAnalysis)

    inputs: list[LanguageModelInput] = []
    for article_metadata, extracted_article in zip(article_metadatas, extracted_articles):
        summary = f"Summary: {article_metadata.summary}" if article_metadata.summary else ""
        deck = (
            f"Deck: {extracted_article.deck}"
            if extracted_article and extracted_article.deck
            else ""
        )
        content = (
            f"Content: {extracted_article.content}"
            if extracted_article and extracted_article.content
            else ""
        )
        prompt: str = (
            "You are a professional Slovenian journalist.\n"
            "Write a concise summary (max 3 sentences) of the following article in Slovenian.\n"
            f"Then, categorize the article into at most {MAX_CATEGORIES} categories from the list below. Order them by relevance.\n"
            f"{category_guide()}\n"
            "Use only the listed category keys, do not make up new ones.\n"
            "Also provide a rank from 1 to 10 for the article, based on the significance of its content to a Slovenian, who is interested in politics, economics or crime.\n"
            "Rank superflous content, like the horoscopes lower, and more important content, like controversial politics, crime, economics or news from Slovenian towns and regions higher.\n"
            "Set mentions_minors to true if the article discusses anyone under 18, including "
            "unnamed people and groups such as schoolchildren. Set it to true when the text "
            "reasonably suggests someone may be under 18.\n"
            f"Title: {article_metadata.title}\n"
            f"Published at: {article_metadata.published_at}\n"
            f"{summary}\n"
            f"{deck}\n"
            f"{content}"
        )
        inputs.append(prompt)
    results = await model.abatch(inputs=inputs, return_exceptions=True)
    log_llm_exceptions(
        "Article analysis failed",
        [r for r in results if isinstance(r, BaseException)],
    )
    return [r if isinstance(r, ArticleAnalysis) else None for r in results]


async def generate_embeddings(
    article_metadatas: list[ArticleMetadata],
    analyses: list[ArticleAnalysis],
    embeddings: Embeddings,
) -> list[list[float]]:
    documents = [
        f"{article.title}\n{analysis.summary}"
        for article, analysis in zip(article_metadatas, analyses)
    ]
    article_embeddings = await embeddings.aembed_documents(documents)
    return article_embeddings
