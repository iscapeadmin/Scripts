"""Run with:  python -m pytest -q   (from the host/ folder)"""
import os
import shutil
import subprocess

import numpy as np
import pytest

from dsp import NUM_SC, Pipeline, agc_normalize, amplitudes, estimate_breathing, parse_line
from sim import CsiSimulator

HERE = os.path.dirname(os.path.abspath(__file__))
FW = os.path.join(HERE, "..", "firmware")


def run(seconds, bpm=15.0, seed=1):
    pipe = Pipeline()
    states = []
    for t, line in CsiSimulator(bpm=bpm, seed=seed).lines(seconds):
        pipe.push(parse_line(line))
        states.append((t, pipe.det.state))
    return pipe, states


def test_parse_roundtrip():
    _, line = next(CsiSimulator().lines(1))
    fr = parse_line(line)
    assert fr is not None and fr.raw.shape == (128,) and fr.channel == 6
    assert parse_line("I (123) wifi: boot log line") is None
    assert parse_line("CSI,1,2,3,128,1 2 3") is None          # truncated frame


def test_amplitude_and_agc_invariance():
    raw = next(iter(CsiSimulator().lines(1)))[1]
    a = amplitudes(parse_line(raw).raw)
    assert a.shape == (NUM_SC,)
    n1 = agc_normalize(a)
    n2 = agc_normalize(a * 1.7)                                # receiver gain step
    assert np.allclose(n1, n2)


@pytest.mark.parametrize("bpm", [10.0, 15.0, 22.0])
def test_breathing_rate_recovered(bpm):
    pipe, _ = run(80, bpm=bpm)
    b = pipe.breathing()
    assert b is not None
    assert abs(b.rate_bpm - bpm) < 1.5, b.rate_bpm
    assert b.confidence > 0.35


def test_no_breathing_in_empty_room():
    t = np.arange(0, 30, 0.02)
    X = 1 + 0.02 * np.random.default_rng(0).normal(size=(len(t), NUM_SC))
    b = estimate_breathing(t, X)
    assert b is not None and b.confidence < 0.35


def test_motion_timeline():
    _, states = run(60)
    def at(lo, hi):
        return {s for t, s in states if lo <= t < hi}
    assert at(11, 20) == {"CLEAR"}                    # calibrated on empty room
    assert "MOTION" in at(20, 35)                     # walking detected
    assert "MOTION" not in at(45, 60)                 # sitting still -> no motion alarm


@pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler")
def test_firmware_detector_matches(tmp_path):
    """Compile firmware/main/detector.c for the PC and run it on the same stream."""
    exe = tmp_path / "harness"
    subprocess.run(["cc", "-O2", "-I", os.path.join(FW, "main"),
                    os.path.join(FW, "test", "detector_harness.c"),
                    os.path.join(FW, "main", "detector.c"), "-lm", "-o", str(exe)], check=True)
    stream = "\n".join(l for _, l in CsiSimulator().lines(60)) + "\n"
    out = subprocess.run([str(exe)], input=stream, capture_output=True, text=True, check=True).stdout
    trace = [l.split() for l in out.splitlines() if l.startswith("TRACE")]
    st = {float(r[1]): r[2] for r in trace}
    assert {s for t, s in st.items() if 12 <= t < 20} == {"CLEAR"}
    assert "MOTION" in {s for t, s in st.items() if 21 <= t < 35}
    assert "MOTION" not in {s for t, s in st.items() if 45 <= t < 60}
