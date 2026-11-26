import asyncio

import pytest


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("MSOX_RESOURCE", "SIM")
    from msox2024a_mcp import server as srv

    monkeypatch.setattr(srv, "_scope", None)
    return srv


def test_tools_registered(server):
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"identify", "configure_channel", "measure", "get_waveform", "screenshot"} <= names
    assert "scpi_write" not in names  # raw SCPI is opt-in


def test_call_measure_tool(server):
    asyncio.run(server.mcp.call_tool("measure", {"channel": 1, "measurements": ["frequency"]}))
    assert server.measure(1, ["frequency"])["frequency"]["value"] == pytest.approx(1000)


def test_configure_channel_tool_reports_ok(server):
    out = server.configure_channel(1, scale_v_per_div=1.0)
    assert out["ok"] and out["scale_v_per_div"] == 1.0


def test_errors_reach_the_model(monkeypatch):
    monkeypatch.setenv("MSOX_RESOURCE", "SIM")
    from mcp.server.mcpserver.exceptions import ToolError

    from msox2024a_mcp import server as srv

    def boom():
        raise RuntimeError("No InfiniiVision 2000 X-Series scope found")

    monkeypatch.setattr(srv, "scope", boom)
    with pytest.raises(ToolError) as ei:
        asyncio.run(srv.mcp.call_tool("identify", {}))
    assert "No InfiniiVision" in str(ei.value)


def test_phase_tools(server):
    server.configure_channel(2, display=True)
    assert server.measure_phase(2, 1)["phase"]["value"] == pytest.approx(-30)
    out = server.show_measurements([{"measurement": "phase", "channel": 2, "reference_channel": 1}])
    assert out["ok"] and out["displayed"][0]["label"] == "Phase(2-1)"
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"measure_phase", "show_measurements", "read_displayed_measurements"} <= names


def test_wavegen_tool(server):
    out = server.configure_wavegen(function="ramp", frequency_hz=1e3, ramp_symmetry_pct=20, output=True)
    assert out["ok"] and out["function"] == "ramp" and out["symmetry_pct"] == 20
    assert server.get_status()["wavegen"]["output"]
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert "configure_wavegen" in names
