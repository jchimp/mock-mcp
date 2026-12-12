"""Settings, read from MOCK_* environment variables. CLI flags override them."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(f"MOCK_{name}", default)


def _csv(value: str) -> frozenset[str]:
    return frozenset(v.strip() for v in value.split(",") if v.strip())


@dataclass
class Settings:
    # Transport
    transport: str = "stdio"  # stdio | http | sse
    host: str = "0.0.0.0"
    port: int = 8000
    path: str = "/mcp"
    stateless: bool = False  # stateless streamable HTTP (no session ids)
    json_response: bool = False  # plain JSON responses instead of SSE streams

    # Identity
    name: str = "mock-mcp"
    version: str = "0.1.0"

    # Auth (HTTP/SSE only). Empty = no auth.
    auth_token: str = ""

    # Mock OAuth authorization server (streamable HTTP only). Overrides auth_token.
    oauth: bool = False
    oauth_issuer: str = ""  # public base URL; empty = http://localhost:<port>
    oauth_consent: bool = False  # show an Approve/Deny page instead of auto-approve
    oauth_token_ttl: int = 3600  # access token lifetime in seconds
    # Steps to fail on purpose: register, authorize, token, refresh
    oauth_fail: frozenset[str] = field(default_factory=frozenset)

    # Tool selection
    tools: frozenset[str] = field(default_factory=frozenset)  # allowlist; empty = all
    disabled_tools: frozenset[str] = field(default_factory=frozenset)
    extra_tools: int = 0  # register N filler tools to stress large tool lists

    # Fault injection (applies to every tool call)
    latency_ms: int = 0
    jitter_ms: int = 0
    fail_rate: float = 0.0  # 0.0-1.0 chance of an injected tool error
    seed: int | None = None  # set for reproducible chaos and fake data

    # Call log
    log_file: str = ""  # JSONL path; empty = in-memory only
    log_max: int = 1000  # in-memory ring buffer size

    @classmethod
    def from_env(cls) -> Settings:
        seed = _env("SEED")
        return cls(
            transport=_env("TRANSPORT", "stdio"),
            host=_env("HOST", "0.0.0.0"),
            port=int(_env("PORT", "8000")),
            path=_env("PATH", "/mcp"),
            stateless=_env("STATELESS", "0") in ("1", "true", "yes"),
            json_response=_env("JSON_RESPONSE", "0") in ("1", "true", "yes"),
            name=_env("NAME", "mock-mcp"),
            auth_token=_env("AUTH_TOKEN"),
            oauth=_env("OAUTH", "0") in ("1", "true", "yes"),
            oauth_issuer=_env("OAUTH_ISSUER"),
            oauth_consent=_env("OAUTH_CONSENT", "0") in ("1", "true", "yes"),
            oauth_token_ttl=int(_env("OAUTH_TOKEN_TTL", "3600")),
            oauth_fail=_csv(_env("OAUTH_FAIL")),
            tools=_csv(_env("TOOLS")),
            disabled_tools=_csv(_env("DISABLED_TOOLS")),
            extra_tools=int(_env("EXTRA_TOOLS", "0")),
            latency_ms=int(_env("LATENCY_MS", "0")),
            jitter_ms=int(_env("JITTER_MS", "0")),
            fail_rate=float(_env("FAIL_RATE", "0")),
            seed=int(seed) if seed else None,
            log_file=_env("LOG_FILE"),
            log_max=int(_env("LOG_MAX", "1000")),
        )

    def tool_enabled(self, name: str) -> bool:
        if name in self.disabled_tools:
            return False
        return not self.tools or name in self.tools
