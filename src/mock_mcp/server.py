"""Mock MCP server: deterministic tools, resources, prompts, and fault injection."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
import random
import time
from typing import Annotated, Any, Callable, Literal

from mcp.server.mcpserver import Context, Elicit, ElicitationResult, MCPServer, Resolve
from mcp.server.mcpserver.resolve import Sample
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp_types import CreateMessageResult, SamplingMessage, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from .calllog import CallLog
from .config import Settings
from .oauth import MockOAuthProvider, auth_settings

# ---------------------------------------------------------------------------
# Fake data
# ---------------------------------------------------------------------------

DOCS: dict[str, dict[str, str]] = {
    "doc-001": {"title": "Restarting the API gateway", "body": "Drain traffic, run `systemctl restart gateway`, then check /healthz returns 200."},
    "doc-002": {"title": "Rotating TLS certificates", "body": "Certificates renew 30 days before expiry. Force renewal with `certctl renew --all`."},
    "doc-003": {"title": "Database backup policy", "body": "Full backup nightly at 02:00, log backups every 15 minutes, 14-day retention."},
    "doc-004": {"title": "On-call escalation", "body": "Page primary. After 15 minutes with no ack, page secondary, then the team lead."},
    "doc-005": {"title": "Adding a VLAN", "body": "Create the VLAN on the core switch, trunk it to the access switches, then add the DHCP scope."},
    "doc-006": {"title": "Printer queue stuck", "body": "Stop the spooler, clear C:\\Windows\\System32\\spool\\PRINTERS, start the spooler."},
}

CONDITIONS = ["clear", "partly cloudy", "overcast", "light rain", "snow", "windy", "fog"]


def _stable_int(text: str) -> int:
    """Same input always gives the same number, across runs and machines."""
    return int(hashlib.sha256(text.lower().encode()).hexdigest()[:8], 16)


# ---------------------------------------------------------------------------
# Structured output models
# ---------------------------------------------------------------------------


class SumResult(BaseModel):
    a: float
    b: float
    sum: float


class Weather(BaseModel):
    city: str
    temp_c: int
    condition: str
    humidity_pct: int
    wind_kph: int


class SearchHit(BaseModel):
    id: str
    title: str
    snippet: str
    score: float


class SearchResults(BaseModel):
    query: str
    hits: list[SearchHit]


class Confirm(BaseModel):
    confirm: bool = Field(description="Approve the action?")
    note: str = Field(default="", description="Optional note")


# ---------------------------------------------------------------------------
# Resolvers: server-to-client requests (elicitation, sampling).
# The SDK sends these mid-call on older protocols and as input_required
# round-trips on 2026-07-28+. Must be module level so annotations resolve.
# ---------------------------------------------------------------------------


def ask_confirm(action: str) -> Elicit[Confirm]:
    return Elicit(f"Confirm: {action}?", Confirm)


def ask_llm(prompt: str, max_tokens: int = 200) -> Sample:
    return Sample([SamplingMessage(role="user", content=TextContent(type="text", text=prompt))], max_tokens=max_tokens)


# ---------------------------------------------------------------------------
# Fault injection + call logging wrapper
# ---------------------------------------------------------------------------


class InjectedFailure(ToolError):
    pass


def _clean_args(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in kwargs.items() if not isinstance(v, Context)}
    if args:
        out["_positional"] = [a for a in args if not isinstance(a, Context)]
    return out


def instrument(fn: Callable[..., Any], name: str, settings: Settings, log: CallLog, rng: random.Random) -> Callable[..., Any]:
    """Wrap a tool: add latency, maybe inject a failure, and log the call.

    functools.wraps keeps the original signature, so the SDK still builds the
    right input schema and still injects Context.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        start = time.perf_counter()
        clean = _clean_args(args, kwargs)
        delay = settings.latency_ms + (rng.randint(0, settings.jitter_ms) if settings.jitter_ms else 0)
        if delay:
            await asyncio.sleep(delay / 1000)
        if settings.fail_rate and rng.random() < settings.fail_rate:
            log.record(name, clean, "injected_error", (time.perf_counter() - start) * 1000)
            raise InjectedFailure(f"Injected failure (MOCK_FAIL_RATE={settings.fail_rate})")
        try:
            result = fn(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        except ToolError as e:
            log.record(name, clean, "tool_error", (time.perf_counter() - start) * 1000, str(e))
            raise
        except MCPError as e:
            log.record(name, clean, "protocol_error", (time.perf_counter() - start) * 1000, str(e))
            raise
        except Exception as e:
            log.record(name, clean, "exception", (time.perf_counter() - start) * 1000, repr(e))
            raise
        log.record(name, clean, "ok", (time.perf_counter() - start) * 1000)
        return result

    return wrapper


# ---------------------------------------------------------------------------
# Server factory
# ---------------------------------------------------------------------------


def build_server(settings: Settings | None = None, log: CallLog | None = None) -> MCPServer:
    settings = settings or Settings()
    log = log or CallLog(settings.log_max, settings.log_file)
    rng = random.Random(settings.seed)
    kv: dict[str, str] = {}

    # OAuth rides on the SDK's auth support, which must be set at construction time.
    # SSE is legacy, so OAuth covers streamable HTTP only.
    use_oauth = settings.oauth and settings.transport != "sse"
    oauth_provider = MockOAuthProvider(settings) if use_oauth else None

    mcp = MCPServer(
        name=settings.name,
        version=settings.version,
        instructions=(
            "Mock MCP server for harness testing. Tools return fake, deterministic data. "
            "Use `echo` and `add` for smoke tests, `slow`/`fail`/`flaky` for error paths."
        ),
        auth=auth_settings(settings) if oauth_provider else None,
        auth_server_provider=oauth_provider,
    )
    mcp.oauth_provider = oauth_provider  # type: ignore[attr-defined]  # for /_mock/oauth and tests
    mcp.call_log = log  # type: ignore[attr-defined]  # exposed for the HTTP admin routes and tests
    mcp.settings_snapshot = settings  # type: ignore[attr-defined]

    def tool(name: str, *, read_only: bool = True, destructive: bool = False, **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            if settings.tool_enabled(name):
                mcp.add_tool(
                    instrument(fn, name, settings, log, rng),
                    name=name,
                    annotations=ToolAnnotations(readOnlyHint=read_only, destructiveHint=destructive),
                    **kw,
                )
            return fn

        return register

    # --- basic --------------------------------------------------------------

    @tool("echo")
    def echo(text: str) -> str:
        """Return the input text unchanged."""
        return text

    @tool("add")
    def add(a: float, b: float) -> SumResult:
        """Add two numbers. Returns structured output."""
        return SumResult(a=a, b=b, sum=a + b)

    @tool("get_time")
    def get_time(fixed: bool = True) -> str:
        """Return a timestamp. fixed=true returns 2026-01-01T12:00:00Z so tests stay deterministic."""
        return "2026-01-01T12:00:00Z" if fixed else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # --- realistic fake APIs --------------------------------------------------

    @tool("get_weather")
    def get_weather(city: str) -> Weather:
        """Get current weather for a city. Fake data, same city gives same answer."""
        h = _stable_int(city)
        return Weather(
            city=city,
            temp_c=(h % 45) - 10,
            condition=CONDITIONS[h % len(CONDITIONS)],
            humidity_pct=20 + h % 70,
            wind_kph=h % 50,
        )

    @tool("search_docs")
    def search_docs(query: str, limit: int = 3) -> SearchResults:
        """Keyword search over a small fixed set of ops docs."""
        terms = [t for t in query.lower().split() if t]
        hits = []
        for doc_id, d in DOCS.items():
            text = f"{d['title']} {d['body']}".lower()
            score = sum(text.count(t) for t in terms)
            if score:
                hits.append(SearchHit(id=doc_id, title=d["title"], snippet=d["body"][:80], score=float(score)))
        hits.sort(key=lambda h: (-h.score, h.id))
        return SearchResults(query=query, hits=hits[: max(1, limit)])

    @tool("get_doc")
    def get_doc(doc_id: str) -> str:
        """Fetch one doc by id (doc-001 .. doc-006). Unknown id returns a tool error."""
        if doc_id not in DOCS:
            raise ToolError(f"No document with id {doc_id!r}")
        d = DOCS[doc_id]
        return f"# {d['title']}\n\n{d['body']}"

    # --- state ------------------------------------------------------------------

    @tool("kv_set", read_only=False)
    def kv_set(key: str, value: str) -> str:
        """Store a value. State lives for the life of the server process."""
        kv[key] = value
        return f"stored {key}"

    @tool("kv_get")
    def kv_get(key: str) -> str:
        """Read a stored value. Missing key returns a tool error."""
        if key not in kv:
            raise ToolError(f"Key {key!r} not found")
        return kv[key]

    @tool("kv_delete", read_only=False, destructive=True)
    def kv_delete(key: str) -> str:
        """Delete a stored value. Marked destructive, to test approval gates."""
        existed = kv.pop(key, None) is not None
        return f"deleted {key}" if existed else f"{key} did not exist"

    # --- timing and progress -----------------------------------------------------

    @tool("slow")
    async def slow(ctx: Context, seconds: float = 2.0, steps: int = 4) -> str:
        """Sleep for `seconds`, sending `steps` progress notifications. Use to test timeouts and progress UI."""
        seconds = max(0.0, min(seconds, 600.0))
        steps = max(1, steps)
        for i in range(steps):
            await asyncio.sleep(seconds / steps)
            await ctx.report_progress(i + 1, steps, f"step {i + 1}/{steps}")
        return f"done after {seconds}s"

    @tool("emit_logs")
    async def emit_logs(ctx: Context, count: int = 3, level: Literal["debug", "info", "warning", "error"] = "info") -> str:
        """Send `count` log notifications to the client, then return."""
        for i in range(count):
            await ctx.log(level, f"mock log message {i + 1}/{count}", logger_name="mock-mcp")
        return f"sent {count} {level} log messages"

    # --- errors -------------------------------------------------------------------

    @tool("fail")
    def fail(
        message: str = "Requested failure",
        mode: Literal["tool_error", "exception", "protocol_error"] = "tool_error",
    ) -> str:
        """Always fail.
        tool_error: normal isError result the model sees.
        exception: unhandled Python exception inside the tool.
        protocol_error: JSON-RPC error instead of a tool result.
        """
        if mode == "exception":
            raise RuntimeError(message)
        if mode == "protocol_error":
            raise MCPError(-32603, message)
        raise ToolError(message)

    @tool("flaky")
    def flaky(fail_rate: float = 0.5) -> str:
        """Fail randomly with probability fail_rate. Use MOCK_SEED for repeatable runs."""
        if rng.random() < fail_rate:
            raise ToolError(f"Flaky failure (fail_rate={fail_rate})")
        return "ok"

    @tool("big_output")
    def big_output(kb: int = 64, shape: Literal["text", "json"] = "text") -> str:
        """Return about `kb` kilobytes of output. Use to test truncation and context limits."""
        kb = max(1, min(kb, 10_240))
        if shape == "json":
            rows, size, i = [], 0, 0
            while size < kb * 1024:
                row = {"id": i, "sku": f"SKU-{i:06d}", "qty": (i * 7) % 113, "desc": "lorem ipsum dolor sit amet"}
                rows.append(row)
                size += len(json.dumps(row)) + 2
                i += 1
            return json.dumps(rows)
        line = "The quick brown fox jumps over the lazy dog. 0123456789\n"
        return (line * (kb * 1024 // len(line) + 1))[: kb * 1024]

    @tool("bad_unicode")
    def bad_unicode() -> str:
        """Return text with emoji, RTL, zero-width and control characters. Use to test parsing."""
        return "emoji: 🪵🌲 | rtl: \u05e9\u05dc\u05d5\u05dd | zwj: a\u200db | nul-ish: \u0001\u0002 | quote: \"' | backslash: \\"

    # --- interaction -----------------------------------------------------------------

    @tool("confirm_action", read_only=False)
    def confirm_action(action: str, answer: Annotated[ElicitationResult[Confirm], Resolve(ask_confirm)]) -> str:
        """Ask the user to confirm via elicitation. Returns accept/decline/cancel."""
        if answer.action == "accept":
            return f"accepted: confirm={answer.data.confirm} note={answer.data.note!r}"
        return answer.action

    @tool("ask_llm")
    def ask_llm_tool(prompt: str, reply: Annotated[CreateMessageResult, Resolve(ask_llm)], max_tokens: int = 200) -> str:
        """Ask the client's LLM a question via sampling and return its reply."""
        content = reply.content
        return f"[{reply.model}] {getattr(content, 'text', content)}"

    @tool("register_tool", read_only=False)
    async def register_tool(name: str, ctx: Context) -> str:
        """Add a new tool named `name` at runtime and send tools/list_changed."""

        def dynamic(text: str = "") -> str:
            return f"{name} called with {text!r}"

        dynamic.__doc__ = f"Dynamically registered tool '{name}'."
        mcp.add_tool(instrument(dynamic, name, settings, log, rng), name=name)
        await ctx.notify_tools_changed()
        return f"registered {name}"

    # --- filler tools for large tool lists -------------------------------------------

    for i in range(1, settings.extra_tools + 1):
        fname = f"filler_{i:03d}"

        def make(n: str) -> Callable[..., str]:
            def filler(value: str = "") -> str:
                return f"{n}: {value}"

            filler.__doc__ = f"Filler tool {n}. Does nothing useful; exists to bulk up tools/list."
            return filler

        mcp.add_tool(instrument(make(fname), fname, settings, log, rng), name=fname)

    # --- resources ----------------------------------------------------------------------

    @mcp.resource("mock://info", mime_type="application/json", description="Server config and enabled tools")
    def info() -> str:
        return json.dumps(
            {
                "name": settings.name,
                "version": settings.version,
                "transport": settings.transport,
                "latency_ms": settings.latency_ms,
                "jitter_ms": settings.jitter_ms,
                "fail_rate": settings.fail_rate,
                "seed": settings.seed,
                # The static token is ignored when OAuth is on.
                "auth": bool(settings.auth_token) and oauth_provider is None,
                "oauth": oauth_provider is not None,
            },
            indent=2,
        )

    @mcp.resource("mock://docs/{doc_id}", mime_type="text/markdown", description="One ops doc by id")
    def doc_resource(doc_id: str) -> str:
        d = DOCS.get(doc_id)
        if d is None:
            raise ValueError(f"No document {doc_id}")
        return f"# {d['title']}\n\n{d['body']}"

    @mcp.resource("mock://kv/{key}", mime_type="text/plain", description="A value from the kv store")
    def kv_resource(key: str) -> str:
        if key not in kv:
            raise ValueError(f"Key {key} not found")
        return kv[key]

    # --- prompts --------------------------------------------------------------------------

    @mcp.prompt(description="Summarize text in a fixed number of bullets")
    def summarize(text: str, bullets: str = "3") -> str:
        return f"Summarize the following in {bullets} bullet points:\n\n{text}"

    @mcp.prompt(description="Review code for bugs and style")
    def code_review(code: str, language: str = "python") -> str:
        return f"Review this {language} code. List bugs first, then style issues.\n\n```{language}\n{code}\n```"

    return mcp
