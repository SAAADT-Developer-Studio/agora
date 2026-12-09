import io
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest

import clusterer.judge as judge
from clusterer.assign import PromptArticle, StoryContext
from clusterer.assign import Verdict
from clusterer.judge import (
    build_merge_prompt,
    build_prompt,
    choose_story,
    parse_relation,
    parse_verdict,
    story_relation,
)

_DAY = datetime(2026, 10, 11, 9, tzinfo=timezone.utc)
_STORY = StoryContext(
    headline="Referendumi 11. oktobra",
    bullets=("Udeležba 54 %", "Zakon zavrnjen"),
    members=(PromptArticle("A", None, _DAY), PromptArticle("B", "sum")),
)


def _reply(relation: str, story: int = 1) -> io.BytesIO:
    content = json.dumps({"story": story, "relation": relation})
    payload = {"choices": [{"message": {"content": content}}], "usage": {"cost": 0.0001}}
    return io.BytesIO(json.dumps(payload).encode())


def test_prompt_numbers_candidate_stories_with_brief_and_dates() -> None:
    other = StoryContext(headline=None, bullets=(), members=(PromptArticle("C", None),))

    text = build_prompt(PromptArticle("Title", "  ", _DAY), [_STORY, other])

    assert text.startswith("You group Slovenian news into stories.\n")
    assert "opinion columns" in text
    assert (
        "Story 1:\nHeadline: Referendumi 11. oktobra\nKey points:\n- Udeležba 54 %\n"
        "- Zakon zavrnjen\nArticles:\n1. [2026-10-11] Title: A\n2. Title: B\n"
        "   Summary: sum\n\nStory 2:\nArticles:\n1. Title: C\n\n"
        "New article:\n[2026-10-11] Title: Title\n"
    ) in text
    assert "answer story 0" in text


def test_merge_prompt_shows_both_stories() -> None:
    other = StoryContext(headline=None, bullets=(), members=(PromptArticle("C", None),))

    text = build_merge_prompt(_STORY, other)

    assert "Story A:\nHeadline: Referendumi 11. oktobra\n" in text
    assert "Story B:\nArticles:\n1. Title: C\n" in text
    assert text.endswith("\nHow does story B relate to story A?")


def test_parse_relation() -> None:
    assert parse_relation('{"relation": "same_event"}') == "same_event"
    assert parse_relation('{"relation": "related_topic"}') == "related_topic"


def test_parse_relation_rejects_unknown() -> None:
    with pytest.raises(ValueError):
        parse_relation('{"relation": "yes"}')
    with pytest.raises(ValueError):
        parse_relation('{"same": true}')


def test_parse_verdict_maps_story_numbers_to_candidates() -> None:
    assert parse_verdict('{"story": 2, "relation": "development"}', 3) == Verdict(1, "development")
    assert parse_verdict('{"story": 0, "relation": "different"}', 3) == Verdict(None, "different")


def test_parse_verdict_treats_none_as_not_joining() -> None:
    verdict = parse_verdict('{"story": 0, "relation": "same_event"}', 2)

    assert verdict == Verdict(None, "related_topic")


@pytest.mark.parametrize("content", ['{"story": 3, "relation": "same_event"}', '{"story": -1, "relation": "different"}', '{"relation": "same_event"}'])
def test_parse_verdict_rejects_out_of_range(content: str) -> None:
    with pytest.raises(ValueError):
        parse_verdict(content, 2)


def test_choose_story_calls_openrouter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "primary")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: _reply("development", 2))

    verdict = choose_story(PromptArticle("t", "s"), [_STORY, _STORY])

    assert verdict == Verdict(1, "development")


def test_story_relation_uses_the_given_completer() -> None:
    prompts: list[str] = []

    def complete(prompt: str) -> str:
        prompts.append(prompt)
        return '{"relation": "same_event"}'

    assert story_relation(_STORY, _STORY, complete=complete) == "same_event"
    assert prompts[0].endswith("How does story B relate to story A?")


def test_missing_key_seeds_without_calling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    judge._missing_key_logged = False

    def urlopen(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("should not call OpenRouter")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert choose_story(PromptArticle("t", "s"), [_STORY]) is None
    assert story_relation(_STORY, _STORY) is None


def test_credit_error_uses_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "primary")
    monkeypatch.setenv("OPENROUTER_FALLBACK_API_KEY", "fallback")
    calls: list[str | None] = []

    def urlopen(request: urllib.request.Request, timeout: float = 0) -> object:
        calls.append(request.get_header("Authorization"))
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 402, "Payment Required", hdrs=None, fp=io.BytesIO(b"")
            )
        return _reply("same_event")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert choose_story(PromptArticle("t", "s"), [_STORY]) == Verdict(0, "same_event")
    assert calls == ["Bearer primary", "Bearer fallback"]


def test_other_http_error_does_not_use_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "primary")
    monkeypatch.setenv("OPENROUTER_FALLBACK_API_KEY", "fallback")
    calls: list[str | None] = []

    def urlopen(request: urllib.request.Request, timeout: float = 0) -> object:
        calls.append(request.get_header("Authorization"))
        raise urllib.error.HTTPError(
            request.full_url, 500, "Error", hdrs=None, fp=io.BytesIO(b"")
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    with pytest.raises(urllib.error.HTTPError):
        choose_story(PromptArticle("t", None), [_STORY])
    assert calls == ["Bearer primary"]


def test_sends_max_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "primary")
    bodies: list[dict] = []

    def urlopen(request: urllib.request.Request, timeout: float = 0) -> object:
        bodies.append(json.loads(request.data.decode()))
        return _reply("same_event")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert choose_story(PromptArticle("t", "s"), [_STORY]) == Verdict(0, "same_event")
    assert bodies[0]["max_tokens"] == 128


def test_length_finish_reason_is_logged_and_truncated_json_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "primary")

    def urlopen(request: urllib.request.Request, timeout: float = 0) -> object:
        payload = {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"content": '{"relation": "same'},
                }
            ]
        }
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    with caplog.at_level("WARNING"), pytest.raises(json.JSONDecodeError):
        choose_story(PromptArticle("t", "s"), [_STORY])
    assert "finish_reason=length" in caplog.text
