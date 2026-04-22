import json

import httpx
import pytest

import agent.tools as tools_mod


@pytest.mark.asyncio
async def test_http_request_get_public_status_200(monkeypatch):
    class _Resp:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = '{"ok": true}'

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, **kwargs):
            self.cookies = httpx.Cookies(kwargs.get("cookies"))

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def request(self, method, url, **kwargs):
            assert method == "GET"
            assert url == "https://example.com"
            return _Resp()

    monkeypatch.setattr(tools_mod.httpx, "AsyncClient", _Client)
    out = await tools_mod._tool_http_request({"method": "GET", "url": "https://example.com"})
    body = json.loads(out)
    assert body["status_code"] == 200
    assert body["content_type"] == "application/json"


@pytest.mark.asyncio
async def test_http_request_refuse_localhost():
    out = await tools_mod._tool_http_request({"method": "GET", "url": "http://127.0.0.1:11434/api/tags"})
    assert out.startswith("REFUSÉ http_request:")


@pytest.mark.asyncio
async def test_http_request_session_reuses_cookies(monkeypatch):
    tools_mod._HTTP_SESSIONS.clear()
    seen_cookie_values = []

    class _Resp:
        status_code = 200
        headers = {"content-type": "text/plain"}
        text = "ok"

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, **kwargs):
            self.cookies = httpx.Cookies(kwargs.get("cookies"))

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def request(self, method, url, **kwargs):
            sid = self.cookies.get("sid")
            if sid:
                seen_cookie_values.append(sid)
            else:
                self.cookies.set("sid", "abc123", domain="example.com", path="/")
            return _Resp()

    monkeypatch.setattr(tools_mod.httpx, "AsyncClient", _Client)
    await tools_mod._tool_http_request(
        {"method": "GET", "url": "https://example.com", "session_id": "sessA"}
    )
    await tools_mod._tool_http_request(
        {"method": "GET", "url": "https://example.com", "session_id": "sessA"}
    )

    assert tools_mod._HTTP_SESSIONS["sessA"].get("sid") == "abc123"
    assert "abc123" in seen_cookie_values


@pytest.mark.asyncio
async def test_crypto_trade_without_keys_returns_clear_error(monkeypatch):
    monkeypatch.delenv("BINANCE_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_SECRET_KEY", raising=False)
    out = await tools_mod._tool_crypto_trade({"action": "balance"})
    assert "BINANCE_API_KEY" in out
    assert "BINANCE_SECRET_KEY" in out


@pytest.mark.asyncio
async def test_purchase_item_search_returns_valid_json_list(monkeypatch):
    async def _fake_search(query, max_price_eur, session_id):
        assert query == "macbook air"
        assert session_id == "amazon_session"
        return [
            {
                "title": "Apple MacBook Air",
                "price": "999,99",
                "url": "https://www.amazon.fr/dp/ABC",
                "rating": "4,5 sur 5",
                "session_id": "amazon_session",
            }
        ]

    monkeypatch.setattr(tools_mod, "_amazon_search_results", _fake_search)
    out = await tools_mod._tool_purchase_item({"action": "search", "query": "macbook air"})
    payload = json.loads(out)
    assert "results" in payload
    assert isinstance(payload["results"], list)
    assert payload["results"][0]["title"]


@pytest.mark.asyncio
async def test_track_order_without_params_returns_error():
    out = await tools_mod._tool_track_order({})
    assert out == "ERREUR: order_id ou tracking_number requis"


def test_loop_parser_supports_quoted_values_with_spaces():
    from agent.loop import _parse_tool_call

    name, params = _parse_tool_call('purchase_item action=search query="macbook air"')
    assert name == "purchase_item"
    assert params["action"] == "search"
    assert params["query"] == "macbook air"


@pytest.mark.asyncio
async def test_send_message_refuses_local_discord_webhook():
    out = await tools_mod._tool_send_message(
        {
            "platform": "discord",
            "message": "hello",
            "webhook_url": "http://127.0.0.1:9999/webhook",
        }
    )
    assert out.startswith("REFUSÉ send_message:")


@pytest.mark.asyncio
async def test_send_message_refuses_local_slack_webhook():
    out = await tools_mod._tool_send_message(
        {
            "platform": "slack",
            "message": "hello",
            "webhook_url": "http://localhost:9999/webhook",
        }
    )
    assert out.startswith("REFUSÉ send_message:")


@pytest.mark.asyncio
async def test_send_message_discord_success_with_httpx_mock(monkeypatch):
    class _Resp:
        status_code = 204
        headers = {"content-type": "text/plain"}

        def raise_for_status(self):
            return None

    class _Client:
        def __init__(self, **kwargs):
            assert kwargs.get("follow_redirects") is True

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json=None):
            assert url == "https://discord.com/api/webhooks/abc"
            assert json == {"content": "hello"}
            return _Resp()

    monkeypatch.setattr(tools_mod.httpx, "AsyncClient", _Client)
    out = await tools_mod._tool_send_message(
        {
            "platform": "discord",
            "message": "hello",
            "webhook_url": "https://discord.com/api/webhooks/abc",
        }
    )
    assert out == "Discord: message envoyé OK"
