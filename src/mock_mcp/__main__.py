"""CLI entry point. Env vars (MOCK_*) set defaults; flags override them."""

from __future__ import annotations

import argparse
import sys

from .calllog import CallLog
from .config import Settings
from .oauth import FAIL_STEPS
from .server import build_server


def parse_args(argv: list[str] | None = None) -> Settings:
    s = Settings.from_env()
    p = argparse.ArgumentParser(prog="mock-mcp", description="Mock MCP server for harness testing.")
    p.add_argument("--transport", choices=["stdio", "http", "sse"], default=s.transport)
    p.add_argument("--host", default=s.host)
    p.add_argument("--port", type=int, default=s.port)
    p.add_argument("--path", default=s.path, help="Streamable HTTP endpoint path")
    p.add_argument("--stateless", action="store_true", default=s.stateless)
    p.add_argument("--json-response", action="store_true", default=s.json_response)
    p.add_argument("--auth-token", default=s.auth_token)
    p.add_argument("--oauth", action="store_true", default=s.oauth, help="Mock OAuth server")
    p.add_argument("--oauth-issuer", default=s.oauth_issuer, help="Public base URL")
    p.add_argument("--oauth-consent", action="store_true", default=s.oauth_consent)
    p.add_argument("--oauth-token-ttl", type=int, default=s.oauth_token_ttl)
    p.add_argument(
        "--oauth-fail",
        default=",".join(sorted(s.oauth_fail)),
        help="Comma list: register,authorize,token,refresh",
    )
    p.add_argument("--tools", default=",".join(sorted(s.tools)), help="Comma list allowlist")
    p.add_argument("--disable", default=",".join(sorted(s.disabled_tools)), help="Comma list denylist")
    p.add_argument("--extra-tools", type=int, default=s.extra_tools)
    p.add_argument("--latency-ms", type=int, default=s.latency_ms)
    p.add_argument("--jitter-ms", type=int, default=s.jitter_ms)
    p.add_argument("--fail-rate", type=float, default=s.fail_rate)
    p.add_argument("--seed", type=int, default=s.seed)
    p.add_argument("--log-file", default=s.log_file)
    a = p.parse_args(argv)

    def csv(v: str) -> frozenset[str]:
        return frozenset(x.strip() for x in v.split(",") if x.strip())

    s.transport, s.host, s.port, s.path = a.transport, a.host, a.port, a.path
    s.stateless, s.json_response, s.auth_token = a.stateless, a.json_response, a.auth_token
    s.tools, s.disabled_tools, s.extra_tools = csv(a.tools), csv(a.disable), a.extra_tools
    s.latency_ms, s.jitter_ms, s.fail_rate, s.seed = a.latency_ms, a.jitter_ms, a.fail_rate, a.seed
    s.log_file = a.log_file
    s.oauth, s.oauth_issuer, s.oauth_consent = a.oauth, a.oauth_issuer, a.oauth_consent
    s.oauth_token_ttl, s.oauth_fail = a.oauth_token_ttl, csv(a.oauth_fail)
    bad = s.oauth_fail - FAIL_STEPS
    if bad:
        p.error(f"--oauth-fail: unknown step(s) {','.join(sorted(bad))}")
    return s


def main(argv: list[str] | None = None) -> None:
    settings = parse_args(argv)
    mcp = build_server(settings, CallLog(settings.log_max, settings.log_file))

    if settings.transport == "stdio":
        # stdout carries the protocol; anything human-readable goes to stderr.
        print("mock-mcp: stdio transport ready", file=sys.stderr)
        mcp.run("stdio")
        return

    import uvicorn

    from .http import build_app

    if settings.oauth and settings.transport == "sse":
        print("mock-mcp: warning: OAuth needs --transport http; ignored for sse", file=sys.stderr)
    elif settings.oauth and settings.auth_token:
        print("mock-mcp: warning: OAuth is on; MOCK_AUTH_TOKEN is ignored", file=sys.stderr)

    app = build_app(mcp, settings)
    endpoint = "/sse" if settings.transport == "sse" else settings.path
    oauth_on = getattr(mcp, "oauth_provider", None) is not None
    auth = "oauth" if oauth_on else ("token" if settings.auth_token else "off")
    print(
        f"mock-mcp: {settings.transport} on http://{settings.host}:{settings.port}{endpoint}"
        f" auth={auth}",
        file=sys.stderr,
    )
    if oauth_on:
        from .oauth import issuer_url

        print(f"mock-mcp: OAuth issuer {issuer_url(settings)}", file=sys.stderr)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
