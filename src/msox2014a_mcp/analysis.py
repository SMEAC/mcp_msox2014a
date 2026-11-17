"""Host-side waveform analysis: amplitude/timing measurements, FFT, decimation.

These run on captured sample arrays and complement the scope's own
``:MEASure`` subsystem (which works on the full acquisition record inside the
instrument). All functions are pure numpy and return plain Python types.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np


# --------------------------------------------------------------------------
# Levels
# --------------------------------------------------------------------------

def top_base(v: np.ndarray) -> tuple[float, float]:
    """Estimate top/base levels with the histogram-mode method.

    For signals with flat tops (square/pulse) this returns the settled levels;
    for signals without plateaus (sine/triangle) it falls back to max/min,
    matching the behaviour of InfiniiVision VTOP/VBASe.
    """
    vmin, vmax = float(np.min(v)), float(np.max(v))
    if vmax - vmin <= 0:
        return vmax, vmin
    hist, edges = np.histogram(v, bins=256, range=(vmin, vmax))
    centers = (edges[:-1] + edges[1:]) / 2
    half = len(hist) // 2
    lo_i = int(np.argmax(hist[:half]))
    hi_i = half + int(np.argmax(hist[half:]))
    # A plateau must hold a meaningful share of the samples.
    thresh = 0.05 * len(v)
    base = float(centers[lo_i]) if hist[lo_i] >= thresh else vmin
    top = float(centers[hi_i]) if hist[hi_i] >= thresh else vmax
    return top, base


# --------------------------------------------------------------------------
# Edge detection
# --------------------------------------------------------------------------

def _edges(t: np.ndarray, v: np.ndarray, level: float, hyst: float) -> tuple[list[float], list[float]]:
    """Return (rising, falling) crossing times of ``level`` using hysteresis."""
    state = np.where(v > level + hyst, 1, np.where(v < level - hyst, -1, 0))
    idx = np.where(state != 0, np.arange(len(state)), 0)
    np.maximum.accumulate(idx, out=idx)
    ff = state[idx]
    # ff[0] may still be 0 if the record starts inside the band.
    change = np.nonzero((ff[1:] != ff[:-1]) & (ff[:-1] != 0))[0] + 1
    rising, falling = [], []
    for k in change:
        up = ff[k] == 1
        # Walk back to the actual crossing of `level`.
        j = k
        if up:
            while j > 0 and v[j - 1] >= level:
                j -= 1
        else:
            while j > 0 and v[j - 1] <= level:
                j -= 1
        j = max(j, 1)
        v0, v1 = v[j - 1], v[j]
        frac = 0.0 if v1 == v0 else (level - v0) / (v1 - v0)
        tc = float(t[j - 1] + frac * (t[j] - t[j - 1]))
        (rising if up else falling).append(tc)
    return rising, falling


def _crossing_time(t, v, start: int, level: float, direction: int, forward: bool) -> float | None:
    """Find time where v crosses `level` starting from index `start`."""
    n = len(v)
    i = start
    step = 1 if forward else -1
    while 0 < i < n - 1:
        a, b = (v[i], v[i + step])
        if (direction > 0 and ((a < level <= b) or (b < level <= a))) or (
            direction < 0 and ((a > level >= b) or (b > level >= a))
        ):
            frac = 0.0 if b == a else (level - a) / (b - a)
            return float(t[i] + frac * (t[i + step] - t[i]))
        i += step
    return None


def _transition_times(t, v, edges: list[float], lo: float, hi: float, rising: bool) -> list[float]:
    out = []
    dt = t[1] - t[0]
    for te in edges:
        k = int(np.clip(round((te - t[0]) / dt), 1, len(t) - 2))
        if rising:
            t_lo = _crossing_time(t, v, k, lo, +1, forward=False)
            t_hi = _crossing_time(t, v, k, hi, +1, forward=True)
        else:
            t_hi = _crossing_time(t, v, k, hi, -1, forward=False)
            t_lo = _crossing_time(t, v, k, lo, -1, forward=True)
        if t_lo is None or t_hi is None:
            continue
        d = (t_hi - t_lo) if rising else (t_lo - t_hi)
        if d > 0:
            out.append(d)
    return out


# --------------------------------------------------------------------------
# Measurements
# --------------------------------------------------------------------------

MEASUREMENT_NAMES = (
    "vpp", "vmax", "vmin", "vtop", "vbase", "vamplitude", "vavg", "vrms", "vrms_ac",
    "frequency", "period", "duty", "pwidth", "nwidth", "rise_time", "fall_time",
    "overshoot", "preshoot", "edge_count", "period_jitter_pct",
)

#: Edge-interval std/mean above which a signal is treated as aperiodic.
MAX_PERIOD_JITTER = 0.25
#: Max edges examined for rise/fall time averaging.
MAX_EDGES = 200


def measure_all(t: np.ndarray, v: np.ndarray) -> dict[str, Any]:
    """Compute the standard set of measurements on one waveform."""
    t = np.asarray(t, dtype=float)
    v = np.asarray(v, dtype=float)
    res: dict[str, Any] = {k: None for k in MEASUREMENT_NAMES}
    if len(v) < 4:
        return res
    vmax, vmin = float(np.max(v)), float(np.min(v))
    top, base = top_base(v)
    amp = top - base
    mean = float(np.mean(v))
    res.update(
        vpp=vmax - vmin,
        vmax=vmax,
        vmin=vmin,
        vtop=top,
        vbase=base,
        vamplitude=amp,
        vavg=mean,
        vrms=float(np.sqrt(np.mean(v**2))),
        vrms_ac=float(np.std(v)),
    )
    if amp <= 0:
        res["edge_count"] = 0
        return res
    res["overshoot"] = 100.0 * (vmax - top) / amp
    res["preshoot"] = 100.0 * (base - vmin) / amp

    mid = (top + base) / 2
    rising_l, falling_l = _edges(t, v, mid, 0.1 * amp)
    rising, falling = np.asarray(rising_l), np.asarray(falling_l)
    res["edge_count"] = len(rising) + len(falling)

    ref = rising if len(rising) >= 2 else falling
    if len(ref) >= 2:
        d = np.diff(ref)
        period = float(np.mean(d))
        jitter = float(np.std(d) / period) if period > 0 else float("inf")
        res["period_jitter_pct"] = 100.0 * jitter
        if period > 0 and jitter <= MAX_PERIOD_JITTER:
            res["period"] = period
            res["frequency"] = 1.0 / period
            if len(rising) >= 2 and len(falling):
                # Positive width: each rise -> next fall within one period
                idx = np.searchsorted(falling, rising, side="right")
                ok = idx < len(falling)
                w = falling[idx[ok]] - rising[ok]
                w = w[w < period]
                if len(w):
                    res["pwidth"] = float(np.mean(w))
                    res["nwidth"] = period - res["pwidth"]
                    res["duty"] = 100.0 * res["pwidth"] / period
        else:
            res["note"] = "Edge intervals are irregular (noise or aperiodic signal); timing not reported"
            return res

    lo, hi = base + 0.1 * amp, base + 0.9 * amp
    rt = _transition_times(t, v, list(rising[:MAX_EDGES]), lo, hi, rising=True)
    ft = _transition_times(t, v, list(falling[:MAX_EDGES]), lo, hi, rising=False)
    res["rise_time"] = float(np.mean(rt)) if rt else None
    res["fall_time"] = float(np.mean(ft)) if ft else None
    return res


def phase_delay(t: np.ndarray, va: np.ndarray, vb: np.ndarray) -> dict[str, float | None]:
    """Delay and phase of waveform B relative to A (rising mid-level edges)."""
    out: dict[str, float | None] = {"delay": None, "phase_deg": None, "period": None}
    ta, ba = top_base(va)
    tb, bb = top_base(vb)
    ra, _ = _edges(t, va, (ta + ba) / 2, 0.1 * (ta - ba))
    rb, _ = _edges(t, vb, (tb + bb) / 2, 0.1 * (tb - bb))
    if len(ra) < 2 or not rb:
        return out
    period = float(np.mean(np.diff(ra)))
    a0 = ra[0]
    after = [x for x in rb if x >= a0 - period / 2]
    if not after:
        return out
    d = after[0] - a0
    ph = (d / period) * 360.0
    ph = (ph + 180.0) % 360.0 - 180.0
    out.update(delay=float(d), phase_deg=float(ph), period=period)
    return out


# --------------------------------------------------------------------------
# FFT
# --------------------------------------------------------------------------

_WINDOWS = {
    "hann": np.hanning,
    "hamming": np.hamming,
    "blackman": np.blackman,
    "rectangular": np.ones,
    "flattop": None,
}


def _flattop(n: int) -> np.ndarray:
    a = [0.21557895, 0.41663158, 0.277263158, 0.083578947, 0.006947368]
    k = np.arange(n) / (n - 1)
    return sum(((-1) ** i) * a[i] * np.cos(2 * np.pi * i * k) for i in range(5))


def spectrum(t: np.ndarray, v: np.ndarray, window: str = "hann") -> tuple[np.ndarray, np.ndarray]:
    """Return (freqs, peak-amplitude volts) single-sided, window-corrected."""
    v = np.asarray(v, dtype=float)
    n = len(v)
    dt = float(t[1] - t[0])
    w = _flattop(n) if window == "flattop" else _WINDOWS[window](n)
    x = np.fft.rfft(v * w)
    mag = np.abs(x) / np.sum(w)
    mag[1:] *= 2.0
    f = np.fft.rfftfreq(n, dt)
    return f, mag


def fft_analysis(
    t: np.ndarray,
    v: np.ndarray,
    window: str = "hann",
    n_peaks: int = 8,
    max_harmonics: int = 10,
) -> dict[str, Any]:
    """FFT with peak list, fundamental, THD and noise floor."""
    if window not in _WINDOWS:
        raise ValueError(f"window must be one of {list(_WINDOWS)}")
    f, mag = spectrum(t, v, window)
    df = float(f[1] - f[0]) if len(f) > 1 else 0.0
    db = 20 * np.log10(np.maximum(mag / math.sqrt(2), 1e-15))  # dBV (rms)

    # local maxima, excluding DC region
    m = mag.copy()
    m[: 1 if window == "rectangular" else 2] = 0  # DC and its window leakage
    is_peak = np.r_[False, (m[1:-1] > m[:-2]) & (m[1:-1] >= m[2:]), False]
    pk = np.nonzero(is_peak)[0]
    pk = pk[np.argsort(m[pk])[::-1]][:n_peaks]
    peaks = [
        {"freq_hz": float(f[i]), "amplitude_v": float(mag[i]), "dbv": float(db[i])}
        for i in sorted(pk, key=lambda i: -mag[i])
    ]

    result: dict[str, Any] = {
        "window": window,
        "bin_width_hz": df,
        "nyquist_hz": float(f[-1]) if len(f) else 0.0,
        "dc_v": float(mag[0]),
        "noise_floor_dbv": float(np.median(db[3:])) if len(db) > 3 else None,
        "peaks": peaks,
        "fundamental_hz": None,
        "thd_percent": None,
        "harmonics": [],
    }
    if not peaks:
        return result
    i0 = int(pk[0])
    f0, a0 = float(f[i0]), float(mag[i0])
    result["fundamental_hz"] = f0
    if i0 < 8:
        result["warning"] = (f"Only ~{i0} cycles in the record; frequency resolution is "
                             f"{df:.4g} Hz. Increase time/div for a finer spectrum.")
    harm = []
    for k in range(2, max_harmonics + 1):
        fk = k * f0
        if fk > f[-1]:
            break
        c = int(round(fk / df))
        lo, hi = max(c - 3, 0), min(c + 4, len(mag))
        j = lo + int(np.argmax(mag[lo:hi]))
        harm.append({"n": k, "freq_hz": float(f[j]), "amplitude_v": float(mag[j]),
                     "dbc": float(20 * np.log10(max(mag[j], 1e-15) / a0))})
    result["harmonics"] = harm
    if harm and a0 > 0:
        result["thd_percent"] = 100.0 * math.sqrt(sum(h["amplitude_v"] ** 2 for h in harm)) / a0
    return result


def spectrum_preview(t, v, window="hann", max_points=500) -> dict[str, list[float]]:
    """Decimated spectrum (max-hold per bin group) in dBV for plotting."""
    f, mag = spectrum(t, v, window)
    db = 20 * np.log10(np.maximum(mag / math.sqrt(2), 1e-15))
    if len(f) > max_points:
        g = int(math.ceil(len(f) / max_points))
        n = (len(f) // g) * g
        f = f[:n].reshape(-1, g)[:, 0]
        db = db[:n].reshape(-1, g).max(axis=1)
    return {"freq_hz": [float(x) for x in f], "dbv": [round(float(x), 2) for x in db]}


# --------------------------------------------------------------------------
# Decimation for previews
# --------------------------------------------------------------------------

def decimate_minmax(t: np.ndarray, v: np.ndarray, max_points: int) -> tuple[np.ndarray, np.ndarray]:
    """Min/max decimation that preserves peaks (like a scope display)."""
    n = len(v)
    if n <= max_points or max_points < 4:
        return t, v
    buckets = max_points // 2
    seg = n // buckets
    m = buckets * seg
    vv = v[:m].reshape(buckets, seg)
    tt = t[:m].reshape(buckets, seg)
    imin = np.argmin(vv, axis=1)
    imax = np.argmax(vv, axis=1)
    first = np.minimum(imin, imax)
    second = np.maximum(imin, imax)
    rows = np.arange(buckets)
    t_out = np.column_stack([tt[rows, first], tt[rows, second]]).ravel()
    v_out = np.column_stack([vv[rows, first], vv[rows, second]]).ravel()
    return t_out, v_out
