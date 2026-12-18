"""
Unit and contract tests for the 4 pluggable real-time phase estimators in aDBS 2.0v:
  0 = HILBERT127  (double RBJ biquad + 127-tap Type-III Hilbert FIR)
  1 = OSCILLTRACK (McNamara et al. 2022 recursive complex LMS oscillator)
  2 = SSPE        (Wodeyar et al. 2021 multi-oscillator Kalman LTI + 95% CI + EM/DARE)
  3 = ECHT        (Schreglmann et al. 2021 exact 128-tap complex FIR @ 500 Hz)
"""

import math
import pathlib
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient
from scipy import signal

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "python_interface"))

from sspe_calibrator import (  # noqa: E402
    build_state_space_matrices,
    compute_closed_form_ci95_deg,
    default_sspe_config,
    fit_sspe_em,
)
from serial_communication import ArduinoController  # noqa: E402
import web_server  # noqa: E402


# ============================================================================
# 1. SSPE EM + DARE Calibrator Tests
# ============================================================================

def test_sspe_default_dare_preset_is_stable_and_valid():
    res = default_sspe_config(center_freq_hz=20.0, bandwidth_hz=10.0, ci_gate_deg=10.0, fs=1000.0)
    assert res.n_osc == 3
    assert res.target_idx == 2
    assert res.spectral_radius_cl < 1.0
    assert res.p00 > 0.0 and res.p11 > 0.0
    assert (res.p00 * res.p11 - res.p01 * res.p01) > 0.0

    cmd = res.to_set_sspe_command()
    assert cmd.startswith("SET_SSPE:3,2,10.0000,")
    assert len(cmd) < 350  # Comfortably fits within firmware kCmdBufferSize = 384


def test_sspe_em_recovers_frequency_and_tracks_phase_accurately():
    rng = np.random.default_rng(123)
    fs = 1000.0
    t = np.arange(5000) / fs
    y = (
        800.0
        + 35.0 * np.sin(2.0 * np.pi * 2.0 * t)
        + 400.0 * np.cos(2.0 * np.pi * 20.0 * t)
        + 25.0 * np.sin(2.0 * np.pi * 8.0 * t)
        + rng.normal(0.0, 12.0, len(t))
    )

    cal = fit_sspe_em(
        y,
        fs=fs,
        target_freq_hz=20.0,
        bandwidth_hz=10.0,
        n_osc=3,
        ci_gate_deg=10.0,
        max_iter=35,
    )
    target = cal.oscillators[cal.target_idx]
    assert abs(target.freq_hz - 20.0) < 0.25
    assert 0.90 < target.a < 1.0
    assert cal.spectral_radius_cl < 1.0

    # Simulate exact LTI steady-state filter on clean 20 Hz cosine
    t_eval = np.arange(3000) / fs
    y_eval = 400.0 * np.cos(2.0 * np.pi * 20.0 * t_eval)
    phi, _, m_obs = build_state_space_matrices(
        [o.a for o in cal.oscillators],
        [o.freq_hz for o in cal.oscillators],
        [o.q for o in cal.oscillators],
        fs=fs,
    )
    k = np.array([v for o in cal.oscillators for v in (o.k_re, o.k_im)], dtype=np.float64)
    x = np.zeros(2 * cal.n_osc, dtype=np.float64)

    errs = []
    for n in range(len(t_eval)):
        xp = phi @ x
        x = xp + k * (y_eval[n] - float(m_obs[0] @ xp))
        if n >= 2000:
            re, im = x[2 * cal.target_idx], x[2 * cal.target_idx + 1]
            ph_true = (2.0 * np.pi * 20.0 * t_eval[n] + np.pi) % (2.0 * np.pi) - np.pi
            err = (math.atan2(im, re) - ph_true + np.pi) % (2.0 * np.pi) - np.pi
            errs.append(math.degrees(err))

    assert abs(float(np.mean(errs))) < 1.0


def test_sspe_closed_form_ci95_matches_monte_carlo():
    """Verify firmware closed-form tangential 95% CI matches 10,000 MC draws (Wodeyar 2021)."""
    rng = np.random.default_rng(7)
    p_mat = np.array([[18.0, 2.5], [2.5, 22.0]], dtype=np.float64)

    for radius in (120.0, 250.0, 400.0):
        for angle_deg in (0.0, 45.0, 120.0):
            ang = math.radians(angle_deg)
            mu = np.array([radius * math.cos(ang), radius * math.sin(ang)])

            draws = rng.multivariate_normal(mu, p_mat, size=20000)
            angles = np.arctan2(draws[:, 1], draws[:, 0])
            diffs = (angles - ang + np.pi) % (2.0 * np.pi) - np.pi
            lo, hi = np.percentile(np.degrees(diffs), [2.5, 97.5])
            mc_ci = float(hi - lo)

            cf_ci = compute_closed_form_ci95_deg(mu[0], mu[1], p_mat[0, 0], p_mat[0, 1], p_mat[1, 1])
            assert abs(cf_ci - mc_ci) < 0.35


