# mock-mcp

A mock MCP server for testing agent harnesses. It gives fake, repeatable tools, resources, and prompts. You can add latency, failures, auth (a static token or a mock OAuth server), and large tool lists with environment variables. It records every tool call, so a test can check what the agent did.

Built on the official Python SDK (`mcp` 2.x). Works with old (2025-11-25) and new (2026-07-28) protocol clients.

## Quick start

```bash
# Docker: clean server on :8000
make up            # or: docker compose up -d

# Docker: clean server on :8000 + chaos server on :8001
make chaos

# Local, no Docker
uv sync
uv run mock-mcp --transport http      # http://localhost:8000/mcp
uv run mock-mcp --transport stdio
make test                             # in-process test suite
make smoke                            # check a running server
```

For step-by-step test recipes (raw JSON-RPC, call log checks, chaos, OAuth), see [TESTING.md](TESTING.md).

## Connect a harness

Streamable HTTP endpoint: `http://localhost:8000/mcp`

**Claude Code**

```bash
claude mcp add --transport http mock http://localhost:8000/mcp
claude mcp add --transport http mock-chaos http://localhost:8001/mcp \
  --header "Authorization: Bearer changeme"
# stdio through Docker:
claude mcp add mock-stdio -- docker run -i --rm -e MOCK_TRANSPORT=stdio mock-mcp:latest
```

**Agent SDK / `.mcp.json`**

```json
{
  "mcpServers": {
    "mock": { "type": "http", "url": "http://localhost:8000/mcp" },
    "mock-stdio": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "-e", "MOCK_TRANSPORT=stdio", "mock-mcp:latest"]
    }
  }
}
```

**Raw JSON-RPC (curl)**: start with `--stateless --json-response` and you need no session handshake:

```bash
curl -s localhost:8000/mcp -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' -H 'mcp-protocol-version: 2025-11-25' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{"text":"hi"}}}'
```

## Tools

| Tool | What it tests |
|---|---|
| `echo`, `add`, `get_time` | Basic calls. `add` returns structured output. `get_time` is fixed by default. |
| `get_weather`, `search_docs`, `get_doc` | Realistic fake APIs. Same input gives same output. `get_doc` with a bad id gives a tool error. |
| `kv_set`, `kv_get`, `kv_delete` | Multi-step state. `kv_delete` has `destructiveHint=true` (approval gates). |
| `slow` | Timeouts and progress notifications. |
| `emit_logs` | Log notifications. |
| `fail` | `tool_error` (isError result), `exception` (crash in tool), `protocol_error` (JSON-RPC error). |
| `flaky` | Random failure at a rate you set. |
| `big_output` | Large text or JSON results (truncation, context limits). Max 10 MB. |
| `bad_unicode` | Emoji, RTL, zero-width and control characters. |
| `confirm_action` | Elicitation. Returns accept, decline, or cancel. |
| `ask_llm` | Sampling. Asks the client's model and returns the reply. |
| `register_tool` | Adds a tool at runtime and sends `tools/list_changed`. |
| `filler_NNN` | Only with `MOCK_EXTRA_TOOLS=N`. Bulks up `tools/list`. |

**Resources:** `mock://info` (config), `mock://docs/{doc_id}`, `mock://kv/{key}`
**Prompts:** `summarize(text, bullets)`, `code_review(code, language)`

## Configuration

Set env vars, or use the CLI flags (`mock-mcp --help`). Flags win.

