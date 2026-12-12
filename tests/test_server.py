"""In-process tests. No network, no subprocess."""

from __future__ import annotations

import json

import mcp_types as types
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from mock_mcp import build_server
from mock_mcp.config import Settings

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def text(result: types.CallToolResult) -> str:
    return result.content[0].text  # type: ignore[union-attr]


async def test_lists_core_tools() -> None:
    async with Client(build_server()) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert {"echo", "add", "get_weather", "slow", "fail", "kv_set"} <= names


async def test_echo_and_structured_add() -> None:
    async with Client(build_server()) as c:
        assert text(await c.call_tool("echo", {"text": "hi"})) == "hi"
        r = await c.call_tool("add", {"a": 2, "b": 3})
    assert r.structured_content == {"a": 2.0, "b": 3.0, "sum": 5.0}


async def test_weather_is_deterministic() -> None:
    async with Client(build_server()) as c:
        a = await c.call_tool("get_weather", {"city": "Bozeman"})
        b = await c.call_tool("get_weather", {"city": "bozeman"})
    assert a.structured_content["temp_c"] == b.structured_content["temp_c"]


async def test_search_and_get_doc() -> None:
    async with Client(build_server()) as c:
        r = await c.call_tool("search_docs", {"query": "backup"})
        assert r.structured_content["hits"][0]["id"] == "doc-003"
        assert "Database backup" in text(await c.call_tool("get_doc", {"doc_id": "doc-003"}))
        missing = await c.call_tool("get_doc", {"doc_id": "doc-999"})
    assert missing.is_error


async def test_kv_state_and_resource() -> None:
    async with Client(build_server()) as c:
        await c.call_tool("kv_set", {"key": "color", "value": "green"})
        assert text(await c.call_tool("kv_get", {"key": "color"})) == "green"
        res = await c.read_resource("mock://kv/color")
        assert res.contents[0].text == "green"  # type: ignore[union-attr]
        await c.call_tool("kv_delete", {"key": "color"})
        assert (await c.call_tool("kv_get", {"key": "color"})).is_error


async def test_destructive_annotation() -> None:
    async with Client(build_server()) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert tools["kv_delete"].annotations.destructive_hint is True
    assert tools["echo"].annotations.read_only_hint is True


async def test_fail_modes() -> None:
    async with Client(build_server()) as c:
        assert (await c.call_tool("fail", {"mode": "tool_error"})).is_error
        assert (await c.call_tool("fail", {"mode": "exception"})).is_error
        with pytest.raises(MCPError):
            await c.call_tool("fail", {"mode": "protocol_error"})


async def test_progress_notifications() -> None:
    seen: list[float] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append(progress)

    async with Client(build_server()) as c:
        r = await c.call_tool("slow", {"seconds": 0.1, "steps": 3}, progress_callback=on_progress)
    assert not r.is_error
    assert seen == [1, 2, 3]


async def test_big_output_size() -> None:
    async with Client(build_server()) as c:
        assert len(text(await c.call_tool("big_output", {"kb": 8}))) == 8 * 1024
        rows = json.loads(text(await c.call_tool("big_output", {"kb": 4, "shape": "json"})))
    assert rows[0]["sku"] == "SKU-000000"


async def test_elicitation_accept() -> None:
    async def elicit(ctx, params):  # noqa: ANN001
        return types.ElicitResult(action="accept", content={"confirm": True, "note": "ok"})

    async with Client(build_server(), elicitation_callback=elicit) as c:
        r = await c.call_tool("confirm_action", {"action": "delete everything"})
    assert "confirm=True" in text(r)


async def test_register_tool_at_runtime() -> None:
    async with Client(build_server()) as c:
        await c.call_tool("register_tool", {"name": "late_tool"})
        names = {t.name for t in (await c.list_tools()).tools}
        assert "late_tool" in names
        assert "late_tool called" in text(await c.call_tool("late_tool", {"text": "x"}))


async def test_tool_allowlist_and_extra_tools() -> None:
    s = Settings(tools=frozenset({"echo", "add"}), extra_tools=5)
    async with Client(build_server(s)) as c:
        names = sorted(t.name for t in (await c.list_tools()).tools)
    assert names == ["add", "echo", "filler_001", "filler_002", "filler_003", "filler_004", "filler_005"]


async def test_injected_failures_are_seeded() -> None:
    async def run() -> list[bool]:
        async with Client(build_server(Settings(fail_rate=0.5, seed=42))) as c:
            return [(await c.call_tool("echo", {"text": "x"})).is_error for _ in range(20)]

    first, second = await run(), await run()
    assert first == second
    assert any(first) and not all(first)


async def test_call_log_records_outcomes() -> None:
    server = build_server()
    async with Client(server) as c:
        await c.call_tool("echo", {"text": "a"})
        await c.call_tool("fail", {})
    entries = server.call_log.entries()  # type: ignore[attr-defined]
    assert [(e["tool"], e["outcome"]) for e in entries] == [("echo", "ok"), ("fail", "tool_error")]
    assert entries[0]["args"] == {"text": "a"}


async def test_prompts() -> None:
    async with Client(build_server()) as c:
        names = {p.name for p in (await c.list_prompts()).prompts}
        assert {"summarize", "code_review"} <= names
        p = await c.get_prompt("summarize", {"text": "hello", "bullets": "2"})
    assert "2 bullet points" in p.messages[0].content.text  # type: ignore[union-attr]


async def test_elicitation_decline() -> None:
    async def elicit(ctx, params):  # noqa: ANN001
        return types.ElicitResult(action="decline")

    async with Client(build_server(), elicitation_callback=elicit) as c:
        assert text(await c.call_tool("confirm_action", {"action": "x"})) == "decline"


async def test_sampling() -> None:
    async def sample(ctx, params):  # noqa: ANN001
        return types.CreateMessageResult(
            role="assistant", model="fake-model", content=types.TextContent(type="text", text="pong")
        )

    async with Client(build_server(), sampling_callback=sample) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert "reply" not in tools["ask_llm"].input_schema["properties"]
        assert text(await c.call_tool("ask_llm", {"prompt": "ping"})) == "[fake-model] pong"
