"""A tiny in-memory stand-in for the scope, for development without hardware.

It remembers settings that are written, answers the queries the driver uses, and
produces a 1 kHz sine on every displayed channel (amplitude = channel number volts,
phase = -30 deg per channel, i.e. CH2 lags CH1 by 30 deg).
"""

from __future__ import annotations

import math
import re
import struct
import zlib

_DEFAULTS = {
    ":TIMebase:SCALe": "1.0E-04",
    ":TIMebase:POSition": "0.0E+00",
    ":TRIGger:MODE": "EDGE",
    ":TRIGger:EDGE:SOURce": "CHAN1",
    ":TRIGger:EDGE:LEVel": "0.0E+00",
    ":TRIGger:EDGE:SLOPe": "POS",
    ":TRIGger:SWEep": "AUTO",
    ":WAVeform:POINts": "1000",
    ":ACQuire:TYPE": "NORM",
    ":ACQuire:COUNt": "8",
    # waveform generator (replies in the scope's short form)
    ":WGEN:FUNCtion": "SIN",
    ":WGEN:FREQuency": "+1.0000E+03",
    ":WGEN:VOLTage": "+500.0E-03",
    ":WGEN:VOLTage:OFFSet": "+0.0E+00",
    ":WGEN:OUTPut": "0",
    ":WGEN:OUTPut:LOAD": "ONEM",
    ":WGEN:FUNCtion:SQUare:DCYCle": "50",
    ":WGEN:FUNCtion:RAMP:SYMMetry": "100",
    ":WGEN:FUNCtion:PULSe:WIDTh": "+500.0E-06",
    ":WGEN:MODulation:STATe": "0",
    ":WGEN:MODulation:TYPE": "AM",
    ":WGEN:MODulation:FUNCtion": "SIN",
    ":WGEN:MODulation:AM:DEPTh": "100",
    ":WGEN:MODulation:AM:FREQuency": "+100E+00",
    ":WGEN:MODulation:FM:FREQuency": "+100E+00",
    ":WGEN:MODulation:FM:DEViation": "+1.0E+03",
    ":WGEN:MODulation:FSKey:FREQuency": "+100E+00",
    ":WGEN:MODulation:FSKey:RATE": "+10E+00",
}
for _ch in range(1, 5):
    _DEFAULTS.update({
        f":CHANnel{_ch}:DISPlay": "1" if _ch == 1 else "0",
        f":CHANnel{_ch}:SCALe": "5.0E-01",
        f":CHANnel{_ch}:OFFSet": "0.0E+00",
        f":CHANnel{_ch}:COUPling": "DC",
        f":CHANnel{_ch}:PROBe": "1.0E+00",
        f":CHANnel{_ch}:BWLimit": "0",
    })

FREQ = 1000.0
INVALID = "9.9E+37"
PHASE_STEP_DEG = -30.0
_LABELS = {"FREQUENCY": "Frequency", "VPP": "Pk-Pk", "PHASE": "Phase", "DELAY": "Delay"}


