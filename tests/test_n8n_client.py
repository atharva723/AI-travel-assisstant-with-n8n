from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from tenacity import wait_none

from backend.agents.tool_schemas import TravelDates, TravelIntelParams
from backend.integrations import n8n_client


class FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://example.test/webhook")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("HTTP error", request=request, response=response)


def _params() -> TravelIntelParams:
    return TravelIntelParams(
        destination="Tokyo",
        origin="Mumbai",
        travel_dates=TravelDates(start="2026-04-10", end="2026-04-14"),
    )


def _settings(**overrides):
    values = {
        "n8n_enabled": True,
        "n8n_travel_webhook_url": "https://example.test/webhook",
        "n8n_timeout_s": 1.0,
        "n8n_max_retries": 3,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_call_travel_intel_disabled(monkeypatch):
    monkeypatch.setattr(
        n8n_client,
        "get_settings",
        lambda: _settings(n8n_enabled=False, n8n_travel_webhook_url=""),
    )

    with pytest.raises(n8n_client.N8nDisabledError):
        await n8n_client.call_travel_intel(_params())


@pytest.mark.asyncio
async def test_call_travel_intel_success(monkeypatch):
    calls = 0
    expected = {"destination": "Tokyo", "places": []}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            self.timeout = kwargs["timeout"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            nonlocal calls
            calls += 1
            assert url == "https://example.test/webhook"
            assert json["destination"] == "Tokyo"
            assert self.timeout == 1.0
            return FakeResponse(200, expected)

    monkeypatch.setattr(n8n_client.httpx, "AsyncClient", FakeAsyncClient)

    result = await n8n_client.call_travel_intel(_params(), settings=_settings())

    assert result == expected
    assert calls == 1


@pytest.mark.asyncio
async def test_call_travel_intel_retry_then_success(monkeypatch):
    calls = 0
    expected = {"destination": "Tokyo", "places": []}
    responses = [httpx.TimeoutException("timed out"), FakeResponse(200, expected)]

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            nonlocal calls
            calls += 1
            response = responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

    monkeypatch.setattr(n8n_client.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(n8n_client, "wait_exponential", lambda **kwargs: wait_none())

    result = await n8n_client.call_travel_intel(_params(), settings=_settings(n8n_max_retries=3))

    assert result == expected
    assert calls == 2


@pytest.mark.asyncio
async def test_call_travel_intel_4xx_does_not_retry(monkeypatch):
    calls = 0

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            nonlocal calls
            calls += 1
            return FakeResponse(400, {"error": "bad request"})

    monkeypatch.setattr(n8n_client.httpx, "AsyncClient", FakeAsyncClient)

    with pytest.raises(n8n_client.N8nUnavailableError):
        await n8n_client.call_travel_intel(_params(), settings=_settings())

    assert calls == 1
