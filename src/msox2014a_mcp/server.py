"""FastMCP server exposing the MSO-X 2014A as a set of ``scope_*`` tools."""

from __future__ import annotations

import csv
import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from pydantic import Field

from . import __version__, analysis
from .driver import SCOPE_MEASUREMENTS, Capture, Trace
from .help_text import FAQ, HARDWARE_GUIDE, QUICKSTART, TOOL_HELP
from .scpi import ANALOG_CHANNELS, canon_header
from .session import SESSION

INSTRUCTIONS = """\
Controls an Agilent/Keysight MSO-X 2014A mixed-signal oscilloscope (4 analog
channels, 8 digital channels, optional WaveGen) over USB/LAN via VISA.
Start with scope_device(operation='connect') - resource='SIM' gives a built-in
simulator. Typical flow: connect -> autoscale or configure -> scope_capture
(single) -> scope_measure / preview / export. scope_help(operation='quickstart')
explains more.
"""

mcp = FastMCP("msox2014a", instructions=INSTRUCTIONS, version=__version__)

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _r(v: Any, sig: int = 6) -> Any:
    """Round floats to `sig` significant digits; recurse into containers."""
    if isinstance(v, float):
        if v == 0 or not math.isfinite(v):
            return v
        return float(f"{v:.{sig}g}")
    if isinstance(v, dict):
        return {k: _r(x, sig) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_r(x, sig) for x in v]
    return v


def _channels(channels: str | int | list[str | int] | None) -> list[str]:
    if channels is None:
        return []
    if isinstance(channels, (list, tuple)):
        items = channels
    else:
        items = [c for c in re.split(r"[,\s]+", str(channels)) if c]
    return [str(c) for c in items]


def _safe_name(name: str | None, default_stem: str, ext: str) -> Path:
    stem = name or f"{default_stem}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(stem).name)
    if not stem.lower().endswith(ext):
        stem += ext
    return SESSION.capture_dir / stem


def _need_capture() -> Capture:
    if SESSION.last_capture is None:
        raise RuntimeError("No capture yet. Run scope_capture(operation='single') first.")
    return SESSION.last_capture


def _trace_summary(tr: Trace) -> dict[str, Any]:
    out: dict[str, Any] = {
        "points": len(tr.t),
        "sample_rate_sa_s": tr.preamble.sample_rate,
        "t_start_s": float(tr.t[0]) if len(tr.t) else None,
        "t_end_s": float(tr.t[-1]) if len(tr.t) else None,
    }
    if tr.digital:
        out["bits_toggling"] = [f"D{b}" for b in range(8) if np.any(np.diff(tr.bit(b)))]
    else:
        m = analysis.measure_all(tr.t, tr.y)
        out.update({k: m[k] for k in ("vpp", "vmin", "vmax", "vavg", "frequency")})
        if tr.preamble.format == 0:
            codes = np.round((tr.y - tr.preamble.yorigin) / tr.preamble.yincrement + tr.preamble.yreference)
            if np.any(codes <= 0) or np.any(codes >= 255):
                out["warning"] = "Signal clipped (off-screen vertically) - increase V/div or adjust offset."
    return _r(out)


def _capture_summary(cap: Capture) -> dict[str, Any]:
    return {
        "timestamp": cap.timestamp,
        "traces": {k: _trace_summary(tr) for k, tr in cap.traces.items()},
        "timebase": _r(cap.settings.get("timebase")),
        "trigger": _r(cap.settings.get("trigger")),
    }


def _with_errors(result: dict[str, Any]) -> dict[str, Any]:
    """Append any queued instrument errors to a result."""
    if SESSION.scope is not None:
        errs = SESSION.scope.errors()
        if errs:
            result["scope_errors"] = errs
    return result


