"""HTTP wrapper: MCP endpoint plus bearer auth, health check, and call-log admin routes."""

from __future__ import annotations

import hmac
import json
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .config import Settings

# Mock server runs in containers and labs: accept any Host header.
OPEN_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)


class BearerAuth:
    """Pure ASGI middleware. Guards MCP paths only; /healthz and /_mock stay open."""

    def __init__(self, app: Any, token: str, protected: tuple[str, ...]) -> None:
        self.app = app
        self.token = token.encode()
        self.protected = protected

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["path"].startswith(self.protected):
            headers = dict(scope.get("headers") or [])
            auth = headers.get(b"authorization", b"")
            supplied = auth[7:] if auth.lower().startswith(b"bearer ") else b""
            if not hmac.compare_digest(supplied, self.token):
                body = json.dumps({"error": "unauthorized"}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b'Bearer realm="mock-mcp"'),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def build_app(mcp: MCPServer, settings: Settings) -> Starlette:
    if settings.transport == "sse":
        app = mcp.sse_app(transport_security=OPEN_SECURITY, host=settings.host)
        protected: tuple[str, ...] = ("/sse", "/messages")
    else:
        app = mcp.streamable_http_app(
            streamable_http_path=settings.path,
            stateless_http=settings.stateless,
            json_response=settings.json_response,
            transport_security=OPEN_SECURITY,
            host=settings.host,
        )
        protected = (settings.path,)

    log = mcp.call_log  # type: ignore[attr-defined]

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "name": settings.name, "transport": settings.transport})

    async def calls(request: Request) -> JSONResponse:
        tool = request.query_params.get("tool")
        return JSONResponse(log.entries(tool))

    async def reset(_: Request) -> JSONResponse:
        log.clear()
        return JSONResponse({"cleared": True})

    app.router.routes.extend(
        [
            Route("/healthz", healthz, methods=["GET"]),
            Route("/_mock/calls", calls, methods=["GET"]),
            Route("/_mock/reset", reset, methods=["POST"]),
        ]
    )

    if settings.auth_token:
        app.add_middleware(BearerAuth, token=settings.auth_token, protected=protected)
    return app
