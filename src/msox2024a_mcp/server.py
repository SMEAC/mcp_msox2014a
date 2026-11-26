"""MCP server exposing the MSO-X 2024A as tools.

Configuration (environment variables):
  MSOX_RESOURCE        VISA address, e.g. USB0::0x2A8D::0x1797::MY12345678::INSTR
                       or TCPIP0::192.168.1.50::inst0::INSTR. Empty = auto-detect.
                       "SIM" = built-in simulator (no hardware needed).
  MSOX_VISA_LIBRARY    Optional PyVISA backend, e.g. "@py". Default: system VISA.
  MSOX_TIMEOUT_MS      I/O timeout in ms (default 15000).
  MSOX_ALLOW_RAW_SCPI  "1" to expose the scpi_write / scpi_query tools.
"""

from __future__ import annotations

import functools
import os
import threading
from typing import Literal, Required, TypedDict

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import transport
from .scope import MEASUREMENTS, Scope

mcp = MCPServer(
    "msox2024a",
    instructions=(
        "Controls a Keysight InfiniiVision MSO-X 2024A oscilloscope (4 analog channels, 200 MHz). "
        "Typical flow: identify -> autoscale or configure channel/timebase/trigger -> single -> "
        "measure / get_waveform / screenshot. Settings tools change the real instrument. "
        "configure_wavegen drives the built-in waveform generator output (a physical signal)."
    ),
)

_scope: Scope | None = None
_scope_lock = threading.Lock()

Channel = Literal[1, 2, 3, 4]
MeasurementName = Literal[tuple(MEASUREMENTS)]  # type: ignore[valid-type]