# --------------------------------------------------------------------------
# scope_device
# --------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Scope device / connection"})
def scope_device(
    operation: Annotated[
        Literal["list", "connect", "disconnect", "status", "identify", "options",
                "reset", "clear", "autoscale", "errors"],
        Field(description="list: find VISA instruments | connect | disconnect | status: run state + "
                          "main settings | identify: *IDN? | options: installed licences | reset: *RST "
                          "factory default | clear: *CLS | autoscale: front-panel Auto Scale | errors: "
                          "drain the scope error queue"),
    ],
    resource: Annotated[str | None, Field(
        description="VISA resource for connect, e.g. 'USB0::0x0957::0x1798::MY12345678::INSTR', "
                    "'TCPIP0::192.168.1.50::inst0::INSTR', or 'SIM' for the simulator. "
                    "Omit to use $MSOX_RESOURCE or auto-detect.")] = None,
    probe: Annotated[bool, Field(description="list: query *IDN? of Keysight/LAN instruments")] = True,
    timeout_s: Annotated[float, Field(description="connect: I/O timeout in seconds")] = 10.0,
) -> dict[str, Any]:
    """Discover, connect to and manage the MSO-X 2014A."""
    if operation == "list":
        return SESSION.discover(probe=probe)
    if operation == "connect":
        return SESSION.connect(resource, timeout_s=timeout_s)
    if operation == "disconnect":
        return {"disconnected": SESSION.disconnect()}
    if operation == "status" and SESSION.scope is None and not os.environ.get("MSOX_RESOURCE"):
        return {"connected": False, "hint": "scope_device(operation='connect', resource='SIM' or VISA address)"}

    scope = SESSION.require()
    with SESSION.lock:
        if operation == "status":
            return _r({"connected": True, "resource": SESSION.resource, "simulated": SESSION.simulated,
                       **scope.status(), "has_last_capture": SESSION.last_capture is not None})
        if operation == "identify":
            return scope.identify()
        if operation == "options":
            return {"options": scope.options()}
        if operation == "reset":
            scope.reset()
            return _with_errors({"reset": True})
        if operation == "clear":
            scope.clear_status()
            return {"cleared": True}
        if operation == "autoscale":
            scope.autoscale()
            return _with_errors(_r({
                "autoscaled": True,
                "timebase": scope.get_timebase(),
                "trigger": scope.get_trigger(),
                "channels": [scope.get_channel(n) for n in ANALOG_CHANNELS],
            }))
        if operation == "errors":
            return {"errors": scope.errors()}
    raise ValueError(f"Unknown operation {operation}")


