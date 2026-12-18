"""The adapter for a local OpenAI-compatible model server (the DGX's fast
server, owner 2026-12-18): one non-streaming chat completion per call, and a
probe that says whether the server answers. No network: a fake `post`/`get`."""

from __future__ import annotations

import pytest

from firm.models.openai_local import OpenAILocalProvider, answers


def test_a_chat_posts_one_completion_and_reads_its_tokens() -> None:
    sent = []

    def post(url, body, *, timeout):
        sent.append((url, body, timeout))
        return {
            "choices": [{"message": {"role": "assistant", "content": "hello"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        }

    p = OpenAILocalProvider("http://model-host:8001/v1/", reasoning_effort="none", post=post)
    out = p.chat("m-1", [{"role": "user", "content": "hi"}], timeout=30)
    assert (out.text, out.input_tokens, out.output_tokens, out.cost_gbp) == ("hello", 12, 3, 0.0)
    ((url, body, timeout),) = sent
    assert url == "http://model-host:8001/v1/chat/completions" and timeout == 30
    assert body == {
        "model": "m-1",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
        "reasoning_effort": "none",
    }


def test_no_effort_is_sent_when_unset() -> None:
    sent = []

    def post(url, body, *, timeout):
        sent.append(body)
        return {"choices": [{"message": {"content": ""}}], "usage": {}}

    OpenAILocalProvider("http://h:1/v1", post=post).chat("m", [], timeout=1)
    assert "reasoning_effort" not in sent[0]


def test_an_error_reply_raises() -> None:
    p = OpenAILocalProvider("http://h:1/v1", post=lambda *_a, **_k: {"error": {"message": "no"}})
    with pytest.raises(RuntimeError, match="no"):
        p.chat("m", [], timeout=1)


def test_the_probe_wants_the_model_listed_and_awake() -> None:
    listed = {"data": [{"id": "m-1", "status": {"value": "loaded"}, "asleep": False}]}
    assert answers("http://h:1/v1", "m-1", get=lambda url, *, timeout: listed)
    assert not answers("http://h:1/v1", "other", get=lambda url, *, timeout: listed)
    asleep = {"data": [{"id": "m-1", "asleep": True}]}
    assert not answers("http://h:1/v1", "m-1", get=lambda url, *, timeout: asleep)

    def down(url, *, timeout):
        raise OSError("connection refused")

    assert not answers("http://h:1/v1", "m-1", get=down)