def test_sspe_em_validation_errors():
    with pytest.raises(ValueError):
        fit_sspe_em(np.zeros(100), fs=1000.0)  # Too short
    with pytest.raises(ValueError):
        fit_sspe_em(np.full(2000, 800.0), fs=1000.0)  # Zero variance
    bad = np.sin(np.linspace(0, 20, 2000))
    bad[10] = np.nan
    with pytest.raises(ValueError):
        fit_sspe_em(bad, fs=1000.0)


# ============================================================================
# 2. ecHT Exact Bilinear Butterworth & Complex FIR Equivalence
# ============================================================================

def _cpp_eval_butter2_bp(omega_rad: float, fl: float, fh: float, fs: float) -> complex:
    """Exact mirror of evalButter2Bandpass() in main/phase_estimators.cpp."""
    if abs(omega_rad) < 1e-12 or abs(omega_rad - math.pi) < 1e-12 or abs(omega_rad - 2.0 * math.pi) < 1e-12:
        return 0.0j
    w1 = 2.0 * fs * math.tan(math.pi * fl / fs)
    w2 = 2.0 * fs * math.tan(math.pi * fh / fs)
    w0_sq = w1 * w2
    bw_a = w2 - w1
    s = 1j * (2.0 * fs * math.tan(0.5 * omega_rad))
    s_lp = (s * s + w0_sq) / (bw_a * s)
    return 1.0 / (s_lp * s_lp + math.sqrt(2.0) * s_lp + 1.0)