# --------------------------------------------------------------------------
# scope_configure
# --------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Configure channels / timebase / acquisition"})
def scope_configure(
    operation: Annotated[
        Literal["channel", "timebase", "acquire", "digital", "get", "save_setup", "recall_setup"],
        Field(description="channel: analog channel settings | timebase | acquire: acquisition mode | "
                          "digital: D0-D7 display/threshold | get: read the full configuration | "
                          "save_setup / recall_setup: internal slot 0-9 or a file in the capture dir"),
    ],
    channel: Annotated[str | int | None, Field(description="Analog channel 1-4 (or 'ch2')")] = None,
    display: Annotated[bool | None, Field(description="Channel / digital bit on or off")] = None,
    scale: Annotated[float | None, Field(description="Volts per division")] = None,
    offset: Annotated[float | None, Field(description="Vertical offset in volts (value at screen centre)")] = None,
    coupling: Annotated[Literal["AC", "DC"] | None, Field(description="Input coupling")] = None,
    probe_attenuation: Annotated[float | None, Field(description="Probe ratio, e.g. 1 or 10")] = None,
    bw_limit: Annotated[bool | None, Field(description="20 MHz bandwidth limit")] = None,
    invert: Annotated[bool | None, Field(description="Invert channel")] = None,
    label: Annotated[str | None, Field(description="Channel / digital bit label (max 10 chars)")] = None,
    time_scale: Annotated[float | None, Field(description="Seconds per division (10 divisions on screen)")] = None,
    time_position: Annotated[float | None, Field(description="Trigger-to-reference delay in seconds")] = None,
    time_mode: Annotated[Literal["main", "window", "xy", "roll"] | None, Field()] = None,
    time_reference: Annotated[Literal["left", "center", "right"] | None, Field(
        description="Where the trigger point sits on screen")] = None,
    acquire_type: Annotated[Literal["normal", "average", "hresolution", "peak"] | None, Field()] = None,
    average_count: Annotated[int | None, Field(description="Averages (2-65536) for acquire_type=average")] = None,
    digital_bit: Annotated[int | None, Field(description="Digital bit 0-7; omit to apply to all bits")] = None,
    threshold: Annotated[str | float | None, Field(
        description="Digital threshold: 'TTL' (1.4 V), 'CMOS' (2.5 V), 'ECL' (-1.3 V) or volts")] = None,
    slot: Annotated[int | None, Field(description="save/recall: internal setup slot 0-9")] = None,
    file_name: Annotated[str | None, Field(description="save/recall: setup file name in the capture dir")] = None,
) -> dict[str, Any]:
    """Configure the analog channels, timebase, acquisition mode and digital (MSO) channels."""
    scope = SESSION.require()
    with SESSION.lock:
        if operation == "channel":
            if channel is None:
                raise ValueError("channel is required")
            res = scope.set_channel(channel, display=display, scale=scale, offset=offset, coupling=coupling,
                                    probe=probe_attenuation, bw_limit=bw_limit, invert=invert, label=label)
            return _with_errors(_r(res))
        if operation == "timebase":
            return _with_errors(_r(scope.set_timebase(time_scale, time_position, time_mode, time_reference)))
        if operation == "acquire":
            return _with_errors(_r(scope.set_acquire(acquire_type, average_count)))
        if operation == "digital":
            return _with_errors(_r(scope.set_digital(digital_bit, display, label, threshold)))
        if operation == "get":
            chans = [channel] if channel is not None else list(ANALOG_CHANNELS)
            return _r({
                "channels": [scope.get_channel(c) for c in chans],
                "timebase": scope.get_timebase(),
                "acquire": scope.get_acquire(),
                "trigger": scope.get_trigger(),
                "digital": scope.get_digital() if channel is None else None,
            })
        if operation == "save_setup":
            if slot is not None:
                scope.save_setup_slot(slot)
                return _with_errors({"saved": f"slot {slot}"})
            path = _safe_name(file_name, "setup", ".scp")
            path.write_bytes(scope.get_setup_blob())
            return {"saved": str(path)}
        if operation == "recall_setup":
            if slot is not None:
                scope.recall_setup_slot(slot)
                return _with_errors({"recalled": f"slot {slot}"})
            if not file_name:
                raise ValueError("Give slot (0-9) or file_name")
            path = _safe_name(file_name, "setup", ".scp")
            scope.set_setup_blob(path.read_bytes())
            return _with_errors({"recalled": str(path)})
    raise ValueError(f"Unknown operation {operation}")


# --------------------------------------------------------------------------
# scope_trigger
# --------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Trigger setup and control"})
def scope_trigger(
    operation: Annotated[
        Literal["set", "get", "force", "arm", "status"],
        Field(description="set: configure edge trigger | get | force: force a trigger now | "
                          "arm: single-shot arm (:SINGle) | status: running? triggered since last check?"),
    ],
    source: Annotated[str | int | None, Field(
        description="1-4/'ch1'..'ch4', 'd0'..'d7', 'ext', 'line' or 'wgen'")] = None,
    level: Annotated[float | None, Field(description="Trigger level in volts")] = None,
    slope: Annotated[Literal["rising", "falling", "either", "alternate"] | None, Field()] = None,
    sweep: Annotated[Literal["auto", "normal"] | None, Field(
        description="auto: free-runs without trigger | normal: waits for a trigger")] = None,
    coupling: Annotated[Literal["dc", "ac", "lfreject"] | None, Field()] = None,
    holdoff: Annotated[float | None, Field(description="Holdoff in seconds (40 ns - 10 s)")] = None,
    hf_reject: Annotated[bool | None, Field(description="High-frequency reject (50 kHz LPF)")] = None,
    noise_reject: Annotated[bool | None, Field(description="Noise reject (increased hysteresis)")] = None,
    wait_s: Annotated[float, Field(description="arm: seconds to wait for the trigger (0 = don't wait)")] = 0.0,
) -> dict[str, Any]:
    """Configure and control the edge trigger."""
    scope = SESSION.require()
    with SESSION.lock:
        if operation == "set":
            return _with_errors(_r(scope.set_edge_trigger(source, level, slope, sweep, coupling,
                                                          holdoff, hf_reject, noise_reject)))
        if operation == "get":
            return _r(scope.get_trigger())
        if operation == "force":
            scope.force_trigger()
            return _with_errors({"forced": True})
        if operation == "arm":
            scope.triggered_since_last_check()  # clear TER
            scope.single()
            res: dict[str, Any] = {"armed": True}
            if wait_s > 0:
                res["triggered"] = scope.wait_for_trigger(wait_s)
            return _with_errors(res)
        if operation == "status":
            return {"running": scope.is_running(), "triggered_since_last_check": scope.triggered_since_last_check()}
    raise ValueError(f"Unknown operation {operation}")