def tool(fn):
    """Register fn as a tool, reporting driver/VISA failures to the model as readable errors.

    Without this the SDK hides unexpected exceptions behind "Error executing tool <name>".
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface the cause to the model
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc

    return mcp.tool()(wrapper)


def scope() -> Scope:
    """Connect lazily so the server starts even when the scope is off."""
    global _scope
    with _scope_lock:
        if _scope is None:
            _scope = Scope.from_env()
        return _scope


def _checked(result: dict | None = None) -> dict:
    """Attach any instrument errors raised by the previous commands."""
    out = dict(result or {})
    errs = scope().errors()
    out["ok"] = not errs
    if errs:
        out["instrument_errors"] = errs
    return out


# --- system ---------------------------------------------------------------
@tool
def list_instruments() -> list[dict]:
    """List VISA instruments visible to this PC with their *IDN? strings."""
    return transport.list_resources(os.environ.get("MSOX_VISA_LIBRARY") or None)


@tool
def identify() -> dict:
    """Return manufacturer, model, serial number and firmware of the connected scope."""
    return scope().identify()


@tool
def reset() -> dict:
    """Reset the scope to factory default settings (*RST). Discards the current setup."""
    scope().reset()
    return _checked({"action": "reset"})


@tool
def autoscale() -> dict:
    """Run Autoscale: the scope picks channel scales, timebase and trigger for the signals present."""
    scope().autoscale()
    return _checked({"action": "autoscale"})


# --- acquisition ----------------------------------------------------------
@tool
def acquisition(action: Literal["run", "stop", "single"]) -> dict:
    """Start continuous acquisition, stop it, or arm a single-shot acquisition."""
    s = scope()
    {"run": s.run, "stop": s.stop, "single": s.single}[action]()
    return _checked({"action": action})


@tool
def get_status() -> dict:
    """Return run state plus all channel, timebase and trigger settings."""
    s = scope()
    return {
        "running": s.is_running(),
        "acquisition": s.acquisition_settings(),
        "channels": [s.channel_settings(ch) for ch in (1, 2, 3, 4)],
        "timebase": s.timebase_settings(),
        "trigger": s.trigger_settings(),
        "wavegen": s.wavegen_settings(),
    }


# --- vertical / horizontal / trigger ---------------------------------------
@tool
def configure_channel(
    channel: Channel,
    display: bool | None = None,
    scale_v_per_div: float | None = None,
    offset_v: float | None = None,
    coupling: Literal["AC", "DC"] | None = None,
    probe_ratio: float | None = None,
    bw_limit_20mhz: bool | None = None,
) -> dict:
    """Configure an analog channel. Only the arguments you pass are changed.

    probe_ratio is the attenuation, e.g. 10 for a 10:1 probe.
    """
    s = scope()
    s.configure_channel(channel, display, scale_v_per_div, offset_v, coupling, probe_ratio, bw_limit_20mhz)
    return _checked(s.channel_settings(channel))


@tool
def configure_timebase(scale_s_per_div: float | None = None, position_s: float | None = None) -> dict:
    """Set horizontal scale (seconds/division) and/or trigger position offset (seconds)."""
    s = scope()
    s.set_timebase(scale_s_per_div, position_s)
    return _checked(s.timebase_settings())


@tool
def configure_trigger(
    source: Literal["CHAN1", "CHAN2", "CHAN3", "CHAN4", "EXT", "LINE", "WGEN"] | None = None,
    level_v: float | None = None,
    slope: Literal["rising", "falling", "either", "alternate"] | None = None,
    sweep: Literal["AUTO", "NORMAL"] | None = None,
) -> dict:
    """Configure the edge trigger. AUTO sweep triggers even without a signal; NORMAL waits for a real edge."""
    s = scope()
    s.set_edge_trigger(source, level_v, slope, sweep)
    return _checked(s.trigger_settings())


# --- measurement & data ----------------------------------------------------
@tool
def measure(channel: Channel, measurements: list[MeasurementName]) -> dict:
    """Make automatic measurements on a channel. A value of null means the scope could not measure it
    (e.g. channel off, signal off-screen, or not enough edges)."""
    return scope().measure(channel, list(measurements))


@tool
def measure_phase(
    channel: Channel,
    reference_channel: Channel,
    samples: int = 1,
    delay_edge: Literal["rising", "falling"] | None = None,
) -> dict:
    """Phase (degrees) and delay (seconds) of `channel` relative to `reference_channel`.

    Positive phase/delay means `channel` LEADS the reference; negative means it lags.
    Both use 50 % crossings, so both channels need a clean periodic signal with at least
    one full period on screen. The scope's phase always times RISING edges; `delay_edge`
    picks the edges for delay. For waveforms with a slow edge (sawtooth, ramps) time the
    sharp edge with delay and compute phase = delay / period * 360, since slow-ramp
    crossings are very noise- and threshold-sensitive. With samples > 1 (scope running)
    readings are averaged over successive acquisitions and std/min/max returned.
    """
    return scope().measure_relative(channel, reference_channel, ["phase", "delay"], samples, edge=delay_edge)


@tool
def configure_acquisition(
    mode: Literal["normal", "average", "high_resolution", "peak"],
    average_count: int | None = None,
) -> dict:
    """Set the acquisition mode. 'average' (with average_count, e.g. 16-64) removes random noise
    from repetitive triggered signals and steadies on-screen timing/phase readings."""
    s = scope()
    s.set_acquisition(mode, average_count)
    return _checked(s.acquisition_settings())


@tool
def configure_wavegen(
    function: Literal["sine", "square", "ramp", "pulse", "dc", "noise"] | None = None,
    frequency_hz: float | None = None,
    amplitude_vpp: float | None = None,
    offset_v: float | None = None,
    duty_cycle_pct: float | None = None,
    ramp_symmetry_pct: float | None = None,
    pulse_width_s: float | None = None,
    load: Literal["high_z", "50ohm"] | None = None,
    output: bool | None = None,
    modulation: Literal["off", "am", "fm", "fsk"] | None = None,
    modulation_waveform: Literal["sine", "square", "ramp"] | None = None,
    modulation_frequency_hz: float | None = None,
    am_depth_pct: float | None = None,
    fm_deviation_hz: float | None = None,
    fsk_hop_frequency_hz: float | None = None,
    fsk_rate_hz: float | None = None,
) -> dict:
    """Configure the scope's built-in waveform generator (WaveGen output on the front panel).
    Only the arguments you pass are changed; the output is switched last.

    Frequency limits: sine 0.1 Hz-20 MHz (output drops to ~75 % at 20 MHz), square/pulse
    up to 10 MHz, ramp up to 200 kHz. dc uses offset_v as the level; noise uses amplitude_vpp.
    load: amplitude is the voltage across the load the generator assumes. Use "high_z" (default)
    when driving a scope input or other high-impedance circuit (20 mVpp-5 Vpp); "50ohm" when
    terminated in 50 ohm (10 mVpp-2.5 Vpp; the open-circuit voltage is then twice the setting).
    Switching load keeps the physical output and rescales the amplitude reading.
    duty_cycle_pct (20-80 %) is for square, ramp_symmetry_pct for ramp (% of the period rising),
    pulse_width_s for pulse. Modulation (sine/square/ramp carrier): "am" with am_depth_pct
    (at 50 % the envelope swings 25-75 % of the amplitude), "fm" with fm_deviation_hz,
    both with modulation_frequency_hz and modulation_waveform; "fsk" alternates between the
    carrier and fsk_hop_frequency_hz at fsk_rate_hz. The WaveGen is a physical output:
    only switch it on when the user wants a signal on whatever it is connected to.
    """
    s = scope()
    s.set_wavegen(function, frequency_hz, amplitude_vpp, offset_v, duty_cycle_pct, ramp_symmetry_pct,
                  pulse_width_s, load, output, modulation, modulation_waveform, modulation_frequency_hz,
                  am_depth_pct, fm_deviation_hz, fsk_hop_frequency_hz, fsk_rate_hz)
    return _checked(s.wavegen_settings())


class DisplayedMeasurement(TypedDict, total=False):
    measurement: Required[str]
    channel: Required[Channel]
    reference_channel: Channel
    edge: Literal["rising", "falling"]


@tool
def show_measurements(measurements: list[DisplayedMeasurement]) -> dict:
    """Replace the measurements shown on the scope screen (max 4); they keep updating while running.

    Each item: {"measurement": name, "channel": n} or, for "phase"/"delay",
    {"measurement": "phase", "channel": n, "reference_channel": m}. Names are those of
    `measure` plus "phase" and "delay". A delay item may add "edge": "rising"|"falling".
    The scope keeps updating them while running.
    """
    shown = scope().show_measurements([dict(m) for m in measurements])
    return _checked({"displayed": shown})


@tool
def read_displayed_measurements() -> dict:
    """Current values of the measurements shown on the scope screen."""
    return _checked({"displayed": scope().displayed_measurements()})


@tool
def get_waveform(
    channel: Channel,
    points: int = 1000,
    preview_points: int = 50,
    csv_path: str | None = None,
) -> dict:
    """Read the waveform of a displayed channel and return summary statistics.

    preview_points evenly spaced [time_s, volts] samples are included to show the shape.
    If csv_path is given the full record is written there as CSV. Stop or use single
    first to get the full-resolution record of a stable acquisition.
    """
    s = scope()
    wf = s.get_waveform(channel, points)
    out = {"channel": channel, **wf.stats(), "preview": wf.preview(preview_points)}
    if csv_path:
        out["csv_path"] = wf.save_csv(csv_path)
    return _checked(out)


@tool
def screenshot() -> Image:
    """Capture the scope screen as a PNG image."""
    return Image(data=scope().screenshot(), format="png")


# --- optional raw SCPI ------------------------------------------------------
def scpi_write(command: str) -> dict:
    """Send a raw SCPI command (no response expected). See the InfiniiVision 2000 X Programmer's Guide."""
    scope().write(command)
    return _checked({"command": command})


def scpi_query(command: str) -> dict:
    """Send a raw SCPI query and return the text response."""
    return _checked({"command": command, "response": scope().query(command)})


if os.environ.get("MSOX_ALLOW_RAW_SCPI") == "1":
    tool(scpi_write)
    tool(scpi_query)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