def test_echt_bilinear_butterworth_and_fir_match_scipy_to_machine_precision():
    fs = 500.0
    n_win = 128
    fl, fh = 15.0, 25.0  # f0 = 20 Hz, BW = f0/2 = 10 Hz (Schreglmann 2021)

    b, a = signal.butter(2, [fl, fh], btype="bandpass", fs=fs)
    w_grid, h_scipy = signal.freqz(b, a, worN=n_win, whole=True)

    # 1. Verify bilinear direct evaluation matches scipy.signal.butter + freqz(whole=True)
    h_cpp = np.array([_cpp_eval_butter2_bp(float(w), fl, fh, fs) for w in w_grid])
    assert float(np.max(np.abs(h_cpp - h_scipy))) < 1e-12

    # 2. Verify 128-tap complex FIR dot product equals exact FFT -> mask -> IFFT[-1]
    h_ana = np.zeros(n_win)
    h_ana[0] = 1.0
    h_ana[n_win // 2] = 1.0
    h_ana[1:n_win // 2] = 2.0
    m_spec = h_ana * h_cpp

    w_fir = np.fft.ifft(m_spec)  # w_fir[lag] multiplies x[newest - lag]

    rng = np.random.default_rng(99)
    x_win = rng.normal(0.0, 50.0, size=n_win)
    z_fft_ref = np.fft.ifft(np.fft.fft(x_win) * m_spec)[-1]
    z_fir = np.sum(w_fir * x_win[::-1])

    assert abs(z_fir - z_fft_ref) < 1e-12


# ============================================================================
# 3. Firmware & Serial Controller Contract Tests
# ============================================================================

def test_firmware_protocol_exposes_all_estimator_commands():
    proto_cpp = (REPO_ROOT / "main" / "usb_protocol.cpp").read_text(encoding="utf-8")
    proto_hpp = (REPO_ROOT / "main" / "usb_protocol.hpp").read_text(encoding="utf-8")

    for cmd in ("SET_ESTIMATOR:", "GET_ESTIMATOR", "SET_OSCILLTRACK:", "SET_SSPE:", "SET_ECHT:", "GET_PERF"):
        assert cmd in proto_cpp, f"Missing command handler {cmd} in usb_protocol.cpp"
    assert "kCmdBufferSize           = 384U" in proto_hpp


def test_serial_controller_estimator_and_perf_parsers():
    ctrl = ArduinoController()
    ctrl.connected = True

    ctrl._send_command_expect_ok = MagicMock(return_value=(True, "OK:ESTIMATOR_SET:2:SSPE"))
    ok, resp = ctrl.set_estimator(2)
    assert ok and "SSPE" in resp
    ctrl._send_command_expect_ok.assert_called_with("SET_ESTIMATOR:2\n", expected_prefix="OK:ESTIMATOR_SET")

    ok_bad, _ = ctrl.set_estimator(9)
    assert not ok_bad

    ctrl._send_command_expect_prefix = MagicMock(
        return_value="ESTIMATOR:2,SSPE,7.42,10.00,0.01256637,0.0006283185,20.00,10.00"
    )
    est = ctrl.get_estimator_status()
    assert est is not None
    assert est["estimator_id"] == 2
    assert est["name"] == "SSPE"
    assert est["last_ci95_deg"] == pytest.approx(7.42)
    assert est["sspe_ci_gate_deg"] == pytest.approx(10.0)

    ctrl._send_command_expect_prefix = MagicMock(
        return_value="PERF:WIN=12,FS=5000.00,ACQ_AVG=1.31,ACQ_MAX=2.04,DSP_AVG=3.85,DSP_MAX=6.12,CPU_PCT=2.58,EST=ECHT,OVF=0"
    )
    perf = ctrl.get_perf_telemetry()
    assert perf is not None
    assert perf["win"] == 12
    assert perf["est"] == "ECHT"
    assert perf["dsp_avg"] == pytest.approx(3.85)
    assert perf["ovf"] == 0


# ============================================================================
# 4. FastAPI Endpoint Tests (/api/estimator, /api/sspe/calibrate)
# ============================================================================

def test_api_estimator_get_and_validation(monkeypatch):
    monkeypatch.setattr(web_server.arduino, "connected", False)
    client = TestClient(web_server.app)

    r_get = client.get("/api/estimator")
    assert r_get.status_code == 200
    body = r_get.json()
    assert body["success"] is True
    assert len(body["catalog"]) == 4

    # Invalid estimator_id rejected by Pydantic (422)
    r_bad = client.post("/api/estimator", json={"estimator_id": 5})
    assert r_bad.status_code == 422


@pytest.mark.parametrize("fc,slider_bw,expected_bw", [
    (50.0, 2.0, 25.0),   # narrow IIR slider must NOT leak into ecHT (Schreglmann: BW = f0/2)
    (50.0, 40.0, 25.0),  # nor a wide one
    (3.0, 10.0, 2.0),    # floor of 2 Hz, mirrors firmware applySetAll()
])
def test_api_estimator_echt_always_uses_half_center_freq_bandwidth(monkeypatch, fc, slider_bw, expected_bw):
    monkeypatch.setattr(web_server.arduino, "connected", True)
    set_echt = MagicMock(return_value=True)
    monkeypatch.setattr(web_server.arduino, "set_echt_params", set_echt)
    monkeypatch.setattr(web_server.arduino, "set_estimator",
                        MagicMock(return_value=(True, "OK:ESTIMATOR_SET:3:ECHT")))
    monkeypatch.setattr(web_server.arduino, "get_estimator_status", MagicMock(return_value=None))
    client = TestClient(web_server.app)

    r = client.post("/api/estimator", json={"estimator_id": 3, "center_freq": fc, "bandwidth": slider_bw})

    assert r.status_code == 200 and r.json()["success"] is True
    set_echt.assert_called_once_with(fc, pytest.approx(expected_bw), 0.0)


def test_api_sspe_calibrate_offline_signal(monkeypatch):
    monkeypatch.setattr(web_server.arduino, "connected", False)
    client = TestClient(web_server.app)

    rng = np.random.default_rng(11)
    t = np.arange(3000) / 1000.0
    sig = (800.0 + 300.0 * np.cos(2.0 * np.pi * 22.0 * t) + rng.normal(0.0, 10.0, len(t))).tolist()

    r = client.post(
        "/api/sspe/calibrate",
        json={
            "target_freq_hz": 22.0,
            "bandwidth_hz": 10.0,
            "n_osc": 3,
            "ci_gate_deg": 10.0,
            "max_iter": 20,
            "signal_mv": sig,
        },
    )
    assert r.status_code == 200
    data = r.json()
    assert data["success"] is True
    assert data["samples_used"] == 3000
    cal = data["calibration"]
    assert cal["command"].startswith("SET_SSPE:3,")
    assert cal["spectral_radius_cl"] < 1.0
    target_osc = cal["oscillators"][cal["target_idx"]]
    assert abs(target_osc["freq_hz"] - 22.0) < 0.5
