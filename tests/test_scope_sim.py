import math

import pytest

from msox2024a_mcp.scope import Scope
from msox2024a_mcp.simulator import SimulatedTransport


@pytest.fixture
def sim():
    t = SimulatedTransport()
    return Scope(t), t


def test_identify(sim):
    s, _ = sim
    assert s.identify()["model"] == "MSO-X 2024A"


def test_configure_channel_sends_expected_scpi(sim):
    s, t = sim
    s.configure_channel(2, display=True, scale=0.2, coupling="ac", probe=10)
    assert ":CHANnel2:PROBe 10" in t.log
    assert ":CHANnel2:COUPling AC" in t.log
    st = s.channel_settings(2)
    assert st["display"] and st["scale_v_per_div"] == 0.2 and st["coupling"] == "AC"


@pytest.mark.parametrize("kwargs", [{"coupling": "GND"}, {"probe": 3}, {"scale": -1}])
def test_configure_channel_rejects_bad_values(sim, kwargs):
    s, _ = sim
    with pytest.raises(ValueError):
        s.configure_channel(1, **kwargs)


def test_bad_channel(sim):
    with pytest.raises(ValueError):
        sim[0].measure(5, ["vpp"])


def test_trigger(sim):
    s, t = sim
    s.set_edge_trigger(source="chan2", level=0.5, slope="falling", sweep="normal")
    assert ":TRIGger:EDGE:SOURce CHANnel2" in t.log
    assert ":TRIGger:EDGE:SLOPe NEGative" in t.log
    assert ":TRIGger:SWEep NORMal" in t.log


def test_measure_valid_and_invalid(sim):
    s, _ = sim
    m = s.measure(1, ["frequency", "vpp", "vrms"])
    assert m["frequency"]["value"] == pytest.approx(1000)
    assert m["vpp"]["value"] == pytest.approx(2.0)
    assert m["vrms"]["value"] == pytest.approx(1 / math.sqrt(2))
    # channel 3 is off in the simulator -> scope returns 9.9E37 -> None
    assert s.measure(3, ["vpp"])["vpp"]["value"] is None


def test_run_state(sim):
    s, _ = sim
    assert s.is_running()
    s.stop()
    assert not s.is_running()


def test_waveform_stats(sim, tmp_path):
    s, _ = sim
    s.configure_channel(1, scale=0.5)
    s.set_timebase(scale=1e-3)  # 10 ms window -> 10 periods of 1 kHz
    wf = s.get_waveform(1, points=2000)
    st = wf.stats()
    assert st["points"] == 2000
    assert st["vpp"] == pytest.approx(2.0, abs=0.05)
    assert st["est_frequency_hz"] == pytest.approx(1000, rel=0.02)
    assert len(wf.preview(50)) == 50
    path = wf.save_csv(tmp_path / "w.csv")
    lines = open(path).read().splitlines()
    assert lines[0] == "time_s,voltage_v" and len(lines) == 2001


def test_screenshot_is_png(sim):
    assert sim[0].screenshot().startswith(b"\x89PNG")


def test_phase_sign_convention(sim):
    s, _ = sim
    s.configure_channel(2, display=True)
    # simulator: CH2 lags CH1 by 30 deg -> CH2 relative to CH1 is negative
    r = s.measure_relative(2, 1, ["phase", "delay"])
    assert r["phase"]["value"] == pytest.approx(-30)
    assert r["delay"]["value"] == pytest.approx(-30 / 360 / 1000)
    assert s.measure_relative(1, 2, ["phase"])["phase"]["value"] == pytest.approx(30)


def test_phase_sampling_stats(sim):
    s, _ = sim
    s.configure_channel(2, display=True)
    r = s.measure_relative(2, 1, ["phase"], samples=3, interval_s=0)
    assert r["phase"]["valid_samples"] == 3 and r["phase"]["std"] == pytest.approx(0)


def test_phase_invalid_when_channel_off(sim):
    s, _ = sim
    assert s.measure_relative(3, 1, ["phase"])["phase"]["value"] is None


@pytest.mark.parametrize("ch,ref", [(1, 1), (1, 5)])
def test_phase_rejects_bad_channels(sim, ch, ref):
    with pytest.raises(ValueError):
        sim[0].measure_relative(ch, ref, ["phase"])


def test_show_measurements(sim):
    s, t = sim
    s.configure_channel(2, display=True)
    shown = s.show_measurements([
        {"measurement": "phase", "channel": 2, "reference_channel": 1},
        {"measurement": "vpp", "channel": 1},
    ])
    assert ":MEASure:CLEar" in t.log
    assert ":MEASure:PHASe CHANnel2,CHANnel1" in t.log
    assert shown[0] == {"label": "Phase(2-1)", "value": pytest.approx(-30)}
    assert shown[1]["label"] == "Pk-Pk(1)"


