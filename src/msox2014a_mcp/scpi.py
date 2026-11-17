"""SCPI helpers: mnemonic canonicalisation, source naming and response parsing.

Keysight/Agilent InfiniiVision instruments accept both the long form
(``:CHANnel1:SCALe``) and the short form (``:CHAN1:SCAL``) of every mnemonic.
The helpers here reduce any accepted spelling to the upper-case short form so
that headers can be compared, and turn friendly source names ("ch1", "d3",
"wgen") into the canonical source mnemonics the scope expects.
"""

from __future__ import annotations

import re

#: Long-form mnemonics (upper-case letters = short form) used by the driver
#: and understood by the simulator.
MNEMONICS = """
ACQuire AC ALTernate AMPLitude ASCii AUToscale AUTO AVERage BASE BWLimit BYTE BYTeorder
CENTer CHANnel CLEar CMOS COLor CONDition COUNt COUPling DATA DC DCYCle DELay DIGital DIGitize
DISPlay DUTYcycle ECL EDGE EITHer ERRor EXTernal FALLtime FIFTy FORCe FORMat FREQuency
FUNCtion GLITch HARDcopy HFReject HOLDoff HRESolution IDN INKSaver INVert LABel LEFT LEVel
LFReject LINE LOAD LSBFirst MAIN MAXimum MEASure MODE MSBFirst NDUTy NEGative NOISe NORMal
NREJect NWIDth OFFSet ONEMeg OPC OPERegister OPT OUTPut OVERshoot PATTern PEAK PERiod PHASe
POD POINts POSition POSitive PREamble PREShoot PROBe PULSe PWIDth RAMP RANGe RAW RCL
REFerence RIGHt RISetime ROLL RST RUN SAV SCALe SETup SINGle SINusoid SLOPe SOURce SQUare
SRATe STOP SWEep SYMMetry SYSTem TER THReshold TIMebase TRIGger TTL TV TYPE UNSigned VAMPlitude
VAVerage VBASe VMAX VMIN VOLTage VPP VRMS VTOP WAVeform WGEN WIDTh WINDow WORD XY CLS
""".split()


def _short(mnemonic: str) -> str:
    short = "".join(c for c in mnemonic if c.isupper() or c.isdigit())
    return short or mnemonic.upper()


_LOOKUP: dict[str, str] = {}
for _m in MNEMONICS:
    _LOOKUP[_m.upper()] = _short(_m)
    _LOOKUP[_short(_m)] = _short(_m)

_TOKEN_RE = re.compile(r"^([*A-Za-z]+?)(\d*)$")


def canon_token(token: str) -> str:
    """Canonicalise one header node or enum value: ``Channel1`` -> ``CHAN1``."""
    token = token.strip()
    m = _TOKEN_RE.match(token)
    if not m:
        return token.upper()
    alpha, digits = m.groups()
    return _LOOKUP.get(alpha.upper(), alpha.upper()) + digits


def canon_header(header: str) -> str:
    """Canonicalise a full header: ``:TRIGger:EDGE:LEVel?`` -> ``TRIG:EDGE:LEV?``."""
    header = header.strip()
    is_query = header.endswith("?")
    if is_query:
        header = header[:-1]
    if header.startswith("*"):
        out = header.upper()
    else:
        out = ":".join(canon_token(t) for t in header.lstrip(":").split(":") if t)
    return out + ("?" if is_query else "")


# --------------------------------------------------------------------------
# Friendly source names
# --------------------------------------------------------------------------

ANALOG_CHANNELS = (1, 2, 3, 4)
DIGITAL_BITS = tuple(range(8))


def source_name(src: str | int) -> str:
    """Map a friendly source name to the scope's long-form mnemonic.

    Accepts e.g. ``1``, ``"ch2"``, ``"CHAN3"``, ``"channel4"``, ``"d5"``,
    ``"DIG5"``, ``"pod1"``, ``"ext"``, ``"line"``, ``"wgen"``, ``"math"``.
    """
    s = str(src).strip().upper().replace(" ", "")
    if s.isdigit():
        n = int(s)
        if n in ANALOG_CHANNELS:
            return f"CHANnel{n}"
        raise ValueError(f"Analog channel must be 1-4, got {n}")
    m = re.match(r"^(CHANNEL|CHAN|CH|C)(\d)$", s)
    if m:
        n = int(m.group(2))
        if n not in ANALOG_CHANNELS:
            raise ValueError(f"Analog channel must be 1-4, got {n}")
        return f"CHANnel{n}"
    m = re.match(r"^(DIGITAL|DIG|D)(\d)$", s)
    if m:
        n = int(m.group(2))
        if n not in DIGITAL_BITS:
            raise ValueError(f"Digital channel must be D0-D7, got D{n}")
        return f"DIGital{n}"
    if s in ("POD", "POD1", "DIGITAL", "LOGIC"):
        return "POD1"
    if s in ("EXT", "EXTERNAL"):
        return "EXTernal"
    if s == "LINE":
        return "LINE"
    if s in ("WGEN", "WAVEGEN"):
        return "WGEN"
    if s in ("MATH", "FUNC", "FUNCTION"):
        return "FUNCtion"
    raise ValueError(f"Unknown source '{src}'")


def friendly_source(mnemonic: str) -> str:
    """Inverse of :func:`source_name`: ``CHAN1`` -> ``CH1``, ``DIG3`` -> ``D3``."""
    c = canon_token(mnemonic)
    if c.startswith("CHAN"):
        return "CH" + c[4:]
    if c.startswith("DIG"):
        return "D" + c[3:]
    if c == "EXT":
        return "EXT"
    if c == "FUNC":
        return "MATH"
    return c


# --------------------------------------------------------------------------
# Response parsing
# --------------------------------------------------------------------------

#: Value returned by InfiniiVision measurements that could not be made.
INVALID_MEASUREMENT = 9.9e37


def parse_float(resp: str) -> float | None:
    """Parse a numeric response; returns None for 9.9E+37 (measurement invalid)."""
    v = float(resp.strip())
    if abs(v) >= INVALID_MEASUREMENT * 0.99:
        return None
    return v


def parse_bool(resp: str) -> bool:
    return resp.strip().upper() in ("1", "+1", "ON")


def parse_str(resp: str) -> str:
    return resp.strip().strip('"')


def fmt_bool(v: bool) -> str:
    return "1" if v else "0"


def fmt_float(v: float) -> str:
    return f"{float(v):+.6E}"