| Env var | Default | Effect |
|---|---|---|
| `MOCK_TRANSPORT` | `stdio` (`http` in Docker) | `stdio`, `http` (streamable HTTP), or `sse` (legacy) |
| `MOCK_HOST` / `MOCK_PORT` | `0.0.0.0` / `8000` | Bind address |
| `MOCK_PATH` | `/mcp` | HTTP endpoint path |
| `MOCK_STATELESS` | `0` | No session ids |
| `MOCK_JSON_RESPONSE` | `0` | Plain JSON responses instead of SSE streams |
| `MOCK_AUTH_TOKEN` | empty | Require `Authorization: Bearer <token>` on the MCP endpoint. Ignored when OAuth is on. |
| `MOCK_OAUTH` | `0` | Run a mock OAuth server. See [Mock OAuth](#mock-oauth). |
| `MOCK_OAUTH_ISSUER` | `http://localhost:<port>` | Public base URL that clients use to reach the server |
| `MOCK_OAUTH_CONSENT` | `0` | Show an Approve/Deny page instead of approving at once |
| `MOCK_OAUTH_TOKEN_TTL` | `3600` | Access token lifetime in seconds |
| `MOCK_OAUTH_FAIL` | empty | Comma list of steps that fail on purpose: `register`, `authorize`, `token`, `refresh` |
| `MOCK_TOOLS` | empty (all) | Comma allowlist, e.g. `echo,add,fail` |
| `MOCK_DISABLED_TOOLS` | empty | Comma denylist |
| `MOCK_EXTRA_TOOLS` | `0` | Add N filler tools |
| `MOCK_LATENCY_MS` | `0` | Delay added to every tool call |
| `MOCK_JITTER_MS` | `0` | Random extra delay, 0..N ms |
| `MOCK_FAIL_RATE` | `0` | Chance (0-1) that any tool call returns an injected error |
| `MOCK_SEED` | random | Makes chaos and `flaky` repeatable |
| `MOCK_LOG_FILE` | empty | Append each call as JSONL |
| `MOCK_NAME` | `mock-mcp` | Server name in `initialize` |

## Mock OAuth

Use this to test a client's OAuth flow: discovery, dynamic client registration, PKCE, refresh, and revoke. It works with streamable HTTP only (not `sse`). It approves every request and keeps all state in memory. It is not secure.

```bash
uv run mock-mcp --transport http --oauth
claude mcp add --transport http mock-oauth http://localhost:8000/mcp   # Claude Code finds the OAuth server
```

When it is on:

- A call to `/mcp` with no valid token gets `401` and a `WWW-Authenticate` header that points to `/.well-known/oauth-protected-resource/mcp`.
- `/.well-known/oauth-authorization-server`, `/authorize`, `/token`, `/register`, and `/revoke` are served.
- `/authorize` redirects back at once with a code. With `MOCK_OAUTH_CONSENT=1`, it shows a page at `/oauth/consent` first. Deny sends `error=access_denied`.
- Refresh rotates both tokens. The old access token stops working.
- `MOCK_OAUTH_TOKEN_TTL=5` forces the client to refresh after 5 seconds.
- `MOCK_OAUTH_FAIL=refresh` makes every refresh fail with `invalid_grant`, so you can see what the client does next.

**Issuer URL.** The issuer must be the URL the client uses. The default is `http://localhost:<port>`. If you map a different host port in Docker, or reach the server by another name, set `MOCK_OAUTH_ISSUER` (for example `http://localhost:8001`). The SDK refuses a plain-`http` issuer unless the host is `localhost`, `127.0.0.1`, or `[::1]`. For any other host, put HTTPS in front (for example a Cloudflare tunnel) and set `MOCK_OAUTH_ISSUER` to the HTTPS URL.

**Inspect state:** `curl localhost:8000/_mock/oauth` lists registered clients, live tokens, and the settings in use. `POST /_mock/reset` also clears OAuth state.

**Revoke workaround.** In `mcp` 2.x, the SDK's `/revoke` route rejects public clients (clients without a secret) with `400`. The `client_secret` field has no default, so pydantic requires it. This server replaces that one route with its own handler (`revoke_route` in `oauth.py`).

## Call log (for assertions)

HTTP mode only. These routes have no auth.

```bash
curl localhost:8000/_mock/calls             # all calls
curl localhost:8000/_mock/calls?tool=fail   # one tool
curl -X POST localhost:8000/_mock/reset     # clear before a test
curl localhost:8000/healthz
```

Each entry:

```json
{"seq": 3, "ts": 1797058688.9, "tool": "fail", "args": {"message": "x", "mode": "tool_error"},
 "outcome": "tool_error", "duration_ms": 0.0, "detail": "x"}
```

`outcome` is one of `ok`, `tool_error`, `injected_error`, `exception`, `protocol_error`. In stdio mode, use `MOCK_LOG_FILE`.

In Python tests you can skip the network:

```python
from mcp import Client
from mock_mcp import build_server
from mock_mcp.config import Settings

server = build_server(Settings(fail_rate=0.3, seed=1))
async with Client(server) as c:
    await c.call_tool("echo", {"text": "hi"})
print(server.call_log.entries())
```

## Notes

- DNS rebinding protection is off, so any Host header works. Do not expose this on a public network.
- The server advertises `tools.listChanged: false` (SDK default). `register_tool` still sends the notification; some clients ignore it unless they re-list.
- `kv` state and the in-memory call log reset when the process restarts.

## Layout

```
src/mock_mcp/
  server.py    tools, resources, prompts, fault-injection wrapper
  http.py      HTTP app: bearer auth, /healthz, /_mock routes
  oauth.py     in-memory OAuth provider, consent page, /revoke fix
  config.py    MOCK_* settings
  calllog.py   call recorder
  __main__.py  CLI
tests/         in-process pytest suite (test_oauth.py drives the HTTP app through httpx)
scripts/smoke.py  check a running server over HTTP or stdio
```
