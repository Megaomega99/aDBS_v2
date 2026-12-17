"""
Precondición del bucle de Hilbert con paso 2 en aDBS 2.0v (N = 127 = 4*31 + 3).

Con N = 127 taps, el centro es 63 (impar), de modo que k = i - 63 es impar
exactamente en los índices PARES i = 0, 2, 4, ..., 126 (64 taps no nulos),
mientras todos los índices impares (incluido el centro i = 63) son 0.0f.
"""
import re
from pathlib import Path

import numpy as np
import pytest

import config
from filter_calculator import FilterCalculator

REPO_ROOT = Path(__file__).resolve().parents[2]
DSP_HPP = REPO_ROOT / "main" / "dsp_pipeline.hpp"
DSP_CPP = REPO_ROOT / "main" / "dsp_pipeline.cpp"


@pytest.fixture(scope="module")
def dsp_src() -> str:
    return DSP_HPP.read_text(encoding="utf-8") + "\n" + DSP_CPP.read_text(encoding="utf-8")


def test_hilbert_length_is_type_iii_4m_plus_3():
    """N = 4m + 3 garantiza que los taps extremos i=0 y i=N-1 son no nulos y los impares son 0."""
    assert config.HILBERT_TAPS == 127
    assert config.HILBERT_TAPS % 4 == 3
    assert config.HILBERT_DELAY_SAMPLES == 63


def test_both_hilbert_loops_and_dft_use_stride_2(dsp_src):
    loops = re.findall(
        r"for\s*\(uint32_t\s+[in]\s*=\s*(\d+);\s*[in]\s*<\s*kHilbertTaps;\s*[in]\s*\+=\s*(\d+)U\)",
        dsp_src,
    )
    # 1 en calculateHilbertGain + 2 en processSample (beta + HFO)
    assert len(loops) == 3, f"se esperaban 3 bucles de Hilbert paso 2, encontrados {len(loops)}"
    for start, stride in loops:
        assert start == "0"
        assert stride == "2"


def test_the_python_generator_preserves_the_stride_2_invariant():
    calc = FilterCalculator(fs=config.DEFAULT_SAMPLE_RATE)
    result = calc.calculate_hilbert_coefficients(center_freq=30.0, num_taps=config.HILBERT_TAPS)
    coeffs = np.asarray(result["coefficients"])

    assert coeffs.size == 127
    scale = np.max(np.abs(coeffs))
    worst_odd = float(np.max(np.abs(coeffs[1::2])) / scale)
    assert worst_odd < 1e-12

    even = coeffs[0::2]
    assert np.count_nonzero(np.abs(even) > 1e-12) == 64
    assert abs(coeffs[63]) < 1e-12
    assert np.isclose(np.sum(coeffs), 0.0, atol=1e-9)