def _tiny_png() -> bytes:
    """A valid 1x1 grey PNG."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00\x80")) + chunk(b"IEND", b"")


class SimulatedTransport:
    resource = "SIM"

    def __init__(self) -> None:
        self.state = dict(_DEFAULTS)
        self.running = True
        self.log: list[str] = []
        self.displayed: list[str] = []  # installed on-screen measurement commands

    # -- helpers ----------------------------------------------------------
    def _amp(self, ch: int) -> float:
        return float(ch)

    @staticmethod
    def _phase_deg(ch: int) -> float:
        return (ch - 1) * PHASE_STEP_DEG

    def _displayed(self, ch: int) -> bool:
        return self.state[f":CHANnel{ch}:DISPlay"] == "1"

    def _wave_channel(self) -> int:
        src = self.state.get(":WAVeform:SOURce", "CHANnel1")
        return int(src[-1])

    def _wave_params(self) -> tuple[int, float, float]:
        n = int(float(self.state[":WAVeform:POINts"]))
        span = 10 * float(self.state[":TIMebase:SCALe"])
        xinc = span / n
        xorg = float(self.state[":TIMebase:POSition"]) - span / 2
        return n, xinc, xorg

    def _scale(self, ch: int) -> tuple[float, float]:
        """(yincrement, yorigin) mapping bytes 0..255 onto 8 divisions around offset."""
        vdiv = float(self.state[f":CHANnel{ch}:SCALe"])
        return 8 * vdiv / 256, float(self.state[f":CHANnel{ch}:OFFSet"])

    # -- Transport interface ---------------------------------------------
    def write(self, cmd: str) -> None:
        self.log.append(cmd)
        cmd = cmd.strip()
        if cmd in ("*RST",):
            self.state = dict(_DEFAULTS)
            self.running = True
        elif cmd in (":RUN",):
            self.running = True
        elif cmd in (":STOP", ":SINGle"):
            self.running = False
        elif cmd == ":MEASure:CLEar":
            self.displayed.clear()
        elif cmd.startswith(":MEASure:") and not cmd.startswith(":MEASure:STATistics") and " " in cmd:
            self.displayed = (self.displayed + [cmd])[-4:]
        elif " " in cmd:
            header, value = cmd.split(" ", 1)
            self.state[header] = value.strip()

    def query(self, cmd: str) -> str:
        self.log.append(cmd)
        cmd = cmd.strip()
        if cmd == "*IDN?":
            return "KEYSIGHT TECHNOLOGIES,MSO-X 2024A,SIM00000001,02.65.2021030800"
        if cmd == "*OPC?":
            return "1"
        if cmd == ":SYSTem:ERRor?":
            return '+0,"No error"'
        if cmd == ":OPERegister:CONDition?":
            return "+8" if self.running else "+0"
        if cmd == ":WAVeform:PREamble?":
            ch = self._wave_channel()
            n, xinc, xorg = self._wave_params()
            yinc, yorg = self._scale(ch)
            return f"+0,+0,+{n},+1,{xinc:E},{xorg:E},+0,{yinc:E},{yorg:E},+128"
        if cmd == ":MEASure:RESults?":
            out = []
            for c in self.displayed:
                header, args = c.split(" ", 1)
                name = header.split(":")[-1].upper()
                chans = re.findall(r"CHANnel(\d)", args)
                label = _LABELS.get(name, name.title())
                label += f"({chans[0]})" if len(chans) == 1 else (f"({chans[0]}-{chans[1]})" if name == "PHASE" else f"({chans[0]}R-{chans[1]}R)")
                out += [label, self._measure_args(name, args)]
            return ",".join(out)
        m = re.match(r":MEASure:(\w+)\? (.*)$", cmd)
        if m:
            return self._measure_args(m.group(1).upper(), m.group(2))
        if cmd.endswith("?") and cmd[:-1] in self.state:
            return self.state[cmd[:-1]]
        raise ValueError(f"simulator: unsupported query {cmd!r}")

    def query_block(self, cmd: str) -> bytes:
        self.log.append(cmd)
        if cmd.startswith(":DISPlay:DATA?"):
            return _tiny_png()
        if cmd == ":WAVeform:DATA?":
            ch = self._wave_channel()
            n, xinc, xorg = self._wave_params()
            yinc, yorg = self._scale(ch)
            amp = self._amp(ch)
            out = bytearray()
            for i in range(n):
                v = amp * math.sin(2 * math.pi * FREQ * (xorg + i * xinc) + math.radians(self._phase_deg(ch)))
                out.append(max(0, min(255, round((v - yorg) / yinc + 128))))
            return bytes(out)
        raise ValueError(f"simulator: unsupported block query {cmd!r}")

    def close(self) -> None:
        pass

    def _measure_args(self, name: str, args: str) -> str:
        chans = [int(c) for c in re.findall(r"CHANnel(\d)", args)]
        if name in ("PHASE", "DELAY"):
            src, ref = chans
            if not (self._displayed(src) and self._displayed(ref)):
                return INVALID
            lead = self._phase_deg(src) - self._phase_deg(ref)  # > 0: src leads ref
            return f"{lead:E}" if name == "PHASE" else f"{lead / 360 / FREQ:E}"
        return self._measure(name, chans[0])

    def _measure(self, name: str, ch: int) -> str:
        if not self._displayed(ch):
            return INVALID
        a = self._amp(ch)
        values = {
            "FREQUENCY": FREQ, "PERIOD": 1 / FREQ,
            "VPP": 2 * a, "VMAX": a, "VMIN": -a, "VAMPLITUDE": 2 * a,
            "VTOP": a, "VBASE": -a, "VAVERAGE": 0.0, "VRMS": a / math.sqrt(2),
            "DUTYCYCLE": 50.0, "PWIDTH": 0.5 / FREQ, "NWIDTH": 0.5 / FREQ,
            "RISETIME": 0.295 / FREQ, "FALLTIME": 0.295 / FREQ,
            "OVERSHOOT": 0.0, "PRESHOOT": 0.0,
        }
        v = values.get(name)
        return INVALID if v is None else f"{v:E}"
