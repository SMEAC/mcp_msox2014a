"""End-to-end tests through the MCP protocol using the in-memory FastMCP client."""

import asyncio
import json

import pytest
from fastmcp import Client

from msox2014a_mcp.server import mcp
from msox2014a_mcp.session import SESSION


@pytest.fixture(autouse=True)
def _sim(tmp_path, monkeypatch):
    monkeypatch.setenv("MSOX_MCP_CAPTURE_DIR", str(tmp_path))
    monkeypatch.delenv("MSOX_RESOURCE", raising=False)
    SESSION.disconnect()
    SESSION.last_capture = None
    yield
    SESSION.disconnect()


def run(coro):
    return asyncio.run(coro)


async def _call(client, tool, **args):
    res = await client.call_tool(tool, args)
    return res


def call(tool, **args):
    async def go():
        async with Client(mcp) as c:
            await c.call_tool("scope_device", {"operation": "connect", "resource": "SIM"})
            return await c.call_tool(tool, args)
    return run(go())


def test_lists_tools():
    async def go():
        async with Client(mcp) as c:
            return [t.name for t in await c.list_tools()]
    names = run(go())
    for n in ["scope_device", "scope_configure", "scope_trigger", "scope_capture",
              "scope_measure", "scope_wavegen", "scope_scpi", "scope_help"]:
        assert n in names


def test_not_connected_error():
    async def go():
        async with Client(mcp) as c:
            return await c.call_tool("scope_capture", {"operation": "single"}, raise_on_error=False)
    res = run(go())
    assert res.is_error
    assert "Not connected" in res.content[0].text


def test_full_workflow(tmp_path):
    async def go():
        async with Client(mcp) as c:
            r = await c.call_tool("scope_device", {"operation": "connect", "resource": "SIM"})
            assert r.data["simulated"] is True
            await c.call_tool("scope_device", {"operation": "autoscale"})
            r = await c.call_tool("scope_capture", {"operation": "single", "channels": "1,2",
                                                    "points": 10000, "digital": True})
            assert set(r.data["traces"]) == {"CH1", "CH2", "POD1"}
            r = await c.call_tool("scope_measure", {"operation": "all"})
            assert r.data["measurements"]["CH2"]["duty"] == pytest.approx(30, abs=1)
            r = await c.call_tool("scope_measure", {"operation": "phase", "channel": "1", "channel2": "2"})
            assert r.data["phase_deg"] == pytest.approx(90, abs=3)
            r = await c.call_tool("scope_measure", {"operation": "fft", "channel": "2"})
            assert r.data["fundamental_hz"] == pytest.approx(1000, rel=0.02)
            r = await c.call_tool("scope_measure", {"operation": "scope", "channel": "2",
                                                    "items": ["frequency", "duty"]})
            assert r.data["measurements"]["frequency"] == pytest.approx(1000, rel=0.01)
            r = await c.call_tool("scope_capture", {"operation": "preview", "max_preview_points": 100})
            assert len(r.data["traces"]["CH1"]["v"]) <= 100
            r = await c.call_tool("scope_capture", {"operation": "export_csv", "file_name": "cap"})
            assert r.data["path"].endswith("cap.csv")
            r = await c.call_tool("scope_capture", {"operation": "export_summary"})
            assert "measurements" in json.loads((tmp_path / r.data["path"].split("\\")[-1].split("/")[-1]).read_text())
            r = await c.call_tool("scope_capture", {"operation": "screenshot"})
            assert r.content[0].type == "image"
            r = await c.call_tool("scope_scpi", {"command": "*IDN?"})
            assert "MSO-X 2014A" in r.data["response"]
            r = await c.call_tool("scope_scpi", {"command": ":NOT:A:CMD"})
            assert r.data["scope_errors"][0].startswith("-113")
            r = await c.call_tool("scope_wavegen", {"operation": "set", "function": "sine",
                                                    "frequency": 5000, "output": True})
            assert r.data["output"] is True
            res = await c.read_resource("msox://status")
            assert json.loads(res[0].text)["connected"] is True
    run(go())


def test_trigger_timeout_is_reported():
    async def go():
        async with Client(mcp) as c:
            await c.call_tool("scope_device", {"operation": "connect", "resource": "SIM"})
            await c.call_tool("scope_trigger", {"operation": "set", "source": "1", "level": 9.0,
                                                "sweep": "normal"})
            return await c.call_tool("scope_capture", {"operation": "single", "timeout_s": 1},
                                     raise_on_error=False)
    res = run(go())
    assert res.is_error and "No trigger" in res.content[0].text


def test_help():
    r = call("scope_help", operation="quickstart")
    assert "scope_device" in r.content[0].text
