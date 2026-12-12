"""Mock OAuth flow tests: the real Starlette app, driven in-process through httpx."""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from mock_mcp import build_server
from mock_mcp.config import Settings
from mock_mcp.http import build_app

pytestmark = pytest.mark.anyio

BASE = "http://localhost:8000"
REDIRECT = "http://localhost:9999/callback"
MCP_HEADERS = {
    "accept": "application/json, text/event-stream",
    "mcp-protocol-version": "2025-11-25",
}
CALL_ECHO = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "echo", "arguments": {"text": "hi"}},
}
OAUTH = Settings(transport="http", stateless=True, json_response=True, oauth=True)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@asynccontextmanager
async def client(settings: Settings = OAUTH) -> AsyncIterator[httpx.AsyncClient]:
    app = build_app(build_server(settings), settings)
    # The streamable HTTP session manager starts in the app lifespan; httpx does not run it.
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
            yield c


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


async def register(c: httpx.AsyncClient) -> dict[str, str]:
    r = await c.post(
        "/register",
        json={
            "client_name": "test-harness",
            "redirect_uris": [REDIRECT],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def authorize_params(client_id: str, challenge: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
    }


async def get_code(c: httpx.AsyncClient, client_id: str, challenge: str) -> str:
    r = await c.get("/authorize", params=authorize_params(client_id, challenge))
    assert r.status_code == 302, r.text
    query = parse_qs(urlparse(r.headers["location"]).query)
    assert query["state"] == ["xyz"]
    return query["code"][0]


async def get_tokens(c: httpx.AsyncClient) -> tuple[str, dict[str, object]]:
    reg = await register(c)
    verifier, challenge = pkce()
    code = await get_code(c, reg["client_id"], challenge)
    r = await c.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": reg["client_id"],
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, r.text
    return reg["client_id"], r.json()


async def call_echo(c: httpx.AsyncClient, token: str | None) -> httpx.Response:
    headers = dict(MCP_HEADERS)
    if token:
        headers["authorization"] = f"Bearer {token}"
    return await c.post("/mcp", json=CALL_ECHO, headers=headers)


async def test_discovery_metadata() -> None:
    async with client() as c:
        prm = (await c.get("/.well-known/oauth-protected-resource/mcp")).json()
        asm = (await c.get("/.well-known/oauth-authorization-server")).json()
    assert prm["resource"] == f"{BASE}/mcp"
    assert prm["authorization_servers"] == [BASE]
    assert asm["registration_endpoint"] == f"{BASE}/register"
    assert asm["code_challenge_methods_supported"] == ["S256"]


async def test_unauthenticated_call_points_to_metadata() -> None:
    async with client() as c:
        r = await call_echo(c, None)
    assert r.status_code == 401
    expected = f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"'
    assert expected in r.headers["www-authenticate"]


async def test_full_flow_refresh_and_revoke() -> None:
    async with client() as c:
        client_id, tok = await get_tokens(c)
        access, refresh = str(tok["access_token"]), str(tok["refresh_token"])
        assert tok["expires_in"] == 3600

        r = await call_echo(c, access)
        assert r.status_code == 200 and r.json()["result"]["content"][0]["text"] == "hi"

        r = await c.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
        )
        assert r.status_code == 200, r.text
        new_access = r.json()["access_token"]
        # Rotation: the old access token stops working, the new one works.
        assert (await call_echo(c, access)).status_code == 401
        assert (await call_echo(c, new_access)).status_code == 200

        state = (await c.get("/_mock/oauth")).json()
        assert state["enabled"] and len(state["clients"]) == 1

        r = await c.post("/revoke", data={"token": new_access, "client_id": client_id})
        assert r.status_code == 200
        assert (await call_echo(c, new_access)).status_code == 401


async def test_expired_token_is_rejected() -> None:
    async with client(replace(OAUTH, oauth_token_ttl=-1)) as c:
        _, tok = await get_tokens(c)
        assert (await call_echo(c, str(tok["access_token"]))).status_code == 401


async def test_code_is_single_use() -> None:
    async with client() as c:
        reg = await register(c)
        verifier, challenge = pkce()
        code = await get_code(c, reg["client_id"], challenge)
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": reg["client_id"],
            "code_verifier": verifier,
        }
        assert (await c.post("/token", data=data)).status_code == 200
        r = await c.post("/token", data=data)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


@pytest.mark.parametrize("step", ["register", "authorize", "token", "refresh"])
async def test_injected_failures(step: str) -> None:
    async with client(replace(OAUTH, oauth_fail=frozenset({step}))) as c:
        if step == "register":
            r = await c.post("/register", json={"redirect_uris": [REDIRECT]})
            assert r.status_code == 400
            return
        reg = await register(c)
        verifier, challenge = pkce()
        r = await c.get("/authorize", params=authorize_params(reg["client_id"], challenge))
        if step == "authorize":
            assert "error=access_denied" in r.headers["location"]
            return
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        r = await c.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "client_id": reg["client_id"],
                "code_verifier": verifier,
            },
        )
        if step == "token":
            assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
            return
        r = await c.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": r.json()["refresh_token"],
                "client_id": reg["client_id"],
            },
        )
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


async def test_consent_page_approve_and_deny() -> None:
    async with client(replace(OAUTH, oauth_consent=True)) as c:
        reg = await register(c)
        for approve, expect in (("1", "code="), ("0", "error=access_denied")):
            _, challenge = pkce()
            r = await c.get("/authorize", params=authorize_params(reg["client_id"], challenge))
            consent_url = r.headers["location"]
            assert consent_url.startswith(f"{BASE}/oauth/consent?req=")
            page = await c.get(consent_url)
            assert "test-harness" in page.text
            req = parse_qs(urlparse(consent_url).query)["req"][0]
            r = await c.post("/oauth/consent", data={"req": req, "approve": approve})
            assert r.status_code == 302 and expect in r.headers["location"]
            # A consent request is single use.
            r = await c.post("/oauth/consent", data={"req": req, "approve": "1"})
            assert r.status_code == 400


async def test_oauth_overrides_static_token() -> None:
    async with client(replace(OAUTH, auth_token="changeme")) as c:
        assert (await call_echo(c, "changeme")).status_code == 401
        _, tok = await get_tokens(c)
        assert (await call_echo(c, str(tok["access_token"]))).status_code == 200


async def test_oauth_off_reports_disabled() -> None:
    settings = replace(OAUTH, oauth=False)
    async with client(settings) as c:
        assert (await c.get("/_mock/oauth")).json() == {"enabled": False}
        assert (await call_echo(c, None)).status_code == 200


async def test_revoke_allows_cors_preflight() -> None:
    async with client() as c:
        r = await c.options(
            "/revoke",
            headers={"origin": "http://localhost:6274", "access-control-request-method": "POST"},
        )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "*"
