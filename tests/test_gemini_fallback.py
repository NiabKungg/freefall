"""Offline unit tests for Gemini Free-Tier 10-model Auto-Fallback and UI status."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.base import Message, ProviderError
from freefall.providers.gemini import (
    GEMINI_FREE_FALLBACK_MODELS,
    GeminiProvider,
    build_payload,
    gemini_fallback_chain,
    get_gemini_fallback_status,
    reset_gemini_fallback_state,
)

KEY = "test-fake-gemini-key-not-real"
BASE = "https://generativelanguage.googleapis.com/v1beta"


@pytest.fixture(autouse=True)
def _clean_gemini_state():
    reset_gemini_fallback_state(persist=False)
    yield
    reset_gemini_fallback_state(persist=False)


@contextmanager
def fake_http(handler):
    orig = dict(_http._clients)
    _http._clients.clear()
    fake = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch.object(_http, "client", return_value=fake):
        try:
            yield
        finally:
            asyncio.run(fake.aclose())
            _http._clients.clear()
            _http._clients.update(orig)


def sse_text(text: str) -> httpx.Response:
    ev = {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]}
    body = f"data: {json.dumps(ev)}\r\n\r\n".encode()
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def test_exact_ten_model_free_tier_order():
    assert GEMINI_FREE_FALLBACK_MODELS == (
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash",
        "gemini-3-flash-preview",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-2.5-flash-lite",
        "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
    )
    assert gemini_fallback_chain("auto") == list(GEMINI_FREE_FALLBACK_MODELS)
    assert gemini_fallback_chain("gemini-3.5-flash") == list(GEMINI_FREE_FALLBACK_MODELS[3:])
    assert gemini_fallback_chain("custom-model-x") == ["custom-model-x"]


def test_auto_fallback_cascades_on_503_429_timeout_and_persists_status(tmp_path: Path):
    status_file = tmp_path / "gemini_status.json"
    requested: list[str] = []
    switches: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        model = path.split("/models/")[1].split(":")[0]
        requested.append(model)
        if model == "gemini-3.8-flash":
            return httpx.Response(
                503, json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "high demand"}}
            )
        if model == "gemini-3.7-flash":
            return httpx.Response(
                429, json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}}
            )
        if model == "gemini-3.6-flash":
            raise httpx.ReadTimeout("timed out waiting for headers")
        return sse_text("click 500 500")

    p = GeminiProvider(
        "auto",
        KEY,
        BASE,
        auto_fallback=True,
        first_token_timeout_s=15.0,
        persist_status=True,
        status_path=status_file,
        on_model_switch=lambda old, new, reason: switches.append((old, new, reason)),
    )

    async def run_once():
        return "".join([chunk async for chunk in p.stream([Message("user", "click OK")])])

    with fake_http(handler):
        assert asyncio.run(run_once()) == "click 500 500"
        assert requested == [
            "gemini-3.8-flash",
            "gemini-3.7-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash",
        ]
        assert p.model == "gemini-3.5-flash"
        assert p.name == "gemini:gemini-3.5-flash"
        assert p.active_rank == 4
        assert p.is_fallback_active is True
        assert len(switches) == 3
        assert switches[0][0] == "gemini-3.8-flash" and switches[0][1] == "gemini-3.7-flash" and "503" in switches[0][2]
        assert switches[1][0] == "gemini-3.7-flash" and switches[1][1] == "gemini-3.6-flash" and "429" in switches[1][2]
        assert switches[2][0] == "gemini-3.6-flash" and switches[2][1] == "gemini-3.5-flash" and "Timeout" in switches[2][2]

        # Persisted status JSON reflects the fallback state and switch history.
        saved = json.loads(status_file.read_text(encoding="utf-8"))
        assert saved["active_model"] == "gemini-3.5-flash"
        assert saved["fallback_active"] is True
        assert saved["active_rank"] == 4
        assert len(saved["events"]) == 3

        # Next turn skips cooled-down 3.8, 3.7, 3.6 and goes straight to 3.5!
        requested.clear()
        assert asyncio.run(run_once()) == "click 500 500"
        assert requested == ["gemini-3.5-flash"]


def test_non_fallback_auth_error_does_not_cascade():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = request.url.path.split("/models/")[1].split(":")[0]
        requested.append(model)
        return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED", "message": "Bad key"}})

    p = GeminiProvider("auto", KEY, BASE, auto_fallback=True)

    async def run_once():
        return "".join([chunk async for chunk in p.stream([Message("user", "hi")])])

    with fake_http(handler), pytest.raises(ProviderError, match="HTTP 401"):
        asyncio.run(run_once())
    assert requested == ["gemini-3.8-flash"]


def test_gemma_folds_system_instruction_into_first_user_turn():
    payload = build_payload(
        [Message("system", "Be concise."), Message("user", "Open Notepad")],
        images=[],
        max_tokens=128,
        thinking=None,
        model="gemma-4-26b-a4b-it",
    )
    assert "systemInstruction" not in payload
    assert payload["contents"][0]["role"] == "user"
    combined = "".join(p["text"] for p in payload["contents"][0]["parts"])
    assert "Be concise." in combined and "Open Notepad" in combined


def test_snapshot_exposes_all_ten_models():
    snap = get_gemini_fallback_status("auto")
    assert snap["total_models"] == 10
    assert [m["id"] for m in snap["models"]] == list(GEMINI_FREE_FALLBACK_MODELS)
