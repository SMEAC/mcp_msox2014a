"""Static help content served by the scope_help tool."""

QUICKSTART = """\
MSO-X 2014A MCP - quickstart

1. Connect
   scope_device(operation='list')                      # find instruments
   scope_device(operation='connect')                   # auto-detect, or:
   scope_device(operation='connect', resource='USB0::0x0957::0x1798::MY12345678::INSTR')
   scope_device(operation='connect', resource='SIM')   # simulator, no hardware

2. Get a signal on screen
   scope_device(operation='autoscale')
   - or configure manually -
   scope_configure(operation='channel', channel=1, display=True, scale=0.5, offset=0, coupling='DC')
   scope_configure(operation='timebase', time_scale=200e-6)
   scope_trigger(operation='set', source=1, level=0.0, slope='rising', sweep='auto')

3. Capture and analyse
   scope_capture(operation='single', channels='1,2', points=10000)
   scope_measure(operation='all')                      # host-side measurements
   scope_measure(operation='scope', channel=1)         # scope's own :MEASure engine
   scope_measure(operation='fft', channel=1)
   scope_measure(operation='phase', channel=1, channel2=2)
   scope_capture(operation='preview')                  # decimated arrays for plotting
   scope_capture(operation='export_csv')
   scope_capture(operation='screenshot')

4. Digital (MSO) channels
   scope_configure(operation='digital', display=True, threshold='CMOS')
   scope_capture(operation='single', channels='1', digital=True)

5. WaveGen (if licensed)
   scope_wavegen(operation='set', function='square', frequency=10e3, amplitude=3.3, offset=1.65, output=True)

Note: 'single' uses :DIGitize, which leaves the scope STOPPED. Use scope_capture(operation='run')
to return to live display. 'fetch' downloads without a new acquisition.
"""

HARDWARE_GUIDE = """\
Agilent / Keysight MSO-X 2014A (InfiniiVision 2000 X-Series)
- 100 MHz, 4 analog channels, 8 digital channels (D0-D7), 2 GSa/s (1 GSa/s all channels)
- 100 kpts memory; 1 MOhm inputs only (no 50 Ohm); 20 MHz BW-limit
- Optional DSOX2WAVEGEN 20 MHz function generator (Gen Out BNC on the front panel)
- Serial decode/trigger options (DSOX2COMP, DSOX2EMBD, DSOX2AUTO) - use scope_scpi for :SBUS

Connecting
- USB: use the rear USB *device* port (square type-B). It enumerates as USBTMC with
  vendor 0x0957. Resource looks like USB0::0x0957::0x1798::MY########::INSTR.
- LAN: requires the DSOXLAN module. Resource: TCPIP0::<ip>::inst0::INSTR.

VISA backend (env MSOX_VISA_LIBRARY)
- Recommended on Windows: Keysight IO Libraries Suite (provides the USBTMC driver and VISA).
  NI-VISA also works. Leave MSOX_VISA_LIBRARY unset to use it.
- Pure Python: MSOX_VISA_LIBRARY=@py uses pyvisa-py. For USB it needs libusb
  (on Windows install a WinUSB/libusb driver for the scope with Zadig; this replaces the
  Keysight driver for that device). LAN works out of the box with @py.

Probes
- Set probe_attenuation to match the probe (10 for standard 10:1 passive probes) so
  volts are reported correctly.
"""

FAQ = """\
Q: A capture times out with "No trigger".
A: Trigger sweep is NORMAL and the trigger never fired. Check source/level
   (scope_trigger(operation='get')), set sweep='auto', or run autoscale.

Q: Measurements return null / None.
A: The scope reports 9.9E+37 when a measurement can't be made - e.g. fewer than two edges
   on screen for frequency, or the signal is clipped. Adjust the timebase / V/div.

Q: A capture reports 'Signal clipped'.
A: The trace goes off-screen vertically; data at the rails is not valid. Increase V/div
   or change offset.

Q: Host-side vs scope-side measurements?
A: scope_measure(operation='scope') uses the instrument's measurement engine on its full
   record. 'all'/'fresh' compute from the downloaded points; more points = better timing
   resolution. Both are useful; the scope's values are what the front panel shows.

Q: How many points can I get?
A: points_mode='normal' returns up to the screen record (about 62.5k). points_mode='raw'
   with the scope stopped (after 'single') returns the full acquisition memory (~100k).

Q: Where do files go?
A: MSOX_MCP_CAPTURE_DIR, default ~/msox2014a_captures.

Q: Can I send arbitrary commands?
A: scope_scpi(command=':ACQuire:TYPE?'). Errors from the scope are appended automatically.
"""

TOOL_HELP = {
    "scope_device": "Discovery, connection and global actions.\n"
                    "operations: list, connect, disconnect, status, identify, options, reset, clear, "
                    "autoscale, errors",
    "scope_configure": "Analog channel, timebase, acquisition and digital-channel configuration.\n"
                       "operations: channel, timebase, acquire, digital, get, save_setup, recall_setup",
    "scope_trigger": "Edge trigger setup and control.\noperations: set, get, force, arm, status",
    "scope_capture": "Acquire/download waveforms and export them.\n"
                     "operations: single, fetch, preview, export_csv, export_summary, last, screenshot, "
                     "run, stop",
    "scope_measure": "Measurements and spectrum analysis.\noperations: all, fresh, scope, fft, phase, list",
    "scope_wavegen": "Built-in waveform generator (DSOX2WAVEGEN).\noperations: get, set, on, off",
    "scope_scpi": "Raw SCPI passthrough.\nmodes: auto, write, query, binary",
    "scope_help": "This help.\noperations: quickstart, tool_help, hardware_guide, faq, discover",
}
