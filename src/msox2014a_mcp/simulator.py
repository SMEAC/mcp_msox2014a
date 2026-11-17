"""In-process simulator of an MSO-X 2014A that speaks (a subset of) its SCPI.

It implements :class:`~msox2014a_mcp.transport.Transport`, so the real driver
code runs unchanged against it. Long and short mnemonic forms are accepted.

Simulated bench wiring
----------------------
* CH1 - WaveGen output when WaveGen output is ON, otherwise a 1 kHz, 2 Vpp sine
* CH2 - 1 kHz 0-3.3 V square, 30 % duty, ~100 ns edges, lagging CH1 by 90 deg
* CH3 - 5 kHz, 1 Vpp triangle
* CH4 - unconnected (noise only)
* D0-D7 - an 8-bit binary counter clocked at 8 kHz (D0 = 4 kHz)

Behaviours worth knowing: ``:DIGitize`` with trigger sweep NORMAL and a level
the source never crosses times out like the real scope; noise scales with V/div
and is reduced by AVERage/HRESolution acquisition modes; ``:DISPlay:DATA? PNG``
returns a rendered PNG of the graticule and traces.
"""

from __future__ import annotations

import json
import re
import struct
import threading
import zlib
from collections import deque
from typing import Any, Callable

import numpy as np

from . import analysis
from .scpi import canon_header, canon_token

IDN = "AGILENT TECHNOLOGIES,MSO-X 2014A,SIM0000001,02.43.2018020635"

_SRC_ENUM = tuple([f"CHAN{n}" for n in range(1, 5)] + [f"DIG{b}" for b in range(8)] + ["EXT", "LINE", "WGEN"])

# key regex -> type ("bool" | "float" | "int" | "str" | "thr" | tuple-of-enum)
_SPEC: list[tuple[str, Any]] = [
    (r"CHAN[1-4]:(DISP|BWL|INV)", "bool"),
    (r"CHAN[1-4]:(SCAL|OFFS|PROB)", "float"),
    (r"CHAN[1-4]:COUP", ("AC", "DC")),
    (r"CHAN[1-4]:LAB", "str"),
    (r"TIM:(SCAL|POS)", "float"),
    (r"TIM:MODE", ("MAIN", "WIND", "XY", "ROLL")),
    (r"TIM:REF", ("LEFT", "CENT", "RIGH")),
    (r"ACQ:TYPE", ("NORM", "AVER", "HRES", "PEAK")),
    (r"ACQ:COUN", "int"),
    (r"TRIG:MODE", ("EDGE", "GLIT", "PATT", "TV")),
    (r"TRIG:EDGE:SOUR", _SRC_ENUM),
    (r"TRIG:EDGE:LEV|TRIG:HOLD", "float"),
    (r"TRIG:EDGE:SLOP", ("POS", "NEG", "EITH", "ALT")),
    (r"TRIG:SWE", ("AUTO", "NORM")),
    (r"TRIG:EDGE:COUP", ("AC", "DC", "LFR")),
    (r"TRIG:(HFR|NREJ)", "bool"),
    (r"WAV:SOUR", ("CHAN1", "CHAN2", "CHAN3", "CHAN4", "POD1", "FUNC")),
    (r"WAV:FORM", ("BYTE", "WORD", "ASC")),
    (r"WAV:UNS", "bool"),
    (r"WAV:BYT", ("LSBF", "MSBF")),
    (r"WAV:POIN:MODE", ("NORM", "MAX", "RAW")),
    (r"WAV:POIN", "int"),
    (r"WGEN:FUNC", ("SIN", "SQU", "RAMP", "PULS", "NOIS", "DC")),
    (r"WGEN:(FREQ|VOLT|VOLT:OFFS|FUNC:SQU:DCYC|FUNC:RAMP:SYMM|FUNC:PULS:WIDT)", "float"),
    (r"WGEN:OUTP", "bool"),
    (r"WGEN:OUTP:LOAD", ("ONEM", "FIFT")),
    (r"DIG[0-7]:DISP|POD1:DISP|HARD:INKS", "bool"),
    (r"DIG[0-7]:LAB", "str"),
    (r"POD1:THR", "thr"),
]
_ALIASES = {
    "TRIG:LEV": "TRIG:EDGE:LEV",
    "TRIG:SOUR": "TRIG:EDGE:SOUR",
    "TRIG:SLOP": "TRIG:EDGE:SLOP",
    "TRIG:COUP": "TRIG:EDGE:COUP",
    "WGEN:VOLT:AMPL": "WGEN:VOLT",
}
_THRESHOLDS = {"TTL": 1.4, "CMOS": 2.5, "ECL": -1.3}

