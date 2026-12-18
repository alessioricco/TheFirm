"""Adapter for a local OpenAI-compatible model server (the DGX's fast server,
owner 2026-12-18), reached at a host from the machine's settings
(OPENAI_LOCAL_HOST, with its `/v1`), never written in code.

One non-streaming chat completion per call; tokens from the server's `usage`.
Local, so it costs £0 in money. `answers()` tells the research session whether
the server is up before a Certo task, so a task doesn't wait on a dead server
when Ollama (the fallback) is there.
"""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

from firm.models.gateway import Completion, Message
from firm.models.ollama import post_json

Post = Callable[..., dict[str, Any]]
Get = Callable[..., dict[str, Any]]


def get_json(url: str, *, timeout: float) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read())


class OpenAILocalProvider:
    local = True

    def __init__(
        self, host: str, *, reasoning_effort: str | None = None, post: Post = post_json
    ) -> None:
        self.url = host.rstrip("/") + "/chat/completions"
        self.reasoning_effort, self._post = reasoning_effort, post

    def chat(self, model: str, messages: Sequence[Message], *, timeout: float) -> Completion:
        body: dict[str, Any] = {
            "model": model,
            "messages": [dict(m) for m in messages],
            "stream": False,
        }
        if self.reasoning_effort is not None:
            body["reasoning_effort"] = self.reasoning_effort
        reply = self._post(self.url, body, timeout=timeout)
        if "error" in reply or not reply.get("choices"):
            err = reply.get("error")
            why = err.get("message", err) if isinstance(err, dict) else err
            raise RuntimeError(f"openai_local: {why or 'malformed reply'}")
        usage = reply.get("usage") or {}
        return Completion(
            text=reply["choices"][0].get("message", {}).get("content") or "",
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            cost_gbp=0.0,
        )


def answers(host: str, model: str, *, timeout: float = 10.0, get: Get = get_json) -> bool:
    """Whether the server lists `model` and it isn't asleep (GET <host>/models)."""
    try:
        listed = get(host.rstrip("/") + "/models", timeout=timeout)
    except Exception:  # down, refused, timed out, garbage: not answering
        return False
    for m in listed.get("data") or []:
        if isinstance(m, dict) and m.get("id") == model:
            return not m.get("asleep", False)
    return False
