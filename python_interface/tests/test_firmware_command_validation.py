"""
Invariantes de validación de comandos en el firmware ESP32-S3
(main/usb_protocol.cpp y main/dsp_pipeline.cpp).
"""
import re
from pathlib import Path

import pytest

import config

REPO_ROOT = Path(__file__).resolve().parents[2]
DSP_CPP = REPO_ROOT / "main" / "dsp_pipeline.cpp"
DSP_HPP = REPO_ROOT / "main" / "dsp_pipeline.hpp"
USB_CPP = REPO_ROOT / "main" / "usb_protocol.cpp"


@pytest.fixture(scope="module")
def firmware_src() -> str:
    return "\n".join([
        DSP_HPP.read_text(encoding="utf-8"),
        DSP_CPP.read_text(encoding="utf-8"),
        USB_CPP.read_text(encoding="utf-8"),
    ])


SET_ALL_VALIDATED_FIELDS = [
    ("coeficientes IIR", "ERROR:COEFF_OUT_OF_RANGE"),
    ("umbral de magnitud", "ERROR:MAG_THRESHOLD_OUT_OF_RANGE"),
    ("umbral de fase", "ERROR:PHASE_THRESHOLD_OUT_OF_RANGE"),
    ("retardo de predicción", "ERROR:DELAY_OUT_OF_RANGE"),
    ("frecuencia central", "ERROR:CENTER_FREQ_OUT_OF_RANGE"),
    ("fase objetivo", "ERROR:PHASE_TARGET_OUT_OF_RANGE"),
]


@pytest.mark.parametrize("field,error", SET_ALL_VALIDATED_FIELDS, ids=lambda v: v)
def test_set_all_validates_every_numeric_field(firmware_src, field, error):
    assert error in firmware_src, f"applySetAll no valida {field} (falta {error})"


def test_phase_threshold_limit_matches_the_backend(firmware_src):
    match = re.search(r"kPhaseRadiansLimit\s*=\s*([\d.]+)f", firmware_src)
    assert match, "no se encontró kPhaseRadiansLimit en dsp_pipeline.hpp"
    assert float(match.group(1)) == pytest.approx(config.PHASE_RADIANS_LIMIT)


def test_set_filter_is_explicitly_retired(firmware_src):
    assert 'strncmp(cmd, "SET_FILTER:", 11)' in firmware_src
    assert "ERROR:SET_FILTER_RETIRED:USE_SET_ALL" in firmware_src
    assert "OK:FILTER_SET" not in firmware_src


def test_set_all_recomputes_both_derived_parameters(firmware_src):
    assert "calculateHilbertGain(center_freq_hz)" in firmware_src
    assert "computeRefractorySamples(center_freq_hz)" in firmware_src


def test_biquad_stability_jury_check_is_present(firmware_src):
    assert "std::fabs(c.a2) >= 1.0 || std::fabs(c.a1) >= (1.0 + c.a2)" in firmware_src
