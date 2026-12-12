"""In-memory OAuth 2.1 authorization server for testing client auth flows.

The SDK supplies the endpoints (metadata, /authorize, /token, /register, /revoke) and the
bearer check on the MCP path. This module supplies the storage and the test switches:
auto-approve or a consent page, short token lifetimes, and forced failures per step.
Nothing here is secure. It approves every request and keeps all state in process memory.
"""

from __future__ import annotations

import html
import secrets
import time
from typing import Any

from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route, request_response

from .config import Settings

CODE_TTL_S = 300
DEFAULT_SCOPES = ["mcp"]
FAIL_STEPS = frozenset({"register", "authorize", "token", "refresh"})
CONSENT_PATH = "/oauth/consent"


def issuer_url(settings: Settings) -> str:
    """Public base URL of the server. 0.0.0.0 is a bind address, not a URL clients can reach."""
    return (settings.oauth_issuer or f"http://localhost:{settings.port}").rstrip("/")


def auth_settings(settings: Settings) -> AuthSettings:
    """SDK auth settings for the mock server: open registration, revocation on, no scope check."""
    base = issuer_url(settings)
    return AuthSettings(
        issuer_url=base,
        resource_server_url=f"{base}{settings.path}",
        # Do not check the token audience: some clients send no RFC 8707 resource parameter.
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=None, default_scopes=DEFAULT_SCOPES
        ),
        revocation_options=RevocationOptions(enabled=True),
    )


