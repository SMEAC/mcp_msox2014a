"""High-level driver for the MSO-X 2024A (InfiniiVision 2000 X-Series SCPI)."""

from __future__ import annotations

import csv
import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .transport import Transport, VisaTransport, find_scope

# The scope returns 9.9E+37 when a measurement cannot be made.
INVALID_THRESHOLD = 9.0e37

CHANNELS = (1, 2, 3, 4)
PROBE_RATIOS = (0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000)

# name -> (SCPI header, argument template, unit). The query is "<header>? <args>";
# the same "<header> <args>" without "?" installs the measurement on the scope screen.
MEASUREMENTS: dict[str, tuple[str, str, str]] = {
    "frequency": (":MEASure:FREQuency", "{src}", "Hz"),
    "period": (":MEASure:PERiod", "{src}", "s"),
    "vpp": (":MEASure:VPP", "{src}", "V"),
    "vmax": (":MEASure:VMAX", "{src}", "V"),
    "vmin": (":MEASure:VMIN", "{src}", "V"),
    "vamplitude": (":MEASure:VAMPlitude", "{src}", "V"),
    "vtop": (":MEASure:VTOP", "{src}", "V"),
    "vbase": (":MEASure:VBASe", "{src}", "V"),
    "vaverage": (":MEASure:VAVerage", "DISPlay,{src}", "V"),
    "vrms": (":MEASure:VRMS", "DISPlay,DC,{src}", "V"),
    "vrms_ac": (":MEASure:VRMS", "DISPlay,AC,{src}", "V"),
    "rise_time": (":MEASure:RISetime", "{src}", "s"),
    "fall_time": (":MEASure:FALLtime", "{src}", "s"),
    "duty_cycle": (":MEASure:DUTYcycle", "{src}", "%"),
    "positive_width": (":MEASure:PWIDth", "{src}", "s"),
    "negative_width": (":MEASure:NWIDth", "{src}", "s"),
    "overshoot": (":MEASure:OVERshoot", "{src}", "%"),
    "preshoot": (":MEASure:PREShoot", "{src}", "%"),
}

# Two-channel measurements of `src` relative to `ref`, verified on a DSO-X 2014A:
# phase > 0 means src LEADS ref; delay = t(ref edge) - t(src edge), same sign as phase.
RELATIVE_MEASUREMENTS: dict[str, tuple[str, str, str]] = {
    "phase": (":MEASure:PHASe", "{src},{ref}", "deg"),
    "delay": (":MEASure:DELay", "{src},{ref}", "s"),
}

ALL_MEASUREMENTS = {**MEASUREMENTS, **RELATIVE_MEASUREMENTS}
FREQ_MATCH_TOLERANCE = 0.02  # scope frequency readings have ~3 digits; allow 2 %
DELAY_EDGES = {"rising": "+1", "falling": "-1"}  # first rising/falling edge on each channel
ACQ_MODES = {"normal": "NORMal", "average": "AVERage", "high_resolution": "HRESolution", "peak": "PEAK"}
MAX_DISPLAYED_MEASUREMENTS = 4  # the 2000 X-Series shows at most 4; a 5th pushes out the oldest

# Built-in waveform generator (WAVEGEN licence). Limits measured on a DSO-X 2014A;
# the scope clamps anything outside them and reports -222 "Data out of range".
WGEN_FUNCTIONS = {"sine": "SINusoid", "square": "SQUare", "ramp": "RAMP", "pulse": "PULSe", "dc": "DC", "noise": "NOISe"}
WGEN_FREQ_RANGE = {"sine": (0.1, 20e6), "square": (0.1, 10e6), "pulse": (0.1, 10e6), "ramp": (0.1, 200e3)}
# Amplitude is the voltage across the load the generator is told it drives. Into High-Z
# the open-circuit voltage equals the setting; with "50ohm" the open-circuit voltage is 2x.
WGEN_LOADS = {"high_z": "ONEMeg", "50ohm": "FIFTy"}
WGEN_AMPLITUDE_RANGE = {"high_z": (0.02, 5.0), "50ohm": (0.01, 2.5)}
WGEN_MOD_TYPES = {"am": "AM", "fm": "FM", "fsk": "FSK"}
WGEN_MOD_WAVEFORMS = {"sine": "SINusoid", "square": "SQUare", "ramp": "RAMP"}
WGEN_MODULATABLE = ("sine", "square", "ramp")