POD_CLOCK_HZ = 8000.0
NORMAL_MAX_POINTS = 62_500
RAW_MAX_POINTS = 100_000


def _spec_for(key: str):
    for pat, typ in _SPEC:
        if re.fullmatch(pat, key):
            return typ
    return None


def _nice_125(x: float) -> float:
    """Smallest 1-2-5 value >= x."""
    if x <= 0:
        return 1.0
    e = np.floor(np.log10(x))
    for m in (1, 2, 5, 10):
        if m * 10**e >= x * (1 - 1e-9):
            return float(m * 10**e)
    return float(10 ** (e + 1))


class SimError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(f'{code:+d},"{msg}"')
        self.code, self.msg = code, msg


# --------------------------------------------------------------------------
# Waveform primitives (phase p in [0, 1))
# --------------------------------------------------------------------------

def _square(p: np.ndarray, duty: float, w: float) -> np.ndarray:
    """0..1 square wave with linear edges of fractional width ``w``."""
    w = max(w, 1e-9)
    a = np.minimum(p, duty - p)
    b = np.minimum(p - 1.0, duty - (p - 1.0))
    return np.clip(np.maximum(a, b) / w + 0.5, 0.0, 1.0)


def _ramp(p: np.ndarray, sym: float) -> np.ndarray:
    """-1..1 ramp; sym=0.5 is a triangle, 1.0 a rising sawtooth."""
    sym = float(np.clip(sym, 1e-6, 1 - 1e-6))
    return np.where(p < sym, -1 + 2 * p / sym, 1 - 2 * (p - sym) / (1 - sym))