class MockOAuthProvider:
    """Implements the SDK's OAuthAuthorizationServerProvider protocol with dicts."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base = issuer_url(settings)
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.access: dict[str, AccessToken] = {}
        self.refresh: dict[str, RefreshToken] = {}
        # Consent-page requests waiting for Approve or Deny.
        self.pending: dict[str, tuple[str, AuthorizationParams]] = {}

    def _fail(self, step: str) -> bool:
        return step in self.settings.oauth_fail

    # --- registration -------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if self._fail("register"):
            raise RegistrationError("invalid_client_metadata", "Injected failure (MOCK_OAUTH_FAIL)")
        self.clients[client_info.client_id] = client_info  # type: ignore[index]

    # --- authorization ------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if self._fail("authorize"):
            raise AuthorizeError("access_denied", "Injected failure (MOCK_OAUTH_FAIL)")
        if self.settings.oauth_consent:
            req = secrets.token_urlsafe(16)
            self.pending[req] = (client.client_id or "", params)
            return f"{self.base}{CONSENT_PATH}?req={req}"
        return self._issue_code(client.client_id or "", params)

    def _issue_code(self, client_id: str, params: AuthorizationParams) -> str:
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or DEFAULT_SCOPES,
            expires_at=time.time() + CODE_TTL_S,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject="mock-user",
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    def decide(self, req: str, approve: bool) -> str | None:
        """Finish a consent-page request. Returns the client redirect URL, or None if unknown."""
        entry = self.pending.pop(req, None)
        if entry is None:
            return None
        client_id, params = entry
        if approve:
            return self._issue_code(client_id, params)
        return construct_redirect_uri(
            str(params.redirect_uri),
            error="access_denied",
            error_description="User denied the request",
            state=params.state,
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self.codes.get(authorization_code)
        return code if code and code.client_id == client.client_id else None

    # --- tokens -------------------------------------------------------------

    def _issue_tokens(
        self, client_id: str, scopes: list[str], resource: str | None, subject: str | None
    ) -> OAuthToken:
        ttl = self.settings.oauth_token_ttl
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        self.access[access] = AccessToken(
            token=access,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(time.time()) + ttl,
            resource=resource,
            subject=subject,
        )
        self.refresh[refresh] = RefreshToken(
            token=refresh, client_id=client_id, scopes=scopes, resource=resource, subject=subject
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ttl,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # Codes are single use, even when the injected failure fires.
        self.codes.pop(authorization_code.code, None)
        if self._fail("token"):
            raise TokenError("invalid_grant", "Injected failure (MOCK_OAUTH_FAIL)")
        return self._issue_tokens(
            client.client_id or "",
            authorization_code.scopes,
            authorization_code.resource,
            authorization_code.subject,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        token = self.refresh.get(refresh_token)
        return token if token and token.client_id == client.client_id else None

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        if self._fail("refresh"):
            raise TokenError("invalid_grant", "Injected failure (MOCK_OAUTH_FAIL)")
        # Rotate: the old refresh token and its access tokens stop working.
        self._revoke_client_tokens(refresh_token.client_id, refresh_token.token)
        return self._issue_tokens(
            client.client_id or "",
            scopes or refresh_token.scopes,
            refresh_token.resource,
            refresh_token.subject,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        # The SDK bearer middleware rejects expired tokens itself.
        return self.access.get(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        # Spec: revoking either token SHOULD revoke the pair. Without a link between them,
        # drop all of the client's refresh tokens too.
        for key in [k for k, v in self.refresh.items() if v.client_id == token.client_id]:
            del self.refresh[key]
        self._revoke_client_tokens(token.client_id, None)

    def _revoke_client_tokens(self, client_id: str, refresh_token: str | None) -> None:
        """Drop a refresh token (if given) and every access token of that client.

        The mock does not link access tokens to their refresh token, so it drops all of the
        client's access tokens. One client normally holds one grant, so this is close enough.
        """
        if refresh_token:
            self.refresh.pop(refresh_token, None)
        for key in [k for k, v in self.access.items() if v.client_id == client_id]:
            del self.access[key]

    # --- admin --------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        now = int(time.time())
        return {
            "issuer": self.base,
            "consent": self.settings.oauth_consent,
            "token_ttl": self.settings.oauth_token_ttl,
            "fail": sorted(self.settings.oauth_fail),
            "clients": [
                {
                    "client_id": c.client_id,
                    "client_name": c.client_name,
                    "redirect_uris": [str(u) for u in c.redirect_uris or []],
                    "scope": c.scope,
                }
                for c in self.clients.values()
            ],
            "access_tokens": [
                {
                    "token": t.token,
                    "client_id": t.client_id,
                    "scopes": t.scopes,
                    "expires_in": (t.expires_at or now) - now,
                }
                for t in self.access.values()
            ],
            "refresh_tokens": [
                {"token": t.token, "client_id": t.client_id} for t in self.refresh.values()
            ],
            "pending_consent": len(self.pending),
        }

    def clear(self) -> None:
        for store in (self.clients, self.codes, self.access, self.refresh, self.pending):
            store.clear()


def consent_routes(provider: MockOAuthProvider) -> list[Route]:
    """Approve/Deny page for manual browser tests (MOCK_OAUTH_CONSENT=1)."""

    async def page(request: Request) -> Response:
        req = request.query_params.get("req", "")
        entry = provider.pending.get(req)
        if entry is None:
            return JSONResponse({"error": "unknown or used consent request"}, status_code=400)
        client = provider.clients.get(entry[0])
        name = html.escape((client and client.client_name) or entry[0])
        scopes = html.escape(" ".join(entry[1].scopes or DEFAULT_SCOPES))
        r = html.escape(req)
        body = (
            "<!DOCTYPE html><html><head><title>mock-mcp consent</title></head>"
            "<body style='font-family:sans-serif;max-width:32rem;margin:4rem auto'>"
            f"<h1>Authorize {name}?</h1><p>Scopes: <code>{scopes}</code></p>"
            f"<form method='post' action='{CONSENT_PATH}'>"
            f"<input type='hidden' name='req' value='{r}'>"
            "<button name='approve' value='1'>Approve</button> "
            "<button name='approve' value='0'>Deny</button></form></body></html>"
        )
        return HTMLResponse(body)

    async def decide(request: Request) -> Response:
        form = await request.form()
        url = provider.decide(str(form.get("req", "")), form.get("approve") == "1")
        if url is None:
            return JSONResponse({"error": "unknown or used consent request"}, status_code=400)
        return RedirectResponse(url, status_code=302)

    return [
        Route(CONSENT_PATH, page, methods=["GET"]),
        Route(CONSENT_PATH, decide, methods=["POST"]),
    ]


def revoke_route(provider: MockOAuthProvider) -> Route:
    """Replacement for the SDK's /revoke route.

    The SDK (mcp 2.x) declares RevocationRequest.client_secret as `str | None` with no default,
    so pydantic requires it, and public clients (token_endpoint_auth_method=none) get a 400.
    This handler keeps the SDK client check and RFC 7009 behavior: 200 even for unknown tokens.
    """
    authenticator = ClientAuthenticator(provider)

    async def revoke(request: Request) -> Response:
        try:
            client = await authenticator.authenticate_request(request)
        except AuthenticationError as e:
            return JSONResponse(
                {"error": "unauthorized_client", "error_description": e.message}, status_code=401
            )
        token = (await request.form()).get("token")
        if not isinstance(token, str) or not token:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "token is required"},
                status_code=400,
            )
        found = await provider.load_access_token(token) or await provider.load_refresh_token(
            client, token
        )
        if found and found.client_id == client.client_id:
            await provider.revoke_token(found)
        return Response(status_code=200)

    # Same CORS policy as the SDK's OAuth routes, for browser clients such as MCP Inspector.
    endpoint = CORSMiddleware(
        request_response(revoke),
        allow_origins=["*"],
        allow_methods=["POST", "OPTIONS"],
        allow_headers=["mcp-protocol-version"],
    )
    return Route("/revoke", endpoint, methods=["POST", "OPTIONS"])