# --------------------------------------------------------------------------
# scope_capture
# --------------------------------------------------------------------------


def _preview(cap: Capture, max_points: int) -> dict[str, Any]:
    out: dict[str, Any] = {"timestamp": cap.timestamp, "units": {"t": "s", "v": "V"}, "traces": {}}
    for name, tr in cap.traces.items():
        if tr.digital:
            bits = {}
            for b in range(8):
                y = tr.bit(b)
                idx = np.r_[0, np.nonzero(np.diff(y))[0] + 1]
                edges = [[_r(float(tr.t[i])), int(y[i])] for i in idx[:max_points]]
                bits[f"D{b}"] = {"transitions": edges, "truncated": len(idx) > max_points}
            out["traces"][name] = {"format": "list of [t, level] at each transition", "bits": bits}
        else:
            t, v = analysis.decimate_minmax(tr.t, tr.y, max_points)
            out["traces"][name] = {
                "points_total": len(tr.t),
                "points_shown": len(t),
                "decimation": "min/max" if len(t) < len(tr.t) else "none",
                "t": _r([float(x) for x in t], 5),
                "v": _r([float(x) for x in v], 4),
            }
    return out


def _export_csv(cap: Capture, file_name: str | None) -> Path:
    path = _safe_name(file_name, "capture", ".csv")
    analog = [tr for tr in cap.traces.values() if not tr.digital]
    digital = [tr for tr in cap.traces.values() if tr.digital]
    base = (analog or digital)[0]
    cols: list[tuple[str, np.ndarray]] = [("time_s", base.t)]
    for tr in analog:
        cols.append((f"{tr.source}_V", tr.y))
    for tr in digital:
        for b in range(8):
            cols.append((f"D{b}", tr.bit(b)))
    n = min(len(c) for _, c in cols)
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow([c for c, _ in cols])
        data = np.column_stack([c[:n] for _, c in cols])
        for row in data:
            w.writerow([f"{x:.9g}" for x in row])
    return path


