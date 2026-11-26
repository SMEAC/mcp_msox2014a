# MSO-X 2024A MCP server

An [MCP](https://modelcontextprotocol.io) server that lets Claude (or any MCP client) control a
**Keysight InfiniiVision MSO-X 2024A** oscilloscope via SCPI over VISA. It should also work with
the other InfiniiVision 2000 X-Series models (DSO-X/MSO-X 20xxA).

## Tools

| Tool | What it does |
|---|---|
| `list_instruments` | Lists VISA instruments and their `*IDN?` |
| `identify` | Model, serial, firmware |
| `reset`, `autoscale` | `*RST` / Autoscale |
| `acquisition` | `run`, `stop`, `single` |
| `get_status` | Run state + all channel / timebase / trigger settings |
| `configure_channel` | Display, V/div, offset, AC/DC, probe ratio, 20 MHz BW limit |
| `configure_timebase` | s/div and position |
| `configure_trigger` | Edge trigger: source, level, slope, AUTO/NORMAL sweep |
| `measure` | Frequency, period, Vpp, Vrms, rise/fall time, duty cycle, … |
| `measure_phase` | Phase (deg) and delay of one channel vs. a reference; positive = leads. `samples>1` averages live readings; `delay_edge` picks rising/falling edges |
| `configure_acquisition` | normal / average (with count) / high_resolution / peak |
| `show_measurements` | Put up to 4 measurements (incl. phase/delay) on the scope screen |
| `read_displayed_measurements` | Read the values currently shown on screen |
| `configure_wavegen` | Built-in waveform generator (WAVEGEN licence): sine/square/ramp/pulse/DC/noise, frequency, amplitude, offset, duty/symmetry/width, High-Z or 50 Ω load, output on/off, AM/FM/FSK modulation |
| `get_waveform` | Statistics + a short preview of the waveform; optional full CSV export |
| `screenshot` | Screen as PNG image |
| `scpi_write`, `scpi_query` | Raw SCPI, only when `MSOX_ALLOW_RAW_SCPI=1` |

Every settings tool reads the error queue afterwards and reports `instrument_errors` if the scope
rejected something.

### WaveGen limits (measured on a DSO-X 2014A)

| Setting | Range |
|---|---|
| Sine | 0.1 Hz – 20 MHz (≈ 75 % amplitude at 20 MHz) |
| Square / pulse | up to 10 MHz; square duty cycle 20–80 % |
| Ramp | up to 200 kHz, symmetry 0–100 % |
| Amplitude | High-Z load: 20 mVpp – 5 Vpp; 50 Ω load: 10 mVpp – 2.5 Vpp (open-circuit = 2× setting) |

Out-of-range values are refused by the server before anything is sent. Switching the load
setting keeps the physical output and rescales the amplitude reading. AM depth: at 50 % the
envelope swings between 25 % and 75 % of the set amplitude.

## Setup

1. **VISA driver** (for USB on Windows): install the free *Keysight IO Libraries Suite*.
   Connect the scope with the USB cable on the **rear** "Device" port.
   For LAN (needs the DSOX2LAN module), the pure-Python backend works without any driver:
   set `MSOX_VISA_LIBRARY=@py`.
2. Install dependencies: `uv sync`
3. Check the connection: `uv run python -c "from msox2024a_mcp.transport import list_resources; print(list_resources())"`

## Configuration

| Variable | Meaning |
|---|---|
| `MSOX_RESOURCE` | VISA address, e.g. `USB0::0x2A8D::0x1797::MY12345678::INSTR` or `TCPIP0::192.168.1.50::inst0::INSTR`. Empty = auto-detect. `SIM` = built-in simulator. |
| `MSOX_VISA_LIBRARY` | PyVISA backend, e.g. `@py`. Default: system VISA. |
| `MSOX_TIMEOUT_MS` | I/O timeout (default 15000) |
| `MSOX_ALLOW_RAW_SCPI` | `1` to expose raw SCPI tools |

## Use with Claude Code

`.mcp.json` in this folder registers two servers: `msox2024a` (real hardware, auto-detect) and
`msox2024a-sim` (simulator). Restart Claude Code in this folder and approve them, then ask e.g.
*"Autoscale the scope and measure frequency and Vpp on channel 1."*

The config launches the server with `python -m msox2024a_mcp.server` rather than the
`msox2024a-mcp` script, because Windows Application Control policies can block the
generated `.exe` launcher (same reason tests are run with `python -m pytest`).

For Claude Desktop, add the same entry to `claude_desktop_config.json`, using the absolute path
to this folder in `--directory`.

## Development

```
uv run python -m pytest  # tests run against the simulator, no hardware needed
uv run mcp dev src/msox2024a_mcp/server.py   # MCP Inspector
```

Reference: *Keysight InfiniiVision 2000 X-Series Oscilloscopes Programmer's Guide*.