@pytest.mark.parametrize("specs", [
    [],
    [{"measurement": "vpp", "channel": 1}] * 5,
    [{"measurement": "phase", "channel": 1}],
    [{"measurement": "bogus", "channel": 1}],
])
def test_show_measurements_validation(sim, specs):
    with pytest.raises(ValueError):
        sim[0].show_measurements(specs)


def test_delay_edges_and_acquisition(sim):
    s, t = sim
    s.configure_channel(2, display=True)
    s.measure_relative(2, 1, ["delay"], edge="falling")
    assert ":MEASure:DEFine DELay,-1,-1" in t.log
    s.set_acquisition("average", 64)
    assert ":ACQuire:TYPE AVERage" in t.log and s.acquisition_settings()["average_count"] == 64
    with pytest.raises(ValueError):
        s.set_acquisition("average", 1)
    with pytest.raises(ValueError):
        s.set_delay_edges("sideways")


def test_show_measurements_delay_edge(sim):
    s, t = sim
    s.configure_channel(2, display=True)
    s.show_measurements([{"measurement": "delay", "channel": 2, "reference_channel": 1, "edge": "falling"}])
    assert ":MEASure:DEFine DELay,-1,-1" in t.log
    with pytest.raises(ValueError):
        s.show_measurements([
            {"measurement": "delay", "channel": 2, "reference_channel": 1, "edge": "falling"},
            {"measurement": "delay", "channel": 3, "reference_channel": 1, "edge": "rising"},
        ])


def test_phase_warns_on_frequency_mismatch(sim, monkeypatch):
    s, t = sim
    s.configure_channel(2, display=True)
    assert "warning" not in s.measure_relative(2, 1, ["phase"])
    orig = t._measure
    monkeypatch.setattr(t, "_measure", lambda name, ch: "4.0E+03" if (name == "FREQUENCY" and ch == 2) else orig(name, ch))
    r = s.measure_relative(2, 1, ["phase"])
    assert "different frequencies" in r["warning"] and r["frequency_hz"]["channel"] == 4000


def test_wavegen_configure_and_readback(sim):
    s, t = sim
    s.set_wavegen(function="square", frequency=1e4, amplitude=2, duty_cycle=30, output=True)
    log = t.log
    assert log.index(":WGEN:FUNCtion SQUare") < log.index(":WGEN:OUTPut ON")  # output switched last
    st = s.wavegen_settings()
    assert st["function"] == "square" and st["output"] and st["duty_cycle_pct"] == 30
    assert st["frequency_hz"] == 1e4 and st["amplitude_vpp"] == 2 and st["load"] == "high_z"
    assert st["modulation"] == {"enabled": False}


def test_wavegen_modulation(sim):
    s, _ = sim
    s.set_wavegen(function="sine", modulation="fm", fm_deviation=5e3, mod_frequency=100)
    m = s.wavegen_settings()["modulation"]
    assert m["enabled"] and m["type"] == "fm" and m["deviation_hz"] == 5e3 and m["frequency_hz"] == 100
    s.set_wavegen(modulation="fsk", fsk_hop_frequency=2e3, fsk_rate=200)
    m = s.wavegen_settings()["modulation"]
    assert m["type"] == "fsk" and m["hop_frequency_hz"] == 2e3 and m["rate_hz"] == 200
    s.set_wavegen(modulation="off")
    assert s.wavegen_settings()["modulation"] == {"enabled": False}


@pytest.mark.parametrize("kwargs", [
    {"function": "triangle"},
    {"function": "sine", "frequency": 25e6},
    {"function": "ramp", "frequency": 1e6},
    {"function": "dc", "frequency": 1e3},
    {"amplitude": 6},
    {"load": "50ohm", "amplitude": 3},
    {"function": "sine", "duty_cycle": 30},
    {"function": "pulse", "modulation": "am"},
    {"function": "sine", "modulation": "fsk", "mod_frequency": 100},
    {"am_depth": 120},
    {"function": "square", "duty_cycle": 10},
    {"load": "75ohm"},
])
def test_wavegen_validation_sends_nothing(sim, kwargs):
    s, t = sim
    with pytest.raises(ValueError):
        s.set_wavegen(**kwargs)
    assert not [c for c in t.log if c.startswith(":WGEN") and not c.endswith("?")]


def test_wavegen_modulation_off_before_carrier_change(sim):
    s, t = sim
    s.set_wavegen(modulation="off", function="sine", frequency=1e3)
    log = t.log
    assert log.index(":WGEN:MODulation:STATe OFF") < log.index(":WGEN:FREQuency 1000")
