"""Driver + analysis tests against the built-in simulator."""

import numpy as np
import pytest

from msox2014a_mcp import analysis
from msox2014a_mcp.driver import MSOX2014A
from msox2014a_mcp.scpi import canon_header, source_name
from msox2014a_mcp.simulator import SimulatedTransport


@pytest.fixture
def scope():
    return MSOX2014A(SimulatedTransport(seed=1))


def test_canon_header():
    assert canon_header(":TRIGger:EDGE:LEVel?") == "TRIG:EDGE:LEV?"
    assert canon_header(":chan1:scal") == "CHAN1:SCAL"
    assert canon_header(":CHANNEL2:OFFSET") == "CHAN2:OFFS"
    assert canon_header("*idn?") == "*IDN?"


@pytest.mark.parametrize("given,expected", [
    (1, "CHANnel1"), ("ch3", "CHANnel3"), ("CHANNEL4", "CHANnel4"), ("d5", "DIGital5"),
    ("ext", "EXTernal"), ("wgen", "WGEN"), ("pod1", "POD1"),
])
def test_source_name(given, expected):
    assert source_name(given) == expected


def test_source_name_rejects_bad():
    with pytest.raises(ValueError):
        source_name("ch9")


def test_identify(scope):
    idn = scope.identify()
    assert idn["model"] == "MSO-X 2014A"


def test_channel_roundtrip(scope):
    res = scope.set_channel(2, display=True, scale=0.5, offset=0.25, coupling="AC", label="VOUT")
    assert res["scale_v_per_div"] == pytest.approx(0.5)
    assert res["offset_v"] == pytest.approx(0.25)
    assert res["coupling"] == "AC"
    assert res["label"] == "VOUT"
    assert res["range_v"] == pytest.approx(4.0)
    assert scope.errors() == []


def test_short_form_scpi_accepted(scope):
    scope.write(":CHAN3:SCAL 2")
    assert float(scope.query(":CHANnel3:SCALe?")) == 2.0


def test_bad_command_logs_error(scope):
    scope.write(":BOGUS:CMD 1")
    errs = scope.errors()
    assert errs and errs[0].startswith("-113")


def test_capture_and_measure(scope):
    scope.autoscale()
    cap = scope.capture([1, 2], points=20000)
    ch1, ch2 = cap.traces["CH1"], cap.traces["CH2"]
    m1 = analysis.measure_all(ch1.t, ch1.y)
    m2 = analysis.measure_all(ch2.t, ch2.y)
    assert m1["frequency"] == pytest.approx(1000, rel=0.01)
    assert m1["vpp"] == pytest.approx(2.0, rel=0.1)
    assert m2["duty"] == pytest.approx(30, abs=1)
    assert m2["vamplitude"] == pytest.approx(3.3, rel=0.05)
    ph = analysis.phase_delay(ch1.t, ch1.y, ch2.y)
    assert ph["phase_deg"] == pytest.approx(90, abs=3)
    assert not scope.is_running()  # :DIGitize leaves the scope stopped


def test_trigger_alignment(scope):
    scope.autoscale()
    scope.set_edge_trigger(source=1, level=0.5, slope="rising")
    cap = scope.capture([1], points=10000)
    tr = cap.traces["CH1"]
    i0 = int(np.argmin(np.abs(tr.t)))
    assert tr.y[i0] == pytest.approx(0.5, abs=0.1)
    assert tr.y[i0 + 50] > tr.y[i0 - 50]


def test_trigger_timeout(scope):
    scope.set_edge_trigger(source=1, level=5.0, sweep="normal")
    with pytest.raises(TimeoutError):
        scope.capture([1])
    assert scope.errors() == []


def test_scope_side_measurements(scope):
    scope.autoscale()
    assert scope.measure("frequency", 2) == pytest.approx(1000, rel=0.01)
    assert scope.measure("duty", 2) == pytest.approx(30, abs=1)
    assert scope.measure("frequency", 4) is None  # unconnected -> 9.9E+37


def test_wavegen_loopback(scope):
    scope.set_wavegen(function="square", frequency=20e3, amplitude=2, duty_cycle=25, output=True)
    scope.set_timebase(scale=20e-6)
    scope.set_channel(1, scale=0.5)
    cap = scope.capture([1], points=10000)
    m = analysis.measure_all(cap.traces["CH1"].t, cap.traces["CH1"].y)
    assert m["frequency"] == pytest.approx(20e3, rel=0.01)
    assert m["duty"] == pytest.approx(25, abs=1)
    wg = scope.get_wavegen()
    assert wg["function"] == "SQU" and wg["output"] is True


def test_digital_capture(scope):
    scope.set_timebase(scale=1e-3)
    cap = scope.capture([], digital=True, points=10000)
    pod = cap.traces["POD1"]
    d0 = pod.bit(0).astype(float)
    m = analysis.measure_all(pod.t, d0)
    assert m["frequency"] == pytest.approx(4000, rel=0.02)


def test_word_format_higher_resolution(scope):
    scope.autoscale()
    scope.set_acquire("average", 64)
    cap = scope.capture([1], points=5000, fmt="WORD")
    assert cap.traces["CH1"].preamble.format == 1
    assert len(np.unique(cap.traces["CH1"].y)) > 256


def test_raw_points_when_stopped(scope):
    scope.autoscale()
    cap = scope.capture([1], points=100000, points_mode="raw")
    assert len(cap.traces["CH1"].t) == 100000


def test_screenshot_png(scope):
    png = scope.screenshot()
    assert png.startswith(b"\x89PNG")


def test_setup_save_recall(scope):
    scope.set_channel(1, scale=0.2)
    blob = scope.get_setup_blob()
    scope.save_setup_slot(3)
    scope.set_channel(1, scale=5)
    scope.recall_setup_slot(3)
    assert scope.get_channel(1)["scale_v_per_div"] == pytest.approx(0.2)
    scope.set_channel(1, scale=5)
    scope.set_setup_blob(blob)
    assert scope.get_channel(1)["scale_v_per_div"] == pytest.approx(0.2)


def test_fft_triangle_odd_harmonics(scope):
    scope.set_timebase(scale=1e-3)
    scope.set_channel(3, display=True, scale=0.2)
    cap = scope.capture([3], points=50000)
    tr = cap.traces["CH3"]
    res = analysis.fft_analysis(tr.t, tr.y, window="blackman")
    assert res["fundamental_hz"] == pytest.approx(5000, rel=0.01)
    h3 = next(h for h in res["harmonics"] if h["n"] == 3)
    assert h3["dbc"] == pytest.approx(-19.1, abs=1.5)  # triangle: 1/9 -> -19.1 dB


def test_decimate_minmax_preserves_extremes():
    t = np.linspace(0, 1, 10000)
    v = np.sin(2 * np.pi * 5 * t)
    v[1234] = 5.0
    td, vd = analysis.decimate_minmax(t, v, 200)
    assert len(vd) <= 200
    assert vd.max() == 5.0