@mcp.tool(annotations={"title": "Capture waveforms"})
def scope_capture(
    operation: Annotated[
        Literal["single", "fetch", "preview", "export_csv", "export_summary", "last",
                "screenshot", "run", "stop"],
        Field(description="single: acquire a new triggered record (:DIGitize) and download it | "
                          "fetch: download what the scope currently holds without re-acquiring | "
                          "preview: decimated waveform arrays of the last capture | export_csv | "
                          "export_summary: JSON with settings + measurements | last: summary of last "
                          "capture | screenshot: PNG of the scope display | run / stop: acquisition control"),
    ],
    channels: Annotated[str | list[str] | None, Field(
        description="Analog channels, e.g. '1,2' or ['ch1','ch3']. Default '1'")] = "1",
    digital: Annotated[bool, Field(description="Also capture D0-D7 (MSO pod)")] = False,
    points: Annotated[int, Field(description="Points per channel to download (up to ~62.5k normal, "
                                             "100k raw)")] = 1000,
    points_mode: Annotated[Literal["normal", "maximum", "raw"], Field(
        description="normal: screen record | raw/maximum: full acquisition memory (scope stopped)")] = "normal",
    high_res: Annotated[bool, Field(description="Transfer 16-bit WORD data (useful with average/hresolution)")] = False,
    max_preview_points: Annotated[int, Field(description="preview: max points per trace")] = 250,
    timeout_s: Annotated[float, Field(description="single: seconds to wait for a trigger")] = 10.0,
    file_name: Annotated[str | None, Field(description="export/screenshot file name (in capture dir)")] = None,
    save: Annotated[bool, Field(description="screenshot: also save PNG to the capture dir")] = False,
    ink_saver: Annotated[bool, Field(description="screenshot: white background")] = False,
) -> Any:
    """Acquire and download waveforms, export them, or grab a screenshot."""
    if operation in ("preview", "export_csv", "export_summary", "last"):
        cap = _need_capture()
        if operation == "preview":
            return _preview(cap, max_preview_points)
        if operation == "export_csv":
            path = _export_csv(cap, file_name)
            return {"path": str(path), "rows": min(len(t.t) for t in cap.traces.values()),
                    "columns": list(cap.traces)}
        if operation == "last":
            return _capture_summary(cap)
        # export_summary
        summary = _capture_summary(cap)
        summary["settings"] = _r(cap.settings)
        summary["measurements"] = {k: _r(analysis.measure_all(tr.t, tr.y))
                                   for k, tr in cap.traces.items() if not tr.digital}
        summary["preambles"] = {k: tr.preamble.as_dict() for k, tr in cap.traces.items()}
        path = _safe_name(file_name, "summary", ".json")
        path.write_text(json.dumps(summary, indent=2, default=str))
        return {"path": str(path), **summary}

    scope = SESSION.require()
    with SESSION.lock:
        if operation in ("single", "fetch"):
            chans = _channels(channels)
            cap = scope.capture(chans, digital=digital, points=points, points_mode=points_mode,
                                fmt="WORD" if high_res else "BYTE", acquire=operation == "single",
                                timeout_s=timeout_s)
            SESSION.last_capture = cap
            return _with_errors(_capture_summary(cap))
        if operation == "screenshot":
            png = scope.screenshot(ink_saver=ink_saver)
            if not png:
                raise RuntimeError(f"Screenshot failed: {scope.errors()}")
            content: list[Any] = [Image(data=png, format="png")]
            if save:
                path = _safe_name(file_name, "screenshot", ".png")
                path.write_bytes(png)
                content.append(f"Saved to {path}")
            return content
        if operation == "run":
            scope.run()
            return {"running": True}
        if operation == "stop":
            scope.stop()
            return {"running": False}
    raise ValueError(f"Unknown operation {operation}")


# --------------------------------------------------------------------------
# scope_measure
# --------------------------------------------------------------------------

DEFAULT_SCOPE_ITEMS = ["vpp", "vavg", "vrms", "frequency", "period", "duty", "rise_time", "fall_time"]


@mcp.tool(annotations={"title": "Measurements & FFT"})
def scope_measure(
    operation: Annotated[
        Literal["all", "fresh", "scope", "fft", "phase", "list"],
        Field(description="all: compute measurements on the last capture (host-side) | fresh: capture "
                          "now, then compute | scope: use the scope's own :MEASure engine on the live "
                          "acquisition | fft: spectrum/peaks/THD of the last capture | phase: phase & delay "
                          "channel->channel2 on the last capture | list: available measurement names"),
    ],
    channel: Annotated[str | int | None, Field(description="Channel 1-4 (default: every analog trace "
                                                            "in the capture, or CH1)")] = None,
    channel2: Annotated[str | int | None, Field(description="Second channel for phase/delay")] = None,
    items: Annotated[list[str] | None, Field(description="scope: measurement names (see 'list')")] = None,
    points: Annotated[int, Field(description="fresh: points to capture")] = 10000,
    window: Annotated[Literal["hann", "hamming", "blackman", "flattop", "rectangular"], Field(
        description="fft window")] = "hann",
    n_peaks: Annotated[int, Field(description="fft: number of spectral peaks to report")] = 8,
    include_spectrum: Annotated[bool, Field(description="fft: include a decimated dBV spectrum")] = False,
) -> dict[str, Any]:
    """Measure amplitude/timing parameters, phase, or the spectrum of a signal."""
    if operation == "list":
        return {"host_side": list(analysis.MEASUREMENT_NAMES),
                "scope_side": sorted(SCOPE_MEASUREMENTS),
                "two_source": ["phase", "delay"]}

    if operation == "scope":
        scope = SESSION.require()
        with SESSION.lock:
            names = items or DEFAULT_SCOPE_ITEMS
            src = channel if channel is not None else 1
            res = scope.measure_many(names, src, channel2)
            return _with_errors(_r({"source": str(src), "source2": channel2, "measurements": res,
                                    "note": "None means the scope could not make the measurement "
                                            "(9.9E+37); check the signal is on screen"}))

    if operation == "fresh":
        scope = SESSION.require()
        chans = [channel] if channel is not None else ["1"]
        if channel2 is not None:
            chans.append(channel2)
        with SESSION.lock:
            SESSION.last_capture = scope.capture(chans, points=points)

    cap = _need_capture()

    if operation == "phase":
        a = cap.get(channel if channel is not None else 1)
        b = cap.get(channel2 if channel2 is not None else 2)
        if a.digital or b.digital:
            raise ValueError("phase needs two analog channels")
        return _r({"from": a.source, "to": b.source, **analysis.phase_delay(a.t, a.y, b.y)})

    if operation == "fft":
        tr = cap.get(channel if channel is not None else 1)
        if tr.digital:
            raise ValueError("fft needs an analog channel")
        res = analysis.fft_analysis(tr.t, tr.y, window=window, n_peaks=n_peaks)
        res = _r({"channel": tr.source, "points": len(tr.t), **res})
        if include_spectrum:
            res["spectrum"] = analysis.spectrum_preview(tr.t, tr.y, window)
        return res

    # all / fresh
    if channel is not None:
        traces = [cap.get(channel)]
    else:
        traces = [tr for tr in cap.traces.values() if not tr.digital]
    out = {tr.source: _r(analysis.measure_all(tr.t, tr.y)) for tr in traces}
    return {"timestamp": cap.timestamp, "measurements": out,
            "units": "volts, seconds, hertz, percent (duty/overshoot/preshoot)"}


