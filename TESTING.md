# Testing with mock-mcp

This guide shows how to point an MCP client or agent harness at mock-mcp and check what it does. Each section is a short recipe. For the full list of tools and settings, see the [README](README.md).

Examples come in two shells:

- **Bash**: Linux, macOS, WSL, or Git Bash.
- **PowerShell**: Windows. Type `curl.exe`, not `curl`. In Windows PowerShell 5.1, `curl` is an alias for `Invoke-WebRequest` and takes different flags.

## Contents

1. [Start the server](#1-start-the-server)
2. [Smoke test](#2-smoke-test)
3. [Raw JSON-RPC calls](#3-raw-json-rpc-calls)
4. [Check what the client did (call log)](#4-check-what-the-client-did-call-log)
5. [Error and chaos recipes](#5-error-and-chaos-recipes)
6. [Static bearer token](#6-static-bearer-token)
7. [OAuth](#7-oauth)
8. [In-process tests in Python](#8-in-process-tests-in-python)
9. [Run this repo's tests](#9-run-this-repos-tests)

## 1. Start the server

Local, with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
uv run mock-mcp --transport http          # http://localhost:8000/mcp
```

Docker:

```bash
docker compose up -d                      # clean server on :8000
docker compose --profile chaos up -d      # also a slow, flaky, token-protected server on :8001
```

Check that it is up:

```bash
curl -s localhost:8000/healthz
# {"status":"ok","name":"mock-mcp","transport":"http"}
```

## 2. Smoke test

The smoke script connects with the MCP Python client. It lists tools, calls a few of them, and reads a resource.

```bash
uv run scripts/smoke.py http://localhost:8000/mcp
uv run scripts/smoke.py http://localhost:8001/mcp --token changeme   # chaos server
uv run scripts/smoke.py stdio                                        # starts its own stdio server
```

The last line is `OK` if all steps worked.

## 3. Raw JSON-RPC calls

Start the server in stateless JSON mode. Then each request stands alone: no session handshake and no event stream.

```bash
uv run mock-mcp --transport http --stateless --json-response
```

**Bash**

```bash
mcp() {
  curl -s localhost:8000/mcp -H 'content-type: application/json' \
    -H 'accept: application/json, text/event-stream' -H 'mcp-protocol-version: 2025-11-25' \
    -d "$1"; echo
}

mcp '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
mcp '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"echo","arguments":{"text":"hi"}}}'
mcp '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"add","arguments":{"a":2,"b":3}}}'
mcp '{"jsonrpc":"2.0","id":4,"method":"resources/read","params":{"uri":"mock://info"}}'
```

**PowerShell**

```powershell
function Invoke-Mcp([string]$Body) {
  Invoke-RestMethod -Method Post http://localhost:8000/mcp -ContentType "application/json" `
    -Headers @{ Accept = "application/json, text/event-stream"; "mcp-protocol-version" = "2025-11-25" } `
    -Body $Body | ConvertTo-Json -Depth 10
}

Invoke-Mcp '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
Invoke-Mcp '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"echo","arguments":{"text":"hi"}}}'
```

## 4. Check what the client did (call log)

The server records every tool call. Clear the log before a test, run your agent, then check the log.

```bash
curl -s -X POST localhost:8000/_mock/reset          # clear
# ... run your agent ...
curl -s localhost:8000/_mock/calls                  # all calls
curl -s 'localhost:8000/_mock/calls?tool=kv_delete' # one tool
```

Each entry has `seq`, `tool`, `args`, `outcome`, and `duration_ms`. `outcome` is one of `ok`, `tool_error`, `injected_error`, `exception`, or `protocol_error`.

Examples of checks:

- "The agent asked for approval before it deleted": check that `kv_delete` is absent, or that it comes after your approval step.
- "The agent retried after a failure": count the `flaky` entries.
- "The agent did not loop": check that the total number of calls is under a limit.

In stdio mode there are no HTTP routes. Set `MOCK_LOG_FILE=calls.jsonl` and read that file instead.

## 5. Error and chaos recipes

Each item lists the client behavior it tests, then how to trigger it.

| Behavior to test | How |
|---|---|
| Tool returns an error result | Call `fail` with `{"mode": "tool_error"}` |
| Tool crashes | Call `fail` with `{"mode": "exception"}` |
| JSON-RPC error instead of a result | Call `fail` with `{"mode": "protocol_error"}` |
| Retries | Call `flaky` with `{"fail_rate": 0.5}`. Set `MOCK_SEED` so the results repeat. |
| Timeouts and progress | Call `slow` with `{"seconds": 30, "steps": 10}` |
| Large results and truncation | Call `big_output` with `{"kb": 2048, "shape": "json"}` |
| Odd text | Call `bad_unicode` |
| Approval gates | `kv_delete` has `destructiveHint=true` |
| Elicitation (asking the user) | Call `confirm_action` |
| Sampling (asking the client's model) | Call `ask_llm` |
| Tool list changes | Call `register_tool` with `{"name": "new_tool"}` |
| Very many tools | Start with `MOCK_EXTRA_TOOLS=200` |
| Slow network | Start with `MOCK_LATENCY_MS=500 MOCK_JITTER_MS=1000` |
| Random failures on every tool | Start with `MOCK_FAIL_RATE=0.2 MOCK_SEED=7` |

Example: a slow, flaky server whose results repeat.

```bash
MOCK_LATENCY_MS=400 MOCK_FAIL_RATE=0.2 MOCK_SEED=7 uv run mock-mcp --transport http
```

```powershell
$env:MOCK_LATENCY_MS = "400"; $env:MOCK_FAIL_RATE = "0.2"; $env:MOCK_SEED = "7"
uv run mock-mcp --transport http
```

## 6. Static bearer token

The simplest auth. The server accepts one fixed token.

```bash
uv run mock-mcp --transport http --auth-token secret
```

```bash
claude mcp add --transport http mock http://localhost:8000/mcp --header "Authorization: Bearer secret"
```

A request without the token gets `401`. Use this to test that your client sends the header. To test the full OAuth flow, use [section 7](#7-oauth) instead.

## 7. OAuth

With `--oauth`, the server is also an OAuth 2.1 authorization server. It supports discovery, dynamic client registration, PKCE, refresh, and revoke. It approves every request. It is a test tool and is not secure.

### 7a. With Claude Code

Terminal 1:

```bash
uv run mock-mcp --transport http --oauth
```

Terminal 2:

```bash
claude mcp add --transport http mock-oauth http://localhost:8000/mcp
claude
```

1. In Claude Code, run `/mcp`. Expected: `mock-oauth` shows that it needs authentication.
2. Select it and authenticate. Expected: a browser tab opens and returns at once. The server shows as connected.
3. Ask Claude to call the `echo` tool. Expected: it returns your text.
4. Run `curl -s localhost:8000/_mock/oauth`. Expected: one client and one access token.

The same steps work for any MCP client that supports OAuth, such as MCP Inspector.

### 7b. OAuth edge cases

Restart the server with one of these flags, then connect again.

| Flag | What the client should do |
|---|---|
| `--oauth-token-ttl 10` | Refresh the token after 10 seconds, with no user action |
| `--oauth-fail refresh` | Refresh fails with `invalid_grant`. The client should ask the user to log in again. |
| `--oauth-fail token` | The code exchange fails. The client should show an error. |
| `--oauth-fail authorize` | The redirect returns `error=access_denied`. The client should show an error. |
| `--oauth-fail register` | Registration fails with `400`. The client should show an error. |
| `--oauth-consent` | A browser page asks Approve or Deny. Deny should end in an error in the client. |

`--oauth-fail` takes a comma list, for example `--oauth-fail token,refresh`.

### 7c. Step through the flow by hand

Start the server in stateless JSON mode:

```bash
uv run mock-mcp --transport http --oauth --stateless --json-response
```

**Bash** (needs `python3` for the PKCE hash and URL parsing)

```bash
B=http://localhost:8000
CB=http://localhost:9/cb

# 1. Register a public client
CID=$(curl -s $B/register -H 'content-type: application/json' \
  -d "{\"client_name\":\"bash-test\",\"redirect_uris\":[\"$CB\"],\"token_endpoint_auth_method\":\"none\"}" \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['client_id'])")

# 2. PKCE verifier and challenge
V=$(python3 -c "import secrets;print(secrets.token_urlsafe(48))")
C=$(python3 -c "import hashlib,base64,sys;print(base64.urlsafe_b64encode(hashlib.sha256(sys.argv[1].encode()).digest()).rstrip(b'=').decode())" "$V")

# 3. Authorize: the server redirects at once with a code
LOC=$(curl -s -o /dev/null -w '%{redirect_url}' \
  "$B/authorize?response_type=code&client_id=$CID&redirect_uri=$CB&code_challenge=$C&code_challenge_method=S256&state=s1")
CODE=$(python3 -c "import sys,urllib.parse as u;print(u.parse_qs(u.urlparse(sys.argv[1]).query)['code'][0])" "$LOC")

# 4. Exchange the code for tokens
TOK=$(curl -s $B/token -d grant_type=authorization_code -d code=$CODE -d redirect_uri=$CB \
  -d client_id=$CID -d code_verifier=$V)
AT=$(echo "$TOK" | python3 -c "import sys,json;print(json.load(sys.stdin)['access_token'])")
RT=$(echo "$TOK" | python3 -c "import sys,json;print(json.load(sys.stdin)['refresh_token'])")

# 5. Call a tool with the token
curl -s $B/mcp -H "authorization: Bearer $AT" -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' -H 'mcp-protocol-version: 2025-11-25' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{"text":"hi"}}}'; echo

# 6. Refresh, then revoke
curl -s $B/token -d grant_type=refresh_token -d refresh_token=$RT -d client_id=$CID; echo
curl -s -o /dev/null -w 'revoke: %{http_code}\n' $B/revoke -d token=$AT -d client_id=$CID
```

**PowerShell**

```powershell
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$B = "http://localhost:8000"
$cb = "http://localhost:9/cb"

# 1. Register a public client
$reg = Invoke-RestMethod -Method Post "$B/register" -ContentType "application/json" `
  -Body (@{ client_name = "ps-test"; redirect_uris = @($cb); token_endpoint_auth_method = "none" } | ConvertTo-Json)
$cid = $reg.client_id

# 2. PKCE verifier and challenge
$v = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 43 | ForEach-Object { [char]$_ })
$hash = [System.Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::ASCII.GetBytes($v))
$c = [Convert]::ToBase64String($hash).TrimEnd("=").Replace("+", "-").Replace("/", "_")

# 3. Authorize: the server redirects at once with a code
$loc = curl.exe -s -o NUL -w "%{redirect_url}" "$B/authorize?response_type=code&client_id=$cid&redirect_uri=$cb&code_challenge=$c&code_challenge_method=S256&state=s1"
$code = ([uri]$loc).Query -replace '.*code=([^&]+).*', '$1'

# 4. Exchange the code for tokens
$tok = Invoke-RestMethod -Method Post "$B/token" -Body @{
  grant_type = "authorization_code"; code = $code; redirect_uri = $cb; client_id = $cid; code_verifier = $v }
"access token: $($tok.access_token)  expires_in: $($tok.expires_in)"

# 5. Call a tool with the token
$headers = @{ Authorization = "Bearer $($tok.access_token)"; Accept = "application/json, text/event-stream"; "mcp-protocol-version" = "2025-11-25" }
$call = '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{"text":"hi"}}}'
$r = Invoke-RestMethod -Method Post "$B/mcp" -Headers $headers -ContentType "application/json" -Body $call
"echo returned: $($r.result.content[0].text)"

# 6. Refresh, then revoke
$tok2 = Invoke-RestMethod -Method Post "$B/token" -Body @{ grant_type = "refresh_token"; refresh_token = $tok.refresh_token; client_id = $cid }
"refreshed: $($tok2.access_token)"
Invoke-RestMethod -Method Post "$B/revoke" -Body @{ token = $tok2.access_token; client_id = $cid } | Out-Null
"revoked"
```

Expected result: step 5 returns `hi`, step 6 gives a new token, and revoke returns `200`. A call to `/mcp` with a revoked or old token gets `401`.

### 7d. Inspect and reset OAuth state

```bash
curl -s localhost:8000/_mock/oauth          # clients, live tokens, settings in use
curl -s -X POST localhost:8000/_mock/reset  # clears the call log and all OAuth state
```

### 7e. Docker and remote hosts

The issuer URL must be the URL that the client uses. The default is `http://localhost:<port>`, where the port is the one the server listens on inside the container.

- If Docker maps a different host port (for example `8001:8000`), set `MOCK_OAUTH_ISSUER=http://localhost:8001`.
- The OAuth library refuses a plain `http` issuer unless the host is `localhost`, `127.0.0.1`, or `[::1]`. To reach the server from another machine, put HTTPS in front of it (a reverse proxy or a tunnel). Then set `MOCK_OAUTH_ISSUER` to the HTTPS URL.

## 8. In-process tests in Python

You can test a Python harness against the server with no network and no subprocess:

```python
from mcp import Client
from mock_mcp import build_server
from mock_mcp.config import Settings

async def test_agent_handles_failures() -> None:
    server = build_server(Settings(fail_rate=0.3, seed=1))
    async with Client(server) as c:
        await c.call_tool("echo", {"text": "hi"})
    outcomes = [e["outcome"] for e in server.call_log.entries()]
    assert "ok" in outcomes or "injected_error" in outcomes
```

To test the HTTP layer as well (auth, OAuth, admin routes), build the Starlette app and drive it with `httpx`. See [tests/test_oauth.py](tests/test_oauth.py) for a working example.

## 9. Run this repo's tests

```bash
uv sync
uv run pytest -q                       # everything
uv run pytest tests/test_oauth.py -v   # OAuth only
```

The tests run in process. They need no Docker and no free ports.