class SimulatedTransport:
    """A fake MSO-X 2014A on the other end of a VISA-like transport."""

    resource = "SIM::MSOX2014A::INSTR"

    def __init__(self, seed: int | None = 1234):
        self.timeout_s = 10.0
        self._seed = seed
        self._rng = np.random.default_rng(seed)
        self._lock = threading.RLock()
        self._slots: dict[int, dict[str, Any]] = {}
        self._reset()

    # ------------------------------------------------------------------ state

    def _reset(self) -> None:
        s: dict[str, Any] = {}
        for n in range(1, 5):
            s[f"CHAN{n}:DISP"] = n == 1
            s[f"CHAN{n}:SCAL"] = 1.0
            s[f"CHAN{n}:OFFS"] = 0.0
            s[f"CHAN{n}:COUP"] = "DC"
            s[f"CHAN{n}:PROB"] = 10.0
            s[f"CHAN{n}:BWL"] = False
            s[f"CHAN{n}:INV"] = False
            s[f"CHAN{n}:LAB"] = str(n)
        s.update({
            "TIM:SCAL": 1e-4, "TIM:POS": 0.0, "TIM:MODE": "MAIN", "TIM:REF": "CENT",
            "ACQ:TYPE": "NORM", "ACQ:COUN": 8,
            "TRIG:MODE": "EDGE", "TRIG:EDGE:SOUR": "CHAN1", "TRIG:EDGE:LEV": 0.0,
            "TRIG:EDGE:SLOP": "POS", "TRIG:SWE": "AUTO", "TRIG:EDGE:COUP": "DC",
            "TRIG:HOLD": 4e-8, "TRIG:HFR": False, "TRIG:NREJ": False,
            "WAV:SOUR": "CHAN1", "WAV:FORM": "BYTE", "WAV:UNS": True, "WAV:BYT": "MSBF",
            "WAV:POIN:MODE": "NORM", "WAV:POIN": 1000,
            "WGEN:FUNC": "SIN", "WGEN:FREQ": 1000.0, "WGEN:VOLT": 0.5, "WGEN:VOLT:OFFS": 0.0,
            "WGEN:OUTP": False, "WGEN:OUTP:LOAD": "ONEM", "WGEN:FUNC:SQU:DCYC": 50.0,
            "WGEN:FUNC:RAMP:SYMM": 100.0, "WGEN:FUNC:PULS:WIDT": 5e-4,
            "POD1:THR": 1.4, "POD1:DISP": False, "HARD:INKS": True,
        })
        for b in range(8):
            s[f"DIG{b}:DISP"] = False
            s[f"DIG{b}:LAB"] = f"D{b}"
        self.s = s
        self._meas_src: list[str] = ["CHAN1"]
        self._errors: deque[SimError] = deque(maxlen=30)
        self._running = True
        self._ter = False
        self._pending_timeout = False
        self._acq: dict[str, Any] | None = None

    # ------------------------------------------------------- Transport API

    def write(self, cmd: str) -> None:
        with self._lock:
            try:
                self._handle_write(cmd)
            except SimError as e:
                self._errors.append(e)

    def query(self, cmd: str) -> str:
        with self._lock:
            try:
                return self._handle_query(cmd)
            except SimError as e:
                if e.code == -999:
                    raise TimeoutError(e.msg)
                self._errors.append(e)
                raise TimeoutError(f"Query '{cmd}' produced no response ({e.msg})")

    def query_binary(self, cmd: str) -> bytes:
        with self._lock:
            try:
                return self._handle_binary(cmd)
            except SimError as e:
                self._errors.append(e)
                return b""

    def write_binary(self, cmd: str, data: bytes) -> None:
        with self._lock:
            if canon_header(cmd.split()[0]) != "SYST:SET":
                self._errors.append(SimError(-113, "Undefined header"))
                return
            try:
                self.s.update(json.loads(bytes(data).decode()))
            except Exception:
                self._errors.append(SimError(-224, "Illegal parameter value"))

    def clear(self) -> None:
        with self._lock:
            self._pending_timeout = False

    def close(self) -> None:
        pass

    # --------------------------------------------------------- parsing

    @staticmethod
    def _split(cmd: str) -> tuple[str, str]:
        cmd = cmd.strip()
        parts = cmd.split(None, 1)
        header = canon_header(parts[0])
        args = parts[1].strip() if len(parts) > 1 else ""
        base = header.rstrip("?")
        base = _ALIASES.get(base, base)
        return base + ("?" if header.endswith("?") else ""), args

    def _parse_value(self, key: str, typ: Any, arg: str) -> Any:
        if arg == "":
            raise SimError(-109, "Missing parameter")
        try:
            if typ == "bool":
                a = arg.upper()
                if a in ("1", "ON"):
                    return True
                if a in ("0", "OFF"):
                    return False
                raise ValueError
            if typ == "float":
                return float(arg)
            if typ == "int":
                return int(float(arg))
            if typ == "str":
                return arg.strip().strip('"')[:10]
            if typ == "thr":
                a = arg.upper()
                return _THRESHOLDS.get(canon_token(a), _THRESHOLDS.get(a)) or float(arg)
            v = canon_token(arg)
            if v not in typ:
                raise ValueError
            return v
        except ValueError:
            raise SimError(-224, "Illegal parameter value")

    @staticmethod
    def _fmt(v: Any) -> str:
        if isinstance(v, bool):
            return "1" if v else "0"
        if isinstance(v, int):
            return f"{v:+d}"
        if isinstance(v, float):
            return f"{v:+.5E}"
        if isinstance(v, str) and not v.isupper():
            return f'"{v}"'
        return str(v)

    # --------------------------------------------------------- writes

    def _handle_write(self, cmd: str) -> None:
        key, arg = self._split(cmd)
        if key.endswith("?"):
            raise SimError(-420, "Query UNTERMINATED")  # a write of a query
        if key == "*RST":
            self._reset()
        elif key == "*CLS":
            self._errors.clear()
        elif key == "RUN":
            self._running = True
            self._acq = None
        elif key == "STOP":
            self._running = False
        elif key == "SING":
            self._acquire_now(single=True)
        elif key == "DIG":
            srcs = [canon_token(a) for a in arg.split(",") if a.strip()] or [
                f"CHAN{n}" for n in range(1, 5) if self.s[f"CHAN{n}:DISP"]]
            for src in srcs:
                if src.startswith("CHAN"):
                    self.s[f"{src}:DISP"] = True
                elif src == "POD1":
                    self.s["POD1:DISP"] = True
            self._acquire_now(single=True)
        elif key == "AUT":
            self._autoscale()
        elif key == "TRIG:FORC":
            self._acquire_now(single=not self._running, force=True)
        elif key in ("*SAV", "*RCL"):
            slot = int(float(arg or "0"))
            if not 0 <= slot <= 9:
                raise SimError(-222, "Data out of range")
            if key == "*SAV":
                self._slots[slot] = dict(self.s)
            elif slot in self._slots:
                self.s.update(self._slots[slot])
            else:
                raise SimError(-221, "Settings conflict; setup slot empty")
        elif key == "MEAS:SOUR":
            srcs = [canon_token(a) for a in arg.split(",") if a.strip()]
            if not srcs or any(s not in _SRC_ENUM + ("FUNC",) for s in srcs):
                raise SimError(-224, "Illegal parameter value")
            self._meas_src = srcs[:2]
        elif key == "CHAN1:RANG" or re.fullmatch(r"CHAN[1-4]:RANG", key):
            self.s[key.replace("RANG", "SCAL")] = self._parse_value(key, "float", arg) / 8.0
        elif key == "TIM:RANG":
            self.s["TIM:SCAL"] = self._parse_value(key, "float", arg) / 10.0
        else:
            typ = _spec_for(key)
            if typ is None:
                raise SimError(-113, "Undefined header")
            val = self._parse_value(key, typ, arg)
            if key.endswith(":SCAL") and val <= 0:
                raise SimError(-222, "Data out of range")
            self.s[key] = val
            if key.startswith(("TIM:", "TRIG:", "CHAN", "WGEN:", "ACQ:")):
                self._acq = None if self._running else self._acq

    # --------------------------------------------------------- queries

    def _handle_query(self, cmd: str) -> str:
        key, arg = self._split(cmd)
        if not key.endswith("?"):
            raise SimError(-410, "Query INTERRUPTED")
        k = key[:-1]
        if k == "*IDN":
            return IDN
        if k == "*OPT":
            return "0,MSO,WAVEGEN"
        if k == "*OPC":
            if self._pending_timeout:
                raise SimError(-999, "Simulated VISA timeout: no trigger occurred")
            return "1"
        if k == "SYST:ERR":
            if self._errors:
                e = self._errors.popleft()
                return f'{e.code:+d},"{e.msg}"'
            return '+0,"No error"'
        if k == "OPER:COND":
            return f"{8 if self._running else 0:+d}"
        if k == "TER":
            if self._running and self._trigger_possible():
                return "+1"
            t, self._ter = self._ter, False
            return "+1" if t else "+0"
        if k == "ACQ:SRAT":
            return self._fmt(self._sample_rate())
        if k == "ACQ:POIN":
            return self._fmt(self._max_points())
        if re.fullmatch(r"CHAN[1-4]:RANG", k):
            return self._fmt(8.0 * self.s[k.replace("RANG", "SCAL")])
        if k == "TIM:RANG":
            return self._fmt(10.0 * self.s["TIM:SCAL"])
        if k == "MEAS:SOUR":
            return ",".join(self._meas_src)
        if k == "WAV:PRE":
            return self._preamble_str()
        if k == "WAV:POIN":
            return self._fmt(self._n_points())
        if k.startswith("MEAS:"):
            return self._measure(k[5:], arg)
        if k in self.s:
            v = self.s[k]
            if _spec_for(k) == "str":
                return f'"{v}"'
            return self._fmt(v)
        raise SimError(-113, "Undefined header")

    def _handle_binary(self, cmd: str) -> bytes:
        key, arg = self._split(cmd)
        if key == "WAV:DATA?":
            return self._waveform_bytes()
        if key == "DISP:DATA?":
            opts = [canon_token(a) for a in arg.split(",") if a.strip()]
            if opts and opts[0] not in ("PNG", "BMP", "BMP8"):
                raise SimError(-224, "Illegal parameter value")
            gray = len(opts) > 1 and opts[1].startswith("GRAY")
            return self._render_png(grayscale=gray)
        if key == "SYST:SET?":
            return json.dumps(self.s).encode()
        # Fall back: a text query returned as bytes
        return self._handle_query(cmd).encode()

    # ------------------------------------------------------ signal model

    def _wgen_period(self) -> float | None:
        if self.s["WGEN:FUNC"] in ("NOIS", "DC"):
            return None
        return 1.0 / max(self.s["WGEN:FREQ"], 1e-3)

    def _wgen(self, t: np.ndarray, rng: np.random.Generator) -> np.ndarray:
        s = self.s
        a, off, f = s["WGEN:VOLT"], s["WGEN:VOLT:OFFS"], s["WGEN:FREQ"]
        if not s["WGEN:OUTP"]:
            return np.zeros_like(t)
        func = s["WGEN:FUNC"]
        p = np.mod(t * f, 1.0)
        if func == "SIN":
            return off + a / 2 * np.sin(2 * np.pi * p)
        if func == "SQU":
            return off + a * (_square(p, s["WGEN:FUNC:SQU:DCYC"] / 100, 10e-9 * f) - 0.5)
        if func == "PULS":
            duty = np.clip(s["WGEN:FUNC:PULS:WIDT"] * f, 0.001, 0.999)
            return off + a * (_square(p, duty, 10e-9 * f) - 0.5)
        if func == "RAMP":
            return off + a / 2 * _ramp(p, s["WGEN:FUNC:RAMP:SYMM"] / 100)
        if func == "NOIS":
            return off + a / 6 * rng.standard_normal(len(t))
        return np.full_like(t, off)

    def _pod(self, t: np.ndarray) -> np.ndarray:
        return (np.floor(t * POD_CLOCK_HZ).astype(np.int64) & 0xFF).astype(np.uint8)

    def _period(self, src: str) -> float | None:
        if src == "CHAN1":
            return self._wgen_period() if self.s["WGEN:OUTP"] else 1e-3
        if src == "WGEN":
            return self._wgen_period() if self.s["WGEN:OUTP"] else None
        if src == "CHAN2":
            return 1e-3
        if src == "CHAN3":
            return 2e-4
        if src.startswith("DIG"):
            return 2 ** (int(src[3:]) + 1) / POD_CLOCK_HZ
        return None

    def _ideal(self, src: str, t: np.ndarray, rng: np.random.Generator) -> np.ndarray:
        if src == "CHAN1":
            if self.s["WGEN:OUTP"]:
                return self._wgen(t, rng)
            return 1.0 * np.sin(2 * np.pi * 1e3 * t)
        if src == "WGEN":
            return self._wgen(t, rng)
        if src == "CHAN2":
            p = np.mod(t * 1e3 - 0.25, 1.0)
            return 3.3 * _square(p, 0.30, 100e-9 * 1e3)
        if src == "CHAN3":
            return 0.5 * _ramp(np.mod(t * 5e3, 1.0), 0.5)
        if src.startswith("DIG"):
            return 3.3 * ((self._pod(t) >> int(src[3:])) & 1).astype(float)
        return np.zeros_like(t)

    def _trigger_t0(self) -> float | None:
        """Time offset that puts a trigger event at t=0, or None if untriggerable."""
        src = self.s["TRIG:EDGE:SOUR"]
        if src in ("EXT", "LINE"):
            return float(self._rng.uniform(0, 1e-3))
        period = self._period(src)
        if period is None:
            return None
        ts = np.linspace(0, period, 8193)
        v = self._ideal(src, ts, self._rng)
        lvl = self.s["POD1:THR"] if src.startswith("DIG") else self.s["TRIG:EDGE:LEV"]
        slope = self.s["TRIG:EDGE:SLOP"]
        up = np.nonzero((v[:-1] < lvl) & (v[1:] >= lvl))[0]
        dn = np.nonzero((v[:-1] > lvl) & (v[1:] <= lvl))[0]
        cand = {"POS": up, "NEG": dn}.get(slope, np.sort(np.r_[up, dn]))
        if len(cand) == 0:
            return None
        i = int(cand[0])
        frac = (lvl - v[i]) / (v[i + 1] - v[i]) if v[i + 1] != v[i] else 0.0
        return float(ts[i] + frac * (ts[1] - ts[0]))

    def _trigger_possible(self) -> bool:
        return self._trigger_t0() is not None

    def _acquire_now(self, single: bool, force: bool = False) -> None:
        t0 = self._trigger_t0()
        triggered = t0 is not None
        if not triggered:
            if self.s["TRIG:SWE"] == "NORM" and not force:
                if single:
                    self._pending_timeout = True
                    self._running = True  # still waiting for a trigger
                return
            t0 = float(self._rng.uniform(0, 1e-2))  # auto/forced: free-running
        self._acq = {"t0": t0, "seed": int(self._rng.integers(0, 2**31))}
        self._ter = triggered
        if single:
            self._running = False

    def _current_acq(self) -> dict[str, Any]:
        if self._running or self._acq is None:
            self._acquire_now(single=False, force=True)
        return self._acq  # type: ignore[return-value]

    def _window(self) -> tuple[float, float]:
        scale = self.s["TIM:SCAL"]
        ref_div = {"LEFT": 1.0, "CENT": 5.0, "RIGH": 9.0}[self.s["TIM:REF"]]
        return self.s["TIM:POS"] - ref_div * scale, 10.0 * scale

    def _max_points(self) -> int:
        mode = self.s["WAV:POIN:MODE"]
        if mode in ("RAW", "MAX") and not self._running:
            return RAW_MAX_POINTS
        return NORMAL_MAX_POINTS

    def _n_points(self) -> int:
        return int(max(1, min(self.s["WAV:POIN"], self._max_points())))

    def _sample_rate(self) -> float:
        n_on = sum(self.s[f"CHAN{n}:DISP"] for n in range(1, 5))
        max_rate = 2e9 if n_on <= 2 else 1e9
        return float(min(max_rate, RAW_MAX_POINTS / (10.0 * self.s["TIM:SCAL"])))

    def _volts(self, src: str, n: int) -> tuple[np.ndarray, np.ndarray]:
        """Acquired voltage record (with noise/coupling/invert) for a source."""
        acq = self._current_acq()
        start, span = self._window()
        xinc = span / n
        t = start + np.arange(n) * xinc
        rng = np.random.default_rng(acq["seed"] + sum(map(ord, src)))
        v = self._ideal(src, t + acq["t0"], rng)
        if src.startswith("CHAN"):
            scale = self.s[f"{src}:SCAL"]
            if self.s[f"{src}:COUP"] == "AC":
                v = v - np.mean(v)
            sigma = max(1e-3, 0.02 * scale)
            typ = self.s["ACQ:TYPE"]
            if typ == "AVER":
                sigma /= np.sqrt(self.s["ACQ:COUN"])
            elif typ == "HRES":
                sigma /= 2.0
            v = v + sigma * rng.standard_normal(n)
            if self.s[f"{src}:INV"]:
                v = -v
        return t, v

    # ------------------------------------------------------ waveform data

    def _preamble(self) -> dict[str, Any]:
        src = self.s["WAV:SOUR"]
        fmt = self.s["WAV:FORM"]
        n = self._n_points()
        start, span = self._window()
        typ = {"NORM": 0, "PEAK": 1, "AVER": 2, "HRES": 3}[self.s["ACQ:TYPE"]]
        if src == "POD1":
            yinc, yorig, yref = 1.0, 0.0, 0.0
            fmt = "BYTE"
        else:
            scale = self.s[f"{src}:SCAL"] if src.startswith("CHAN") else 1.0
            yorig = self.s[f"{src}:OFFS"] if src.startswith("CHAN") else 0.0
            yinc = scale / 25.0
            yref = 128.0
            if fmt == "WORD":
                yinc /= 256.0
                yref = 32768.0
        return {"format": {"BYTE": 0, "WORD": 1, "ASC": 4}[fmt], "type": typ, "points": n,
                "count": self.s["ACQ:COUN"] if typ == 2 else 1, "xinc": span / n, "xorig": start,
                "xref": 0, "yinc": yinc, "yorig": yorig, "yref": yref}

    def _preamble_str(self) -> str:
        p = self._preamble()
        return (f"{p['format']:+d},{p['type']:+d},{p['points']:+d},{p['count']:+d},"
                f"{p['xinc']:+.6E},{p['xorig']:+.6E},{p['xref']:+d},"
                f"{p['yinc']:+.6E},{p['yorig']:+.6E},{p['yref']:+.0f}")

    def _waveform_bytes(self) -> bytes:
        src = self.s["WAV:SOUR"]
        if src.startswith("CHAN") and not self.s[f"{src}:DISP"]:
            raise SimError(-222, "Data out of range; channel is off")
        if src == "FUNC":
            raise SimError(-221, "Settings conflict; math function off")
        p = self._preamble()
        n = p["points"]
        if src == "POD1":
            acq = self._current_acq()
            start, span = self._window()
            t = start + np.arange(n) * (span / n)
            return self._pod(t + acq["t0"]).tobytes()
        _, v = self._volts(src, n)
        codes = np.round((v - p["yorig"]) / p["yinc"] + p["yref"])
        if p["format"] == 1:
            codes = np.clip(codes, 0, 65535).astype(np.uint16)
            order = "<" if self.s["WAV:BYT"] == "LSBF" else ">"
            return codes.astype(order + "u2").tobytes()
        return np.clip(codes, 0, 255).astype(np.uint8).tobytes()

    # ------------------------------------------------------ measurements

    _MEAS_MAP: dict[str, Callable[[dict], Any]] = {
        "VPP": lambda r: r["vpp"], "VMAX": lambda r: r["vmax"], "VMIN": lambda r: r["vmin"],
        "VTOP": lambda r: r["vtop"], "VBAS": lambda r: r["vbase"], "VAMP": lambda r: r["vamplitude"],
        "VAV": lambda r: r["vavg"], "VRMS": lambda r: r["vrms"], "FREQ": lambda r: r["frequency"],
        "COUN": lambda r: r["frequency"], "PER": lambda r: r["period"], "DUTY": lambda r: r["duty"],
        "NDUT": lambda r: None if r["duty"] is None else 100 - r["duty"],
        "PWID": lambda r: r["pwidth"], "NWID": lambda r: r["nwidth"],
        "RIS": lambda r: r["rise_time"], "FALL": lambda r: r["fall_time"],
        "OVER": lambda r: r["overshoot"], "PRES": lambda r: r["preshoot"],
    }

    def _measure(self, item: str, arg: str) -> str:
        srcs = [canon_token(a) for a in arg.split(",") if a.strip()] or self._meas_src
        if item in ("PHAS", "DEL"):
            if len(srcs) < 2:
                srcs = [srcs[0], "CHAN2"]
            t, va = self._volts(srcs[0], RAW_MAX_POINTS)
            _, vb = self._volts(srcs[1], RAW_MAX_POINTS)
            r = analysis.phase_delay(t, va, vb)
            val = r["phase_deg"] if item == "PHAS" else r["delay"]
        elif item in self._MEAS_MAP:
            t, v = self._volts(srcs[0], RAW_MAX_POINTS)
            val = self._MEAS_MAP[item](analysis.measure_all(t, v))
        else:
            raise SimError(-113, "Undefined header")
        return "+9.9E+37" if val is None else f"{val:+.5E}"

    # ------------------------------------------------------ autoscale

    def _autoscale(self) -> None:
        rng = np.random.default_rng(0)
        t = np.linspace(0, 10e-3, 20001)
        first = None
        for n in range(1, 5):
            src = f"CHAN{n}"
            v = self._ideal(src, t, rng)
            pp = float(np.ptp(v))
            if pp < 0.01:
                self.s[f"{src}:DISP"] = False
                continue
            self.s[f"{src}:DISP"] = True
            self.s[f"{src}:COUP"] = "DC"
            self.s[f"{src}:SCAL"] = _nice_125(pp / 6.0)
            self.s[f"{src}:OFFS"] = float((v.max() + v.min()) / 2)
            if first is None:
                first = (src, float((v.max() + v.min()) / 2))
        if first is not None:
            src, mid = first
            period = self._period(src) or 1e-3
            self.s.update({"TIM:SCAL": _nice_125(2 * period / 10), "TIM:POS": 0.0, "TIM:REF": "CENT",
                           "TRIG:MODE": "EDGE", "TRIG:EDGE:SOUR": src, "TRIG:EDGE:LEV": mid,
                           "TRIG:EDGE:SLOP": "POS", "TRIG:SWE": "AUTO"})
        self._running = True
        self._acq = None

    # ------------------------------------------------------ screenshot

    def _render_png(self, grayscale: bool = False) -> bytes:
        W, H = 800, 480
        ink = self.s["HARD:INKS"]
        bg, grid, axis = ((255, 255, 255), (200, 200, 200), (140, 140, 140)) if ink else \
            ((0, 0, 0), (55, 55, 55), (110, 110, 110))
        img = np.zeros((H, W, 3), dtype=np.uint8)
        img[:] = bg
        for x in range(0, W, 80):
            img[:, x] = grid
        for y in range(0, H, 60):
            img[y, :] = grid
        img[H // 2, :] = axis
        img[:, W // 2] = axis
        colors = {1: (230, 200, 0), 2: (0, 190, 0), 3: (40, 120, 255), 4: (230, 40, 40)}
        for n in range(1, 5):
            src = f"CHAN{n}"
            if not self.s[f"{src}:DISP"]:
                continue
            _, v = self._volts(src, W)
            y = H / 2 - (v - self.s[f"{src}:OFFS"]) / self.s[f"{src}:SCAL"] * (H / 8)
            y = np.clip(np.round(y), 0, H - 1).astype(int)
            for x in range(W):
                y0, y1 = (y[x], y[x]) if x == 0 else sorted((y[x - 1], y[x]))
                img[y0:y1 + 1, x] = colors[n]
        if grayscale:
            g = (img @ np.array([0.299, 0.587, 0.114])).astype(np.uint8)
            img = np.stack([g, g, g], axis=-1)
        return _png_encode(img)


def _png_encode(img: np.ndarray) -> bytes:
    h, w, _ = img.shape
    raw = b"".join(b"\x00" + img[r].tobytes() for r in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