# --------------------------------------------------------------------------
# scope_wavegen
# --------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Built-in WaveGen"})
def scope_wavegen(
    operation: Annotated[Literal["get", "set", "on", "off"], Field(
        description="Built-in 20 MHz function generator (needs DSOX2WAVEGEN licence)")],
    function: Annotated[Literal["sine", "square", "ramp", "pulse", "noise", "dc"] | None, Field()] = None,
    frequency: Annotated[float | None, Field(description="Hz (sine up to 20 MHz, square/pulse 10 MHz, "
                                                         "ramp 100 kHz)")] = None,
    amplitude: Annotated[float | None, Field(description="Volts peak-to-peak")] = None,
    offset: Annotated[float | None, Field(description="DC offset in volts")] = None,
    load: Annotated[Literal["1meg", "50"] | None, Field(description="Expected load impedance")] = None,
    duty_cycle: Annotated[float | None, Field(description="square: duty cycle % (20-80)")] = None,
    symmetry: Annotated[float | None, Field(description="ramp: symmetry % (0-100)")] = None,
    pulse_width: Annotated[float | None, Field(description="pulse: width in seconds")] = None,
    output: Annotated[bool | None, Field(description="set: also switch output on/off")] = None,
) -> dict[str, Any]:
    """Control the scope's built-in waveform generator (front-panel 'Gen Out' BNC)."""
    scope = SESSION.require()
    with SESSION.lock:
        if operation == "get":
            return _with_errors(_r(scope.get_wavegen()))
        if operation in ("on", "off"):
            output = operation == "on"
        res = scope.set_wavegen(function, frequency, amplitude, offset, output, load,
                                duty_cycle, symmetry, pulse_width)
        return _with_errors(_r(res))


# --------------------------------------------------------------------------
# scope_scpi
# --------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Raw SCPI", "destructiveHint": True})
def scope_scpi(
    command: Annotated[str, Field(description="SCPI command, e.g. ':MEASure:VPP? CHANnel1' or ':CHAN1:SCAL 0.5'")],
    mode: Annotated[Literal["auto", "write", "query", "binary"], Field(
        description="auto: query if the header ends in '?', else write | binary: IEEE-488.2 block query")] = "auto",
    file_name: Annotated[str | None, Field(description="binary: save the block to this file")] = None,
) -> dict[str, Any]:
    """Send a raw SCPI command (escape hatch for anything the other tools don't cover)."""
    scope = SESSION.require()
    header = command.strip().split(None, 1)[0] if command.strip() else ""
    is_query = canon_header(header).endswith("?") if header else False
    if mode == "auto":
        mode = "query" if is_query else "write"
    with SESSION.lock:
        res: dict[str, Any] = {"command": command, "mode": mode}
        if mode == "write":
            scope.write(command)
        elif mode == "query":
            res["response"] = scope.query(command)
        else:
            data = scope.io.query_binary(command)
            res["bytes"] = len(data)
            res["head_hex"] = data[:32].hex()
            if file_name:
                path = _safe_name(file_name, "block", Path(file_name).suffix or ".bin")
                path.write_bytes(data)
                res["path"] = str(path)
        return _with_errors(res)


