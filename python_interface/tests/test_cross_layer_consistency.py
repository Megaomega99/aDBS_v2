"""
Tests de consistencia entre las tres capas de aDBS 2.0v:
firmware ESP-IDF (main/*.hpp, main/*.cpp), backend (config.py) e interfaz
web (templates/index.html, static/js/app.js).
"""
import re
from pathlib import Path

import pytest

import config

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN_DIR = REPO_ROOT / "main"
INDEX_HTML = REPO_ROOT / "python_interface" / "templates" / "index.html"
APP_JS = REPO_ROOT / "python_interface" / "static" / "js" / "app.js"


@pytest.fixture(scope="module")
def firmware_src() -> str:
    """Concatena los fuentes principales del firmware ESP32-S3."""
    files = sorted(list(MAIN_DIR.glob("*.hpp")) + list(MAIN_DIR.glob("*.cpp")))
    assert files, f"No se encontraron fuentes C++ en {MAIN_DIR}"
    return "\n".join(p.read_text(encoding="utf-8") for p in files)


@pytest.fixture(scope="module")
def index_html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def app_js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def _cpp_const(src: str, name: str) -> str:
    match = re.search(rf"\b{re.escape(name)}\s*=\s*([^;,]+)", src)
    assert match, f"No se encontró {name} en main/"
    return match.group(1).strip()


def _html_input_attr(html: str, element_id: str, attr: str) -> str:
    match = re.search(rf'<input[^>]*id="{re.escape(element_id)}"[^>]*>', html)
    assert match, f"No se encontró el input #{element_id} en index.html"
    tag = match.group(0)
    attr_match = re.search(rf'{re.escape(attr)}="([^"]*)"', tag)
    assert attr_match, f"El input #{element_id} no tiene atributo {attr}"
    return attr_match.group(1)


# ===== Protocolo binario v2 =====

def test_packet_length_matches_firmware(firmware_src):
    fw_total = int(_cpp_const(firmware_src, "kPacketTotalLen").rstrip("Uu"))
    fw_payload = int(_cpp_const(firmware_src, "kPacketPayloadLen").rstrip("Uu"))
    assert fw_total == config.PACKET_TOTAL_LEN == 36
    assert fw_payload == config.PAYLOAD_LEN == 34
    assert fw_payload == fw_total - 2


def test_checksum_range_matches_firmware(firmware_src):
    assert "for (uint32_t i = 2U; i < kPacketTotalLen - 1U; ++i)" in firmware_src
    firmware_bytes_hashed = config.PACKET_TOTAL_LEN - 1 - 2
    backend_bytes_hashed = config.PAYLOAD_LEN - 1
    assert firmware_bytes_hashed == backend_bytes_hashed == 33


def test_decimation_factor_matches_firmware(firmware_src):
    value = _cpp_const(firmware_src, "kStreamDecimation").rstrip("Uu")
    assert int(value) == config.SERIAL_DECIMATION == 5


def test_sample_rate_matches_firmware(firmware_src):
    value = _cpp_const(firmware_src, "kDspSampleRateHz").rstrip("fF")
    assert float(value) == config.DEFAULT_SAMPLE_RATE == 5000.0


def test_hilbert_taps_match_firmware(firmware_src):
    value = _cpp_const(firmware_src, "kHilbertTaps").rstrip("Uu")
    assert int(value) == config.HILBERT_TAPS == 127


# ===== Anti-aliasing en la decimación =====

def test_firmware_averages_before_decimating(firmware_src):
    assert "rt->viz_raw_mv_accum += s.mv_oversampled;" in firmware_src
    assert "rt->viz_raw_mv_accum / static_cast<float>(adbs::kStreamDecimation)" in firmware_src
    assert "pkt.raw_mv        = raw_decimated_mv;" in firmware_src


def test_stream_nyquist_is_derived_not_hardcoded():
    assert config.STREAM_NYQUIST == config.STREAM_SAMPLE_RATE / 2
    assert config.STREAM_NYQUIST == pytest.approx(500.0)


# ===== Flag de pulso en ambos modos =====

def test_pulse_flag_covers_both_modes(firmware_src):
    assert "pkt.pulse_flag    = s_pulse_gen.isPinHigh() ? 1U : 0U;" in firmware_src


# ===== Periodo refractario adaptativo =====

def test_refractory_is_derived_from_center_freq(firmware_src):
    frac = float(_cpp_const(firmware_src, "kRefractoryPeriodFraction").rstrip("fF"))
    assert frac == pytest.approx(0.5)
    assert "kRefractoryPeriodFraction * (static_cast<float>(kDspSampleRateHz) / center_freq_hz)" in firmware_src


@pytest.mark.parametrize("center_freq", [1.0, 13.0, 20.0, 30.0, 35.0, 100.0, 500.0])
def test_refractory_always_shorter_than_one_period(center_freq):
    refr = round(0.5 * config.DEFAULT_SAMPLE_RATE / center_freq)
    period = config.DEFAULT_SAMPLE_RATE / center_freq
    assert refr < period


# ===== Límites de sliders en HTML/JS frente a config.py =====

@pytest.mark.parametrize("element_id,attr,expected", [
    ("prediction-delay", "min", config.PREDICTION_DELAY_MIN),
    ("prediction-delay", "max", config.PREDICTION_DELAY_MAX),
    ("magnitude-threshold", "min", config.MAG_THRESHOLD_MIN_MV),
    ("magnitude-threshold", "max", config.MAG_THRESHOLD_MAX_MV),
])
def test_slider_limits_match_config(index_html, element_id, attr, expected):
    val = float(_html_input_attr(index_html, element_id, attr))
    assert val == pytest.approx(float(expected))


def test_frontend_stream_rate_matches_config(app_js):
    match = re.search(r"const\s+STREAM_SAMPLE_RATE\s*=\s*([\d.]+)", app_js)
    assert match
    assert float(match.group(1)) == pytest.approx(config.STREAM_SAMPLE_RATE)