TRIGGER_SOURCES = {
    "CHAN1": "CHANnel1", "CHAN2": "CHANnel2", "CHAN3": "CHANnel3", "CHAN4": "CHANnel4",
    "EXT": "EXTernal", "LINE": "LINE", "WGEN": "WGEN",
}
SLOPES = {"rising": "POSitive", "falling": "NEGative", "either": "EITHer", "alternate": "ALTernate"}


def _check_channel(ch: int) -> None:
    if ch not in CHANNELS:
        raise ValueError(f"channel must be one of {CHANNELS}, got {ch}")


def _short(long_form: str) -> str:
    """SCPI keyword short form: 'SINusoid' -> 'SIN', 'ONEMeg' -> 'ONEM'."""
    return "".join(c for c in long_form if not c.islower())


def _lookup(reply: str, table: dict[str, str]) -> str:
    """Map an instrument reply (short or long form) back to our friendly name."""
    r = reply.strip().upper()
    for name, long_form in table.items():
        if r.startswith(_short(long_form).upper()):
            return name
    return r


def _bool(reply: str) -> bool:
    return reply.strip().upper() in ("1", "ON")


def _num(s: str) -> float:
    return float(s.strip())


@dataclass
class Waveform:
    channel: int
    x_increment: float
    x_origin: float
    x_reference: float
    volts: list[float]

    def time(self, i: int) -> float:
        return (i - self.x_reference) * self.x_increment + self.x_origin

    def stats(self) -> dict:
        v = self.volts
        n = len(v)
        if n == 0:
            return {"points": 0}
        vmin, vmax = min(v), max(v)
        mean = sum(v) / n
        rms = math.sqrt(sum(x * x for x in v) / n)
        return {
            "points": n,
            "sample_interval_s": self.x_increment,
            "t_start_s": self.time(0),
            "t_end_s": self.time(n - 1),
            "vmin": vmin,
            "vmax": vmax,
            "vpp": vmax - vmin,
            "vmean": mean,
            "vrms": rms,
            "est_frequency_hz": self._estimate_frequency(vmin, vmax),
        }

    def _estimate_frequency(self, vmin: float, vmax: float) -> float | None:
        """Frequency from rising crossings of the midpoint, with 10 % hysteresis."""
        span = vmax - vmin
        if span <= 0 or self.x_increment <= 0:
            return None
        mid, hyst = (vmax + vmin) / 2, 0.1 * span
        armed, crossings = False, []
        for i, x in enumerate(self.volts):
            if x < mid - hyst:
                armed = True
            elif armed and x > mid + hyst:
                crossings.append(i)
                armed = False
        if len(crossings) < 2:
            return None
        period = (crossings[-1] - crossings[0]) / (len(crossings) - 1) * self.x_increment
        return 1.0 / period if period > 0 else None

    def preview(self, n: int) -> list[list[float]]:
        """Up to n evenly spaced (time, volts) pairs for a quick look at the shape."""
        if n <= 0 or not self.volts:
            return []
        step = max(1, len(self.volts) // n)
        return [[self.time(i), self.volts[i]] for i in range(0, len(self.volts), step)][:n]

    def save_csv(self, path: str | os.PathLike) -> str:
        p = Path(path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["time_s", "voltage_v"])
            for i, x in enumerate(self.volts):
                w.writerow([f"{self.time(i):.9e}", f"{x:.6e}"])
        return str(p)


class Scope:
    """Thread-safe wrapper around one InfiniiVision 2000 X-Series scope."""

    def __init__(self, transport: Transport):
        self._t = transport
        self._lock = threading.RLock()

    @classmethod
    def from_env(cls) -> "Scope":
        """Build from MSOX_RESOURCE / MSOX_VISA_LIBRARY. MSOX_RESOURCE=SIM uses the simulator."""
        resource = os.environ.get("MSOX_RESOURCE", "").strip()
        library = os.environ.get("MSOX_VISA_LIBRARY") or None
        if resource.upper() == "SIM":
            from .simulator import SimulatedTransport

            return cls(SimulatedTransport())
        if not resource:
            resource = find_scope(library)
        timeout = int(os.environ.get("MSOX_TIMEOUT_MS", "15000"))
        return cls(VisaTransport(resource, library, timeout))

    # --- raw access -------------------------------------------------------
    def write(self, cmd: str) -> None:
        with self._lock:
            self._t.write(cmd)

    def query(self, cmd: str) -> str:
        with self._lock:
            return self._t.query(cmd)

    def close(self) -> None:
        with self._lock:
            self._t.close()

    def errors(self) -> list[str]:
        """Drain the instrument error queue."""
        errs = []
        with self._lock:
            for _ in range(32):
                e = self._t.query(":SYSTem:ERRor?")
                if e.startswith(("+0,", "0,")):
                    break
                errs.append(e)
        return errs

    def _opc(self) -> None:
        self._t.query("*OPC?")

    # --- system -----------------------------------------------------------
    def identify(self) -> dict:
        idn = self.query("*IDN?")
        parts = [p.strip() for p in idn.split(",")] + [""] * 4
        return {"manufacturer": parts[0], "model": parts[1], "serial": parts[2], "firmware": parts[3], "raw": idn}

    def reset(self) -> None:
        with self._lock:
            self._t.write("*RST")
            self._t.write("*CLS")
            self._opc()

    def autoscale(self) -> None:
        with self._lock:
            self._t.write(":AUToscale")
            self._opc()

    # --- acquisition ------------------------------------------------------
    def run(self) -> None:
        self.write(":RUN")

    def stop(self) -> None:
        self.write(":STOP")

    def single(self) -> None:
        self.write(":SINGle")

    def is_running(self) -> bool:
        # Bit 3 of the Operation Status Condition register is "Run".
        return bool(int(_num(self.query(":OPERegister:CONDition?"))) & 0x08)

    # --- channels ---------------------------------------------------------
    def configure_channel(
        self,
        ch: int,
        display: bool | None = None,
        scale: float | None = None,
        offset: float | None = None,
        coupling: str | None = None,
        probe: float | None = None,
        bw_limit: bool | None = None,
    ) -> None:
        _check_channel(ch)
        if coupling is not None and coupling.upper() not in ("AC", "DC"):
            raise ValueError("coupling must be 'AC' or 'DC'")
        if probe is not None and probe not in PROBE_RATIOS:
            raise ValueError(f"probe ratio must be one of {PROBE_RATIOS}")
        if scale is not None and scale <= 0:
            raise ValueError("scale must be positive (volts/div)")
        c = f":CHANnel{ch}"
        with self._lock:
            # Probe first: it changes how scale/offset are interpreted.
            if probe is not None:
                self._t.write(f"{c}:PROBe {probe:g}")
            if display is not None:
                self._t.write(f"{c}:DISPlay {int(display)}")
            if coupling is not None:
                self._t.write(f"{c}:COUPling {coupling.upper()}")
            if bw_limit is not None:
                self._t.write(f"{c}:BWLimit {int(bw_limit)}")
            if scale is not None:
                self._t.write(f"{c}:SCALe {scale:g}")
            if offset is not None:
                self._t.write(f"{c}:OFFSet {offset:g}")

    def channel_settings(self, ch: int) -> dict:
        _check_channel(ch)
        c = f":CHANnel{ch}"
        with self._lock:
            return {
                "channel": ch,
                "display": self._t.query(f"{c}:DISPlay?") == "1",
                "scale_v_per_div": _num(self._t.query(f"{c}:SCALe?")),
                "offset_v": _num(self._t.query(f"{c}:OFFSet?")),
                "coupling": self._t.query(f"{c}:COUPling?"),
                "probe": _num(self._t.query(f"{c}:PROBe?")),
                "bw_limit": self._t.query(f"{c}:BWLimit?") == "1",
            }

    # --- timebase ---------------------------------------------------------
    def set_timebase(self, scale: float | None = None, position: float | None = None) -> None:
        if scale is not None and scale <= 0:
            raise ValueError("scale must be positive (s/div)")
        with self._lock:
            if scale is not None:
                self._t.write(f":TIMebase:SCALe {scale:g}")
            if position is not None:
                self._t.write(f":TIMebase:POSition {position:g}")

    def timebase_settings(self) -> dict:
        with self._lock:
            return {
                "scale_s_per_div": _num(self._t.query(":TIMebase:SCALe?")),
                "position_s": _num(self._t.query(":TIMebase:POSition?")),
            }

    # --- trigger ----------------------------------------------------------
    def set_edge_trigger(
        self,
        source: str | None = None,
        level: float | None = None,
        slope: str | None = None,
        sweep: str | None = None,
    ) -> None:
        with self._lock:
            self._t.write(":TRIGger:MODE EDGE")
            if source is not None:
                key = source.upper().replace("CHANNEL", "CHAN")
                if key not in TRIGGER_SOURCES:
                    raise ValueError(f"source must be one of {list(TRIGGER_SOURCES)}")
                self._t.write(f":TRIGger:EDGE:SOURce {TRIGGER_SOURCES[key]}")
            if slope is not None:
                if slope.lower() not in SLOPES:
                    raise ValueError(f"slope must be one of {list(SLOPES)}")
                self._t.write(f":TRIGger:EDGE:SLOPe {SLOPES[slope.lower()]}")
            if level is not None:
                self._t.write(f":TRIGger:EDGE:LEVel {level:g}")
            if sweep is not None:
                if sweep.upper() not in ("AUTO", "NORMAL"):
                    raise ValueError("sweep must be 'AUTO' or 'NORMAL'")
                self._t.write(f":TRIGger:SWEep {'AUTO' if sweep.upper() == 'AUTO' else 'NORMal'}")

    def trigger_settings(self) -> dict:
        with self._lock:
            return {
                "mode": self._t.query(":TRIGger:MODE?"),
                "source": self._t.query(":TRIGger:EDGE:SOURce?"),
                "level_v": _num(self._t.query(":TRIGger:EDGE:LEVel?")),
                "slope": self._t.query(":TRIGger:EDGE:SLOPe?"),
                "sweep": self._t.query(":TRIGger:SWEep?"),
            }

    # --- measurements -----------------------------------------------------
    def measure(self, ch: int, items: list[str]) -> dict:
        _check_channel(ch)
        unknown = [i for i in items if i not in MEASUREMENTS]
        if unknown:
            raise ValueError(f"unknown measurement(s) {unknown}; choose from {list(MEASUREMENTS)}")
        src = f"CHANnel{ch}"
        out = {}
        with self._lock:
            for item in items:
                header, args, unit = MEASUREMENTS[item]
                val = _num(self._t.query(f"{header}? {args.format(src=src)}"))
                out[item] = {"value": None if abs(val) >= INVALID_THRESHOLD else val, "unit": unit}
        return out

    def set_delay_edges(self, edge: str) -> None:
        """Choose which edges the delay measurement times: 'rising' or 'falling' on both channels.

        Use the sharpest edge of the waveform (e.g. 'falling' for a rising-ramp sawtooth).
        Note: the scope's phase measurement is not affected; it always uses rising edges.
        """
        if edge not in DELAY_EDGES:
            raise ValueError(f"edge must be one of {list(DELAY_EDGES)}")
        e = DELAY_EDGES[edge]
        self.write(f":MEASure:DEFine DELay,{e},{e}")

    def set_acquisition(self, mode: str, average_count: int | None = None) -> None:
        if mode not in ACQ_MODES:
            raise ValueError(f"mode must be one of {list(ACQ_MODES)}")
        if average_count is not None and not 2 <= average_count <= 65536:
            raise ValueError("average_count must be between 2 and 65536")
        with self._lock:
            self._t.write(f":ACQuire:TYPE {ACQ_MODES[mode]}")
            if average_count is not None:
                self._t.write(f":ACQuire:COUNt {average_count}")

    def acquisition_settings(self) -> dict:
        with self._lock:
            return {
                "mode": self._t.query(":ACQuire:TYPE?"),
                "average_count": int(_num(self._t.query(":ACQuire:COUNt?"))),
            }

    # --- waveform generator ------------------------------------------------
    def set_wavegen(
        self,
        function: str | None = None,
        frequency: float | None = None,
        amplitude: float | None = None,
        offset: float | None = None,
        duty_cycle: float | None = None,
        symmetry: float | None = None,
        pulse_width: float | None = None,
        load: str | None = None,
        output: bool | None = None,
        modulation: str | None = None,
        mod_waveform: str | None = None,
        mod_frequency: float | None = None,
        am_depth: float | None = None,
        fm_deviation: float | None = None,
        fsk_hop_frequency: float | None = None,
        fsk_rate: float | None = None,
    ) -> None:
        """Change only the given generator settings. Validated before anything is sent;
        the output is switched last so a new waveform never appears half-configured."""
        if function is not None and function not in WGEN_FUNCTIONS:
            raise ValueError(f"function must be one of {list(WGEN_FUNCTIONS)}")
        if load is not None and load not in WGEN_LOADS:
            raise ValueError(f"load must be one of {list(WGEN_LOADS)}")
        if modulation is not None and modulation != "off" and modulation not in WGEN_MOD_TYPES:
            raise ValueError(f"modulation must be 'off' or one of {list(WGEN_MOD_TYPES)}")
        if mod_waveform is not None and mod_waveform not in WGEN_MOD_WAVEFORMS:
            raise ValueError(f"mod_waveform must be one of {list(WGEN_MOD_WAVEFORMS)}")
        for name, val, lo, hi in (("duty_cycle", duty_cycle, 20, 80), ("symmetry", symmetry, 0, 100),
                                  ("am_depth", am_depth, 0, 100)):
            if val is not None and not lo <= val <= hi:
                raise ValueError(f"{name} must be between {lo} and {hi} %")
        for name, val in (("pulse_width", pulse_width), ("mod_frequency", mod_frequency),
                          ("fm_deviation", fm_deviation), ("fsk_hop_frequency", fsk_hop_frequency),
                          ("fsk_rate", fsk_rate)):
            if val is not None and val <= 0:
                raise ValueError(f"{name} must be positive")

        with self._lock:
            func = function or _lookup(self._t.query(":WGEN:FUNCtion?"), WGEN_FUNCTIONS)
            ld = load or _lookup(self._t.query(":WGEN:OUTPut:LOAD?"), WGEN_LOADS)
            if frequency is not None:
                if func not in WGEN_FREQ_RANGE:
                    raise ValueError(f"frequency does not apply to the '{func}' function")
                lo, hi = WGEN_FREQ_RANGE[func]
                if not lo <= frequency <= hi:
                    raise ValueError(f"{func} frequency must be {lo:g}..{hi:g} Hz, got {frequency:g}")
            if amplitude is not None:
                lo, hi = WGEN_AMPLITUDE_RANGE[ld]
                if not lo <= amplitude <= hi:
                    raise ValueError(f"amplitude with load '{ld}' must be {lo:g}..{hi:g} Vpp, got {amplitude:g}")
            for name, val, needs in (("duty_cycle", duty_cycle, "square"), ("symmetry", symmetry, "ramp"),
                                     ("pulse_width", pulse_width, "pulse")):
                if val is not None and func != needs:
                    raise ValueError(f"{name} only applies to the '{needs}' function (current: '{func}')")
            if modulation not in (None, "off") and func not in WGEN_MODULATABLE:
                raise ValueError(f"modulation needs a {'/'.join(WGEN_MODULATABLE)} carrier, not '{func}'")
            mod_type = modulation
            if mod_frequency is not None:
                if mod_type in (None, "off"):
                    mod_type = _lookup(self._t.query(":WGEN:MODulation:TYPE?"), WGEN_MOD_TYPES)
                if mod_type not in ("am", "fm"):
                    raise ValueError("mod_frequency applies to AM/FM; for FSK use fsk_rate")

            w = self._t.write
            # Modulation off before touching the carrier: while FM/FSK is on the scope restricts
            # the carrier frequency (seen on hardware: -222 and the old frequency kept).
            if modulation == "off":
                w(":WGEN:MODulation:STATe OFF")
            # Load next: switching it rescales the amplitude reading, so set amplitude after it.
            if load is not None:
                w(f":WGEN:OUTPut:LOAD {WGEN_LOADS[load]}")
            if function is not None:
                w(f":WGEN:FUNCtion {WGEN_FUNCTIONS[function]}")
            if frequency is not None:
                w(f":WGEN:FREQuency {frequency:.10g}")
            if amplitude is not None:
                w(f":WGEN:VOLTage {amplitude:.6g}")
            if offset is not None:
                w(f":WGEN:VOLTage:OFFSet {offset:.6g}")
            if duty_cycle is not None:
                w(f":WGEN:FUNCtion:SQUare:DCYCle {duty_cycle:g}")
            if symmetry is not None:
                w(f":WGEN:FUNCtion:RAMP:SYMMetry {symmetry:g}")
            if pulse_width is not None:
                w(f":WGEN:FUNCtion:PULSe:WIDTh {pulse_width:.6g}")

            if modulation not in (None, "off"):
                w(f":WGEN:MODulation:TYPE {WGEN_MOD_TYPES[modulation]}")
            if mod_waveform is not None:
                w(f":WGEN:MODulation:FUNCtion {WGEN_MOD_WAVEFORMS[mod_waveform]}")
            if mod_frequency is not None:
                w(f":WGEN:MODulation:{mod_type.upper()}:FREQuency {mod_frequency:.6g}")
            if am_depth is not None:
                w(f":WGEN:MODulation:AM:DEPTh {am_depth:g}")
            if fm_deviation is not None:
                w(f":WGEN:MODulation:FM:DEViation {fm_deviation:.6g}")
            if fsk_hop_frequency is not None:
                w(f":WGEN:MODulation:FSKey:FREQuency {fsk_hop_frequency:.6g}")
            if fsk_rate is not None:
                w(f":WGEN:MODulation:FSKey:RATE {fsk_rate:.6g}")
            if modulation not in (None, "off"):
                w(":WGEN:MODulation:STATe ON")

            if output is not None:
                w(f":WGEN:OUTPut {'ON' if output else 'OFF'}")

    def wavegen_settings(self) -> dict:
        with self._lock:
            q = self._t.query
            func = _lookup(q(":WGEN:FUNCtion?"), WGEN_FUNCTIONS)
            out = {
                "output": _bool(q(":WGEN:OUTPut?")),
                "function": func,
                "load": _lookup(q(":WGEN:OUTPut:LOAD?"), WGEN_LOADS),
            }
            if func in WGEN_FREQ_RANGE:
                out["frequency_hz"] = _num(q(":WGEN:FREQuency?"))
            if func != "dc":
                out["amplitude_vpp"] = _num(q(":WGEN:VOLTage?"))
            out["offset_v"] = _num(q(":WGEN:VOLTage:OFFSet?"))
            if func == "square":
                out["duty_cycle_pct"] = _num(q(":WGEN:FUNCtion:SQUare:DCYCle?"))
            elif func == "ramp":
                out["symmetry_pct"] = _num(q(":WGEN:FUNCtion:RAMP:SYMMetry?"))
            elif func == "pulse":
                out["pulse_width_s"] = _num(q(":WGEN:FUNCtion:PULSe:WIDTh?"))
            mod = {"enabled": _bool(q(":WGEN:MODulation:STATe?"))}
            if mod["enabled"]:
                mt = _lookup(q(":WGEN:MODulation:TYPE?"), WGEN_MOD_TYPES)
                mod["type"] = mt
                if mt in ("am", "fm"):
                    mod["waveform"] = _lookup(q(":WGEN:MODulation:FUNCtion?"), WGEN_MOD_WAVEFORMS)
                    mod["frequency_hz"] = _num(q(f":WGEN:MODulation:{mt.upper()}:FREQuency?"))
                if mt == "am":
                    mod["depth_pct"] = _num(q(":WGEN:MODulation:AM:DEPTh?"))
                elif mt == "fm":
                    mod["deviation_hz"] = _num(q(":WGEN:MODulation:FM:DEViation?"))
                elif mt == "fsk":
                    mod["hop_frequency_hz"] = _num(q(":WGEN:MODulation:FSKey:FREQuency?"))
                    mod["rate_hz"] = _num(q(":WGEN:MODulation:FSKey:RATE?"))
            out["modulation"] = mod
            return out

    def measure_relative(
        self,
        ch: int,
        ref: int,
        items: list[str],
        samples: int = 1,
        interval_s: float = 0.2,
        edge: str | None = None,
    ) -> dict:
        """Phase/delay of channel `ch` relative to `ref`.

        With samples > 1 the scope should be running; each reading comes from a newer
        acquisition and mean / std / min / max are returned. `edge` sets the delay edges.
        """
        _check_channel(ch)
        _check_channel(ref)
        if edge is not None:
            self.set_delay_edges(edge)
        if ch == ref:
            raise ValueError("channel and reference channel must differ")
        unknown = [i for i in items if i not in RELATIVE_MEASUREMENTS]
        if unknown:
            raise ValueError(f"unknown measurement(s) {unknown}; choose from {list(RELATIVE_MEASUREMENTS)}")
        if not 1 <= samples <= 200:
            raise ValueError("samples must be between 1 and 200")
        readings: dict[str, list[float]] = {i: [] for i in items}
        for n in range(samples):
            if n:
                time.sleep(interval_s)
            with self._lock:
                for item in items:
                    header, args, _ = RELATIVE_MEASUREMENTS[item]
                    val = _num(self._t.query(f"{header}? {args.format(src=f'CHANnel{ch}', ref=f'CHANnel{ref}')}"))
                    if abs(val) < INVALID_THRESHOLD:
                        readings[item].append(val)
        out = {}
        for item, vals in readings.items():
            unit = RELATIVE_MEASUREMENTS[item][2]
            if not vals:
                out[item] = {"value": None, "unit": unit}
                continue
            mean = sum(vals) / len(vals)
            entry = {"value": mean, "unit": unit}
            if samples > 1:
                std = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
                entry.update(std=std, min=min(vals), max=max(vals), valid_samples=len(vals))
            out[item] = entry
        # Phase/delay only mean something for signals at the same frequency.
        f = self.measure(ch, ["frequency"])["frequency"]["value"]
        fr = self.measure(ref, ["frequency"])["frequency"]["value"]
        out["frequency_hz"] = {"channel": f, "reference": fr}
        if f is None or fr is None:
            out["warning"] = "frequency of one channel could not be measured; phase/delay may be meaningless"
        elif abs(f - fr) / max(f, fr) > FREQ_MATCH_TOLERANCE:
            out["warning"] = (
                f"channels are at different frequencies ({f:.4g} Hz vs {fr:.4g} Hz, ratio "
                f"{f / fr:.4g}); phase and delay are not meaningful between them"
            )
        return out

    def show_measurements(self, specs: list[dict]) -> list[dict]:
        """Replace the on-screen measurements.

        specs: [{"measurement": name, "channel": n, "reference_channel": m (phase/delay only),
                 "edge": "rising"|"falling" (delay only)}]
        """
        edges = {s.get("edge") for s in specs if s.get("edge")}
        if len(edges) > 1:
            raise ValueError("all delay measurements share one edge setting on the scope")
        if not 1 <= len(specs) <= MAX_DISPLAYED_MEASUREMENTS:
            raise ValueError(f"between 1 and {MAX_DISPLAYED_MEASUREMENTS} measurements can be shown")
        cmds = []
        for spec in specs:
            name, ch = spec["measurement"], spec["channel"]
            if name not in ALL_MEASUREMENTS:
                raise ValueError(f"unknown measurement {name!r}; choose from {list(ALL_MEASUREMENTS)}")
            _check_channel(ch)
            header, args, _ = ALL_MEASUREMENTS[name]
            ref = spec.get("reference_channel")
            if name in RELATIVE_MEASUREMENTS:
                if ref is None:
                    raise ValueError(f"{name} needs a reference_channel")
                _check_channel(ref)
                if ref == ch:
                    raise ValueError("channel and reference_channel must differ")
            cmds.append(f"{header} {args.format(src=f'CHANnel{ch}', ref=f'CHANnel{ref}')}")
        if edges:
            self.set_delay_edges(edges.pop())
        with self._lock:
            self._t.write(":MEASure:CLEar")
            for c in cmds:
                self._t.write(c)
        # Note: measurement statistics can't be read remotely on the DSO-X 2014A
        # (":MEASure:STATistics ON" -> -241 "Hardware missing"); use measure_relative(samples=n).
        # Freshly installed measurements read 9.9E37 until the next acquisition completes,
        # so when running give the scope up to ~1 s to fill them in.
        shown = self.displayed_measurements()
        if self.is_running():
            deadline = time.monotonic() + 1.0
            while any(m["value"] is None for m in shown) and time.monotonic() < deadline:
                time.sleep(0.1)
                shown = self.displayed_measurements()
        return shown

    def displayed_measurements(self) -> list[dict]:
        """Current values of the on-screen measurements, as label/value pairs."""
        raw = self.query(":MEASure:RESults?")
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        out = []
        for label, val in zip(parts[0::2], parts[1::2]):
            v = _num(val)
            out.append({"label": label, "value": None if abs(v) >= INVALID_THRESHOLD else v})
        return out

    # --- waveform ---------------------------------------------------------
    def get_waveform(self, ch: int, points: int = 1000) -> Waveform:
        """Read the displayed waveform. Stop or Single first for the full raw record."""
        _check_channel(ch)
        if points < 100:
            raise ValueError("points must be >= 100")
        with self._lock:
            self._t.write(f":WAVeform:SOURce CHANnel{ch}")
            self._t.write(":WAVeform:FORMat BYTE")
            self._t.write(":WAVeform:UNSigned 1")
            # MAXimum = raw record when available, else the measurement record. RAW alone
            # has no data in averaging mode, and the preamble query then hangs.
            self._t.write(":WAVeform:POINts:MODE MAXimum")
            self._t.write(f":WAVeform:POINts {points}")
            if int(_num(self._t.query(":WAVeform:POINts?"))) == 0:
                raise RuntimeError(
                    "no waveform data available (acquisition incomplete, e.g. stopped mid-average). "
                    "Use acquisition 'single' and retry."
                )
            pre =[_num(x) for x in self._t.query(":WAVeform:PREamble?").split(",")]
            raw = self._t.query_block(":WAVeform:DATA?")
        _fmt, _typ, _pts, _cnt, xinc, xorg, xref, yinc, yorg, yref = pre[:10]
        volts = [(b - yref) * yinc + yorg for b in raw]
        return Waveform(ch, xinc, xorg, xref, volts)

    # --- display ----------------------------------------------------------
    def screenshot(self) -> bytes:
        with self._lock:
            self._t.write(":HARDcopy:INKSaver 0")
            return self._t.query_block(":DISPlay:DATA? PNG, COLor")