# --------------------------------------------------------------------------
# scope_help
# --------------------------------------------------------------------------


@mcp.tool(annotations={"title": "Help", "readOnlyHint": True})
def scope_help(
    operation: Annotated[Literal["quickstart", "tool_help", "hardware_guide", "faq", "discover"], Field()]
    = "quickstart",
    tool: Annotated[str | None, Field(description="tool_help: tool name, e.g. 'scope_capture'")] = None,
) -> dict[str, Any] | str:
    """Usage guidance for this server and the MSO-X 2014A."""
    if operation == "quickstart":
        return QUICKSTART
    if operation == "hardware_guide":
        return HARDWARE_GUIDE
    if operation == "faq":
        return FAQ
    if operation == "tool_help":
        if tool and tool in TOOL_HELP:
            return TOOL_HELP[tool]
        return {"tools": {k: v.splitlines()[0] for k, v in TOOL_HELP.items()}}
    # discover
    return {"server": "msox2014a-mcp", "version": __version__,
            "tools": list(TOOL_HELP), "connected": SESSION.resource,
            "capture_dir": str(SESSION.capture_dir)}


# --------------------------------------------------------------------------
# resources & prompts
# --------------------------------------------------------------------------


@mcp.resource("msox://status", mime_type="application/json", description="Connection and run state")
def status_resource() -> str:
    if SESSION.scope is None:
        return json.dumps({"connected": False})
    with SESSION.lock:
        return json.dumps(_r({"connected": True, "resource": SESSION.resource, **SESSION.scope.status()}))


@mcp.resource("msox://capture/last", mime_type="application/json", description="Summary of the last capture")
def last_capture_resource() -> str:
    if SESSION.last_capture is None:
        return json.dumps({"capture": None})
    return json.dumps(_capture_summary(SESSION.last_capture), default=str)


@mcp.prompt(description="Characterise an unknown signal on a channel")
def characterize_signal(channel: str = "1") -> str:
    return (
        f"Characterise the signal on channel {channel} of the MSO-X 2014A.\n"
        "1. scope_device(operation='status') - connect first if needed.\n"
        "2. scope_device(operation='autoscale').\n"
        f"3. scope_capture(operation='single', channels='{channel}', points=10000).\n"
        f"4. scope_measure(operation='all', channel='{channel}') and "
        f"scope_measure(operation='fft', channel='{channel}').\n"
        "5. scope_capture(operation='screenshot').\n"
        "Report the waveform shape, amplitude, DC level, frequency, duty cycle, edge times, "
        "dominant harmonics/THD, and anything anomalous (clipping, noise, ringing)."
    )


@mcp.prompt(description="Measure a circuit's response using the built-in WaveGen")
def wavegen_loopback(frequency_hz: float = 1000.0, input_channel: str = "1", output_channel: str = "2") -> str:
    return (
        f"Drive the circuit from WaveGen at {frequency_hz} Hz and compare input (CH{input_channel}) with "
        f"output (CH{output_channel}).\n"
        f"1. scope_wavegen(operation='set', function='sine', frequency={frequency_hz}, amplitude=1, output=true).\n"
        f"2. scope_trigger(operation='set', source='wgen', level=0, sweep='auto').\n"
        "3. scope_device(operation='autoscale') may retrigger elsewhere - re-apply the trigger after it.\n"
        f"4. scope_capture(operation='single', channels='{input_channel},{output_channel}', points=10000).\n"
        f"5. scope_measure(operation='all') and scope_measure(operation='phase', channel='{input_channel}', "
        f"channel2='{output_channel}').\n"
        "Report gain (Vpp out / Vpp in, also in dB) and phase shift."
    )
