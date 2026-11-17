"""High-level driver for the Agilent/Keysight MSO-X 2014A (InfiniiVision 2000 X).

Instrument summary
------------------
* 4 analog channels, 100 MHz, up to 2 GSa/s (1 GSa/s with all channels on)
* 8 digital channels (D0-D7, read together as ``POD1``)
* 100 kpts acquisition memory (standard)
* Optional built-in 20 MHz WaveGen (DSOX2WAVEGEN licence)
* USB device port (USBTMC) as standard; LAN via the DSOXLAN module

The SCPI used here follows the *InfiniiVision 2000 X-Series Oscilloscopes
Programmer's Guide*. Long-form mnemonics are used throughout.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

import numpy as np

from .scpi import (
    ANALOG_CHANNELS,
    DIGITAL_BITS,
    fmt_bool,
    fmt_float,
    friendly_source,
    parse_bool,
    parse_float,
    parse_str,
    source_name,
)
from .transport import Transport

# --------------------------------------------------------------------------
# Data containers
# --------------------------------------------------------------------------


@dataclass
class Preamble:
    format: int          # 0 BYTE, 1 WORD, 4 ASCii
    type: int            # 0 NORMal, 1 PEAK, 2 AVERage, 3 HRESolution
    points: int
    count: int
    xincrement: float
    xorigin: float
    xreference: float
    yincrement: float
    yorigin: float
    yreference: float

    @classmethod
    def parse(cls, resp: str) -> "Preamble":
        p = [x.strip() for x in resp.split(",")]
        if len(p) < 10:
            raise ValueError(f"Bad preamble: {resp!r}")
        return cls(int(float(p[0])), int(float(p[1])), int(float(p[2])), int(float(p[3])),
                   float(p[4]), float(p[5]), float(p[6]), float(p[7]), float(p[8]), float(p[9]))

    def times(self) -> np.ndarray:
        idx = np.arange(self.points, dtype=float)
        return (idx - self.xreference) * self.xincrement + self.xorigin

    @property
    def sample_rate(self) -> float:
        return 1.0 / self.xincrement if self.xincrement else 0.0

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class Trace:
    """One analog channel or the digital pod from a capture."""

    source: str                 # friendly name: CH1..CH4, POD1
    t: np.ndarray
    y: np.ndarray               # volts for analog, uint8 bitfield for POD1
    preamble: Preamble
    digital: bool = False

    def bit(self, n: int) -> np.ndarray:
        if not self.digital:
            raise ValueError("bit() only valid on digital traces")
        return ((self.y >> n) & 1).astype(np.uint8)


@dataclass
class Capture:
    traces: dict[str, Trace]
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    settings: dict[str, Any] = field(default_factory=dict)

    def get(self, source: str | int) -> Trace:
        key = friendly_source(source_name(source))
        if key.startswith("D") and key[1:].isdigit():
            key = "POD1"
        if key not in self.traces:
            raise KeyError(f"{key} not in capture (have {list(self.traces)})")
        return self.traces[key]


# --------------------------------------------------------------------------
# Lookup tables
# --------------------------------------------------------------------------

#: friendly name -> :MEASure query mnemonic (scope-side measurements)
SCOPE_MEASUREMENTS = {
    "vpp": "VPP",
    "vmax": "VMAX",
    "vmin": "VMIN",
    "vtop": "VTOP",
    "vbase": "VBASe",
    "vamplitude": "VAMPlitude",
    "vavg": "VAVerage",
    "vrms": "VRMS",
    "frequency": "FREQuency",
    "period": "PERiod",
    "duty": "DUTYcycle",
    "nduty": "NDUTy",
    "pwidth": "PWIDth",
    "nwidth": "NWIDth",
    "rise_time": "RISetime",
    "fall_time": "FALLtime",
    "overshoot": "OVERshoot",
    "preshoot": "PREShoot",
    "counter": "COUNter",
    # two-source
    "phase": "PHASe",
    "delay": "DELay",
}
TWO_SOURCE_MEASUREMENTS = {"phase", "delay"}

COUPLINGS = {"AC", "DC"}
SLOPES = {"positive": "POSitive", "negative": "NEGative", "either": "EITHer", "alternate": "ALTernate",
          "rising": "POSitive", "falling": "NEGative", "pos": "POSitive", "neg": "NEGative"}
SWEEPS = {"auto": "AUTO", "normal": "NORMal"}
TRIG_COUPLINGS = {"ac": "AC", "dc": "DC", "lfreject": "LFReject"}
TIME_MODES = {"main": "MAIN", "window": "WINDow", "xy": "XY", "roll": "ROLL"}
TIME_REFS = {"left": "LEFT", "center": "CENTer", "right": "RIGHt"}
ACQ_TYPES = {"normal": "NORMal", "average": "AVERage", "hresolution": "HRESolution",
             "high_resolution": "HRESolution", "peak": "PEAK"}
POINTS_MODES = {"normal": "NORMal", "maximum": "MAXimum", "raw": "RAW"}
WGEN_FUNCS = {"sine": "SINusoid", "sinusoid": "SINusoid", "square": "SQUare", "ramp": "RAMP",
              "pulse": "PULSe", "noise": "NOISe", "dc": "DC"}
WGEN_LOADS = {"1meg": "ONEMeg", "onemeg": "ONEMeg", "high_z": "ONEMeg", "50": "FIFTy", "fifty": "FIFTy"}
POD_THRESHOLDS = {"ttl": "TTL", "cmos": "CMOS", "ecl": "ECL"}


def _lookup(table: dict[str, str], value: str, what: str) -> str:
    key = str(value).strip().lower()
    if key in table:
        return table[key]
    for v in table.values():
        if v.upper() == key.upper():
            return v
    raise ValueError(f"Invalid {what} '{value}'. Choose from: {sorted(set(table))}")


def _channel_num(ch: int | str) -> int:
    name = source_name(ch)
    if not name.startswith("CHANnel"):
        raise ValueError(f"'{ch}' is not an analog channel (1-4)")
    return int(name[-1])


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------


class MSOX2014A:
    """Driver for the MSO-X 2014A. All methods are blocking."""

    def __init__(self, transport: Transport):
        self.io = transport
        self._idn: dict[str, str] | None = None
        self._options: list[str] | None = None

    # ---- basic I/O -------------------------------------------------------

    def write(self, cmd: str) -> None:
        self.io.write(cmd)

    def query(self, cmd: str) -> str:
        return self.io.query(cmd)

    def close(self) -> None:
        self.io.close()

    def opc(self) -> None:
        self.io.query("*OPC?")

    # ---- identity / status ----------------------------------------------

    def identify(self) -> dict[str, str]:
        if self._idn is None:
            parts = [p.strip() for p in self.query("*IDN?").split(",")] + ["", "", "", ""]
            self._idn = {"manufacturer": parts[0], "model": parts[1], "serial": parts[2], "firmware": parts[3]}
        return self._idn

    def options(self) -> list[str]:
        if self._options is None:
            resp = self.query("*OPT?")
            self._options = [o.strip() for o in resp.split(",") if o.strip() and o.strip() != "0"]
        return self._options

    def has_option(self, name: str) -> bool:
        return name.upper() in (o.upper() for o in self.options())

    def _require_option(self, name: str, licence: str, feature: str) -> None:
        # Unlicensed subsystems don't answer queries at all (VISA timeout), so check first.
        if not self.has_option(name):
            raise RuntimeError(
                f"{feature} is not licensed on this scope (*OPT? lacks '{name}'; licence {licence}). "
                f"Installed options: {', '.join(self.options()) or 'none'}"
            )

    def errors(self, max_errors: int = 50) -> list[str]:
        """Drain the error queue."""
        out = []
        for _ in range(max_errors):
            resp = self.query(":SYSTem:ERRor?")
            code = resp.split(",", 1)[0].strip()
            if code in ("+0", "0", "-0"):
                break
            out.append(resp)
        return out

    def is_running(self) -> bool:
        return bool(int(float(self.query(":OPERegister:CONDition?"))) & 8)

    def triggered_since_last_check(self) -> bool:
        return parse_bool(self.query(":TER?"))

    def status(self) -> dict[str, Any]:
        return {
            "identity": self.identify(),
            "running": self.is_running(),
            "timebase": self.get_timebase(),
            "trigger": self.get_trigger(),
            "acquire": self.get_acquire(),
            "channels_on": [f"CH{n}" for n in ANALOG_CHANNELS
                            if parse_bool(self.query(f":CHANnel{n}:DISPlay?"))],
        }

    # ---- run control -----------------------------------------------------

    def reset(self) -> None:
        self.write("*RST")
        self.opc()

    def clear_status(self) -> None:
        self.write("*CLS")

    def autoscale(self) -> None:
        self.write(":AUToscale")
        self.opc()

    def run(self) -> None:
        self.write(":RUN")

    def stop(self) -> None:
        self.write(":STOP")

    def single(self) -> None:
        self.write(":SINGle")

    def force_trigger(self) -> None:
        self.write(":TRIGger:FORCe")

    # ---- channels --------------------------------------------------------

    def set_channel(
        self,
        channel: int | str,
        display: bool | None = None,
        scale: float | None = None,
        offset: float | None = None,
        coupling: str | None = None,
        probe: float | None = None,
        bw_limit: bool | None = None,
        invert: bool | None = None,
        label: str | None = None,
        range_v: float | None = None,
    ) -> dict[str, Any]:
        n = _channel_num(channel)
        p = f":CHANnel{n}"
        if probe is not None:  # probe first: it rescales volts/div
            self.write(f"{p}:PROBe {fmt_float(probe)}")
        if display is not None:
            self.write(f"{p}:DISPlay {fmt_bool(display)}")
        if coupling is not None:
            c = coupling.upper()
            if c not in COUPLINGS:
                raise ValueError("coupling must be AC or DC (the 2000 X has 1 MOhm inputs only)")
            self.write(f"{p}:COUPling {c}")
        if range_v is not None:
            self.write(f"{p}:RANGe {fmt_float(range_v)}")
        if scale is not None:
            self.write(f"{p}:SCALe {fmt_float(scale)}")
        if offset is not None:
            self.write(f"{p}:OFFSet {fmt_float(offset)}")
        if bw_limit is not None:
            self.write(f"{p}:BWLimit {fmt_bool(bw_limit)}")
        if invert is not None:
            self.write(f"{p}:INVert {fmt_bool(invert)}")
        if label is not None:
            self.write(f'{p}:LABel "{label[:10]}"')
        return self.get_channel(n)

    def get_channel(self, channel: int | str) -> dict[str, Any]:
        n = _channel_num(channel)
        p = f":CHANnel{n}"
        return {
            "channel": f"CH{n}",
            "display": parse_bool(self.query(f"{p}:DISPlay?")),
            "scale_v_per_div": parse_float(self.query(f"{p}:SCALe?")),
            "offset_v": parse_float(self.query(f"{p}:OFFSet?")),
            "range_v": parse_float(self.query(f"{p}:RANGe?")),
            "coupling": self.query(f"{p}:COUPling?"),
            "probe_attenuation": parse_float(self.query(f"{p}:PROBe?")),
            "bw_limit": parse_bool(self.query(f"{p}:BWLimit?")),
            "invert": parse_bool(self.query(f"{p}:INVert?")),
            "label": parse_str(self.query(f"{p}:LABel?")),
        }

    # ---- timebase --------------------------------------------------------

    def set_timebase(self, scale: float | None = None, position: float | None = None,
                     mode: str | None = None, reference: str | None = None) -> dict[str, Any]:
        if mode is not None:
            self.write(f":TIMebase:MODE {_lookup(TIME_MODES, mode, 'timebase mode')}")
        if scale is not None:
            self.write(f":TIMebase:SCALe {fmt_float(scale)}")
        if position is not None:
            self.write(f":TIMebase:POSition {fmt_float(position)}")
        if reference is not None:
            self.write(f":TIMebase:REFerence {_lookup(TIME_REFS, reference, 'time reference')}")
        return self.get_timebase()

    def get_timebase(self) -> dict[str, Any]:
        return {
            "scale_s_per_div": parse_float(self.query(":TIMebase:SCALe?")),
            "range_s": parse_float(self.query(":TIMebase:RANGe?")),
            "position_s": parse_float(self.query(":TIMebase:POSition?")),
            "mode": self.query(":TIMebase:MODE?"),
            "reference": self.query(":TIMebase:REFerence?"),
        }

    # ---- acquisition -----------------------------------------------------

    def set_acquire(self, acq_type: str | None = None, average_count: int | None = None) -> dict[str, Any]:
        if acq_type is not None:
            self.write(f":ACQuire:TYPE {_lookup(ACQ_TYPES, acq_type, 'acquisition type')}")
        if average_count is not None:
            if not 2 <= int(average_count) <= 65536:
                raise ValueError("average_count must be 2..65536")
            self.write(f":ACQuire:COUNt {int(average_count)}")
        return self.get_acquire()

    def get_acquire(self) -> dict[str, Any]:
        return {
            "type": self.query(":ACQuire:TYPE?"),
            "average_count": int(float(self.query(":ACQuire:COUNt?"))),
            "sample_rate_sa_s": parse_float(self.query(":ACQuire:SRATe?")),
        }

    # ---- trigger ---------------------------------------------------------

    def set_edge_trigger(
        self,
        source: str | int | None = None,
        level: float | None = None,
        slope: str | None = None,
        sweep: str | None = None,
        coupling: str | None = None,
        holdoff: float | None = None,
        hf_reject: bool | None = None,
        noise_reject: bool | None = None,
    ) -> dict[str, Any]:
        self.write(":TRIGger:MODE EDGE")
        if source is not None:
            src = source_name(source)
            if src in ("POD1", "FUNCtion"):
                raise ValueError("Edge trigger source must be CH1-4, D0-D7, EXT, LINE or WGEN")
            self.write(f":TRIGger:EDGE:SOURce {src}")
        if level is not None:
            self.write(f":TRIGger:EDGE:LEVel {fmt_float(level)}")
        if slope is not None:
            self.write(f":TRIGger:EDGE:SLOPe {_lookup(SLOPES, slope, 'slope')}")
        if sweep is not None:
            self.write(f":TRIGger:SWEep {_lookup(SWEEPS, sweep, 'sweep')}")
        if coupling is not None:
            self.write(f":TRIGger:EDGE:COUPling {_lookup(TRIG_COUPLINGS, coupling, 'trigger coupling')}")
        if holdoff is not None:
            self.write(f":TRIGger:HOLDoff {fmt_float(holdoff)}")
        if hf_reject is not None:
            self.write(f":TRIGger:HFReject {fmt_bool(hf_reject)}")
        if noise_reject is not None:
            self.write(f":TRIGger:NREJect {fmt_bool(noise_reject)}")
        return self.get_trigger()

    def get_trigger(self) -> dict[str, Any]:
        return {
            "mode": self.query(":TRIGger:MODE?"),
            "source": friendly_source(self.query(":TRIGger:EDGE:SOURce?")),
            "level_v": parse_float(self.query(":TRIGger:EDGE:LEVel?")),
            "slope": self.query(":TRIGger:EDGE:SLOPe?"),
            "sweep": self.query(":TRIGger:SWEep?"),
            "coupling": self.query(":TRIGger:EDGE:COUPling?"),
            "holdoff_s": parse_float(self.query(":TRIGger:HOLDoff?")),
            "hf_reject": parse_bool(self.query(":TRIGger:HFReject?")),
            "noise_reject": parse_bool(self.query(":TRIGger:NREJect?")),
        }

    # ---- digital channels (MSO) -----------------------------------------

    def set_digital(self, bit: int | None = None, display: bool | None = None,
                    label: str | None = None, threshold: float | str | None = None) -> dict[str, Any]:
        self._require_option("MSO", "DSOX2MSO", "Digital channels")
        if threshold is not None:
            if isinstance(threshold, str) and threshold.lower() in POD_THRESHOLDS:
                thr = POD_THRESHOLDS[threshold.lower()]
            else:
                thr = fmt_float(float(threshold))
            self.write(f":POD1:THReshold {thr}")
        bits: Iterable[int] = DIGITAL_BITS if bit is None else (int(bit),)
        for b in bits:
            if b not in DIGITAL_BITS:
                raise ValueError("digital bit must be 0-7")
            if display is not None:
                self.write(f":DIGital{b}:DISPlay {fmt_bool(display)}")
            if label is not None and bit is not None:
                self.write(f':DIGital{b}:LABel "{label[:10]}"')
        return self.get_digital()

    def get_digital(self) -> dict[str, Any]:
        self._require_option("MSO", "DSOX2MSO", "Digital channels")
        return {
            "threshold_v": parse_float(self.query(":POD1:THReshold?")),
            "bits": [
                {"bit": f"D{b}",
                 "display": parse_bool(self.query(f":DIGital{b}:DISPlay?")),
                 "label": parse_str(self.query(f":DIGital{b}:LABel?"))}
                for b in DIGITAL_BITS
            ],
        }

    # ---- WaveGen (DSOX2WAVEGEN option) ----------------------------------

    def set_wavegen(
        self,
        function: str | None = None,
        frequency: float | None = None,
        amplitude: float | None = None,
        offset: float | None = None,
        output: bool | None = None,
        load: str | None = None,
        duty_cycle: float | None = None,
        symmetry: float | None = None,
        pulse_width: float | None = None,
    ) -> dict[str, Any]:
        self._require_option("WAVEGEN", "DSOX2WAVEGEN", "WaveGen")
        if function is not None:
            self.write(f":WGEN:FUNCtion {_lookup(WGEN_FUNCS, function, 'wavegen function')}")
        if frequency is not None:
            self.write(f":WGEN:FREQuency {fmt_float(frequency)}")
        if amplitude is not None:
            self.write(f":WGEN:VOLTage {fmt_float(amplitude)}")
        if offset is not None:
            self.write(f":WGEN:VOLTage:OFFSet {fmt_float(offset)}")
        if load is not None:
            self.write(f":WGEN:OUTPut:LOAD {_lookup(WGEN_LOADS, load, 'wavegen load')}")
        if duty_cycle is not None:
            self.write(f":WGEN:FUNCtion:SQUare:DCYCle {fmt_float(duty_cycle)}")
        if symmetry is not None:
            self.write(f":WGEN:FUNCtion:RAMP:SYMMetry {fmt_float(symmetry)}")
        if pulse_width is not None:
            self.write(f":WGEN:FUNCtion:PULSe:WIDTh {fmt_float(pulse_width)}")
        if output is not None:
            self.write(f":WGEN:OUTPut {fmt_bool(output)}")
        return self.get_wavegen()

    def get_wavegen(self) -> dict[str, Any]:
        self._require_option("WAVEGEN", "DSOX2WAVEGEN", "WaveGen")
        return {
            "function": self.query(":WGEN:FUNCtion?"),
            "frequency_hz": parse_float(self.query(":WGEN:FREQuency?")),
            "amplitude_vpp": parse_float(self.query(":WGEN:VOLTage?")),
            "offset_v": parse_float(self.query(":WGEN:VOLTage:OFFSet?")),
            "output": parse_bool(self.query(":WGEN:OUTPut?")),
            "load": self.query(":WGEN:OUTPut:LOAD?"),
            "square_duty_percent": parse_float(self.query(":WGEN:FUNCtion:SQUare:DCYCle?")),
            "ramp_symmetry_percent": parse_float(self.query(":WGEN:FUNCtion:RAMP:SYMMetry?")),
            "pulse_width_s": parse_float(self.query(":WGEN:FUNCtion:PULSe:WIDTh?")),
        }

    # ---- scope-side measurements ----------------------------------------

    def measure(self, item: str, source: str | int = 1, source2: str | int | None = None) -> float | None:
        """Run one :MEASure query. Returns None if the scope reports 9.9E+37."""
        key = item.lower()
        if key not in SCOPE_MEASUREMENTS:
            raise ValueError(f"Unknown measurement '{item}'. Choose from {sorted(SCOPE_MEASUREMENTS)}")
        src = source_name(source)
        if key in TWO_SOURCE_MEASUREMENTS:
            src2 = source_name(source2 if source2 is not None else 2)
            self.write(f":MEASure:SOURce {src},{src2}")
        else:
            self.write(f":MEASure:SOURce {src}")
        return parse_float(self.query(f":MEASure:{SCOPE_MEASUREMENTS[key]}?"))

    def measure_many(self, items: Iterable[str], source: str | int = 1,
                     source2: str | int | None = None) -> dict[str, float | None]:
        return {i: self.measure(i, source, source2) for i in items}

    # ---- waveform transfer ----------------------------------------------

    def digitize(self, sources: Iterable[str | int], timeout_s: float = 10.0) -> None:
        """Acquire one triggered record on the given sources (scope stops afterwards).

        Raises TimeoutError if no trigger occurs within ``timeout_s`` (e.g.
        trigger sweep NORMAL and the level is outside the signal).
        """
        names = ",".join(source_name(s) for s in sources)
        old = self.io.timeout_s
        self.io.timeout_s = max(timeout_s, old)
        try:
            self.write(f":DIGitize {names}")
            self.opc()
        except TimeoutError:
            self.io.clear()
            self.write(":STOP")
            raise TimeoutError(
                f"No trigger within {timeout_s:g}s while digitizing {names}. "
                "Check trigger source/level, or use sweep=auto / force a trigger."
            )
        finally:
            self.io.timeout_s = old

    def fetch_waveform(self, source: str | int, points: int | None = 1000,
                       points_mode: str = "normal", fmt: str = "BYTE") -> Trace:
        """Read the waveform currently held for ``source`` (CH1-4 or POD1)."""
        src = source_name(source)
        if src.startswith("DIGital"):
            src = "POD1"
        digital = src == "POD1"
        fmt = "BYTE" if digital else fmt.upper()
        if fmt not in ("BYTE", "WORD"):
            raise ValueError("fmt must be BYTE or WORD")
        self.write(f":WAVeform:SOURce {src}")
        self.write(f":WAVeform:FORMat {fmt}")
        self.write(":WAVeform:UNSigned 1")
        if fmt == "WORD":
            self.write(":WAVeform:BYTeorder LSBFirst")
        mode = _lookup(POINTS_MODES, points_mode, 'points mode')
        self.write(f":WAVeform:POINts:MODE {mode}")
        if points and not digital and mode == "NORMal":
            # Asking for more than the current record holds raises -222 "Data out of
            # range" (and an on-screen banner), so clamp to the acquisition record.
            try:
                avail = int(float(self.query(":ACQuire:POINts?")))
                if avail > 0:
                    points = min(int(points), avail)
            except (ValueError, TimeoutError):
                pass
        if points:
            self.write(f":WAVeform:POINts {int(points)}")
        pre = Preamble.parse(self.query(":WAVeform:PREamble?"))
        raw = self.io.query_binary(":WAVeform:DATA?")
        if fmt == "WORD":
            codes = np.frombuffer(raw, dtype="<u2")
        else:
            codes = np.frombuffer(raw, dtype=np.uint8)
        if len(codes) == 0:
            errs = self.errors()
            raise RuntimeError(
                f"No waveform data available for {friendly_source(src)}"
                + (f" (scope errors: {errs})" if errs else "")
                + ". Is the channel on and has an acquisition been made?"
            )
        n = min(len(codes), pre.points) if pre.points else len(codes)
        codes = codes[:n]
        pre.points = n
        t = pre.times()
        if digital:
            y = codes.copy()
        else:
            y = (codes.astype(float) - pre.yreference) * pre.yincrement + pre.yorigin
        return Trace(source=friendly_source(src), t=t, y=y, preamble=pre, digital=digital)

    def capture(
        self,
        channels: Iterable[str | int] = (1,),
        digital: bool = False,
        points: int | None = 1000,
        points_mode: str = "normal",
        fmt: str = "BYTE",
        acquire: bool = True,
        timeout_s: float = 10.0,
    ) -> Capture:
        """Acquire (optionally) and download one or more channels."""
        chans = [source_name(c) for c in channels]
        for c in chans:
            if not c.startswith("CHANnel"):
                raise ValueError(f"'{c}' is not an analog channel; use digital=True for D0-D7")
        if digital:
            self._require_option("MSO", "DSOX2MSO", "Digital channels")
        srcs = chans + (["POD1"] if digital else [])
        if not srcs:
            raise ValueError("Nothing to capture: give at least one channel or digital=True")
        if acquire:
            self.digitize(srcs, timeout_s=timeout_s)
        traces = {}
        for s in srcs:
            tr = self.fetch_waveform(s, points=points, points_mode=points_mode, fmt=fmt)
            traces[tr.source] = tr
        settings = {
            "timebase": self.get_timebase(),
            "trigger": self.get_trigger(),
            "acquire": self.get_acquire(),
            "channels": {friendly_source(c): self.get_channel(c) for c in chans},
        }
        return Capture(traces=traces, settings=settings)

    # ---- screen / setup --------------------------------------------------

    def screenshot(self, ink_saver: bool = False, color: bool = True) -> bytes:
        """Return a PNG of the scope display."""
        self.write(f":HARDcopy:INKSaver {fmt_bool(ink_saver)}")
        old = self.io.timeout_s
        self.io.timeout_s = max(old, 15.0)
        try:
            return self.io.query_binary(f":DISPlay:DATA? PNG,{'COLor' if color else 'GRAYscale'}")
        finally:
            self.io.timeout_s = old

    def save_setup_slot(self, slot: int) -> None:
        if not 0 <= slot <= 9:
            raise ValueError("slot must be 0-9")
        self.write(f"*SAV {slot}")

    def recall_setup_slot(self, slot: int) -> None:
        if not 0 <= slot <= 9:
            raise ValueError("slot must be 0-9")
        self.write(f"*RCL {slot}")
        self.opc()

    def get_setup_blob(self) -> bytes:
        return self.io.query_binary(":SYSTem:SETup?")

    def set_setup_blob(self, blob: bytes) -> None:
        self.io.write_binary(":SYSTem:SETup ", blob)
        self.opc()

    # ---- helpers ---------------------------------------------------------

    def wait_for_trigger(self, timeout_s: float = 5.0, poll_s: float = 0.05) -> bool:
        """Poll :TER? until a trigger is seen or the timeout expires."""
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            if self.triggered_since_last_check():
                return True
            time.sleep(poll_s)
        return False
