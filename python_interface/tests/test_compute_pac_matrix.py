"""
Tests para compute_pac_matrix() en fft_processor.

Genera una señal sintética con acoplamiento fase-amplitud conocido
(beta @ 20 Hz × HFO @ 200 Hz acoplados) y verifica que el cálculo
detecte correctamente el par de frecuencias acopladas.
"""
import numpy as np
import pytest

# sys.path lo configura pytest.ini (pythonpath = python_interface); antes este
# fichero hacía el insert a mano y test_production_hardening.py no, de modo que
# la suite sólo funcionaba lanzada desde dentro de python_interface/.
from fft_processor import compute_pac_matrix


def _generate_pac_signal(
    fs: float = 1012.0,
    duration: float = 20.0,
    phase_freq: float = 20.0,
    amp_freq: float = 200.0,
    coupling_strength: float = 0.8,
    noise_level: float = 0.05,
    seed: int = 42,
) -> np.ndarray:
    """
    Genera señal con PAC: amplitud HFO modulada por fase beta.

    s(t) = sin(2π·f_phase·t) + (1 + k·cos(2π·f_phase·t)) · sin(2π·f_amp·t) + noise
    """
    rng = np.random.default_rng(seed)
    t = np.arange(int(fs * duration)) / fs
    phase_signal = np.sin(2 * np.pi * phase_freq * t)
    modulator = 1.0 + coupling_strength * np.cos(2 * np.pi * phase_freq * t)
    amp_signal = modulator * np.sin(2 * np.pi * amp_freq * t)
    noise = noise_level * rng.standard_normal(t.size)
    return phase_signal + amp_signal + noise


def test_pac_detects_known_coupling():
    """El máximo MVL debe estar cerca del par de frecuencias acopladas (20 Hz × 200 Hz)."""
    fs = 1012.0
    signal = _generate_pac_signal(fs=fs, duration=20.0, phase_freq=20.0, amp_freq=200.0)

    result = compute_pac_matrix(
        signal,
        fs=fs,
        phase_freq_min=13.0,
        phase_freq_max=30.0,
        phase_n_bins=9,
        phase_bandwidth=4.0,
        amp_freq_min=50.0,
        amp_freq_max=400.0,
        amp_n_bins=12,
        amp_bandwidth=40.0,
    )

    assert 'mvl_matrix' in result
    assert 'phase_centers' in result
    assert 'amp_centers' in result

    matrix = np.array(result['mvl_matrix'])
    assert matrix.shape == (12, 9), f"Shape esperado (12,9), recibido {matrix.shape}"

    # MVL debe estar en [0, 1] aproximadamente
    assert matrix.min() >= 0.0
    assert matrix.max() <= 2.0  # Margen amplio: MVL no normalizado puede pasar de 1 si la amplitud es alta

    # El máximo debe estar cerca de (20 Hz, 200 Hz)
    # Tolerancia: ±1 bin de fase y ±2 bins de amplitud
    phase_centers = np.array(result['phase_centers'])
    amp_centers = np.array(result['amp_centers'])

    expected_phase_idx = int(np.argmin(np.abs(phase_centers - 20.0)))
    expected_amp_idx = int(np.argmin(np.abs(amp_centers - 200.0)))

    max_amp_idx, max_phase_idx = np.unravel_index(np.argmax(matrix), matrix.shape)

    assert abs(max_phase_idx - expected_phase_idx) <= 1, (
        f"Pico de fase fuera de tolerancia: detectado en bin {max_phase_idx} "
        f"({phase_centers[max_phase_idx]:.1f} Hz), esperado bin {expected_phase_idx} "
        f"({phase_centers[expected_phase_idx]:.1f} Hz)"
    )
    assert abs(max_amp_idx - expected_amp_idx) <= 2, (
        f"Pico de amplitud fuera de tolerancia: detectado en bin {max_amp_idx} "
        f"({amp_centers[max_amp_idx]:.1f} Hz), esperado bin {expected_amp_idx} "
        f"({amp_centers[expected_amp_idx]:.1f} Hz)"
    )


def test_pac_no_coupling_low_mvl():
    """Señal sin acoplamiento debe producir MVL bajo en todas las celdas."""
    fs = 1012.0
    rng = np.random.default_rng(0)
    signal = rng.standard_normal(int(fs * 20.0))  # ruido blanco puro

    result = compute_pac_matrix(signal, fs=fs)
    matrix = np.array(result['mvl_matrix'])

    # MVL de ruido blanco debe ser bajo (típicamente < 0.15)
    assert matrix.max() < 0.3, f"MVL inesperadamente alto en ruido blanco: {matrix.max():.3f}"


def test_pac_buffer_too_short_raises():
    """Buffer menor a 2 segundos debe lanzar ValueError."""
    fs = 1012.0
    short_signal = np.zeros(int(fs * 1.0))  # solo 1 segundo

    with pytest.raises(ValueError, match="demasiado corto"):
        compute_pac_matrix(short_signal, fs=fs)


def test_pac_returns_metadata():
    """El resultado debe incluir metadatos: max_mvl, max_phase_freq, max_amp_freq, n_samples, duration_seconds."""
    fs = 1012.0
    signal = _generate_pac_signal(fs=fs, duration=10.0)

    result = compute_pac_matrix(signal, fs=fs)

    for key in ('max_mvl', 'max_phase_freq', 'max_amp_freq', 'n_samples', 'duration_seconds'):
        assert key in result, f"Falta metadato '{key}' en resultado"

    assert result['n_samples'] == signal.size
    assert abs(result['duration_seconds'] - 10.0) < 0.1


# ===== NORMALIZACIÓN Y CRITERIOS DE BANDA =====

def _modulated_signal(fs: float, duration: float, k: float,
                      phase_freq: float = 22.0, amp_freq: float = 305.0) -> np.ndarray:
    """Señal con profundidad de modulación k exacta y sin ruido."""
    t = np.arange(int(fs * duration)) / fs
    modulator = (1.0 + k * np.sin(2 * np.pi * phase_freq * t)) / (1.0 + k)
    return (0.7 * np.sin(2 * np.pi * phase_freq * t)
            + 0.3 * modulator * np.sin(2 * np.pi * amp_freq * t))


@pytest.mark.parametrize("k", [0.9, 0.6, 0.4, 0.2])
def test_normalized_mvl_recovers_half_the_modulation_depth(k):
    """
    Para A(t) = A0*(1 + k*sin(phi)) la teoría da MVL_norm = k/2.

    Es la propiedad que hace interpretable la normalización: el número deja de
    depender de la ganancia del montaje y pasa a medir profundidad de modulación.
    """
    fs = 1012.0
    signal = _modulated_signal(fs, 20.0, k)

    result = compute_pac_matrix(signal, fs=fs)
    matrix = np.array(result['mvl_matrix'])

    phase_centers = np.array(result['phase_centers'])
    amp_centers = np.array(result['amp_centers'])
    i = int(np.argmin(np.abs(phase_centers - 22.0)))
    j = int(np.argmin(np.abs(amp_centers - 305.0)))

    assert matrix[j, i] == pytest.approx(k / 2.0, abs=0.05), (
        f"k={k}: MVL_norm={matrix[j, i]:.3f}, se esperaba {k / 2:.3f}"
    )


def test_narrow_amplitude_band_underestimates_coupling():
    """
    Regresión del default antiguo (amp_bandwidth = 40 Hz).

    Las bandas laterales de la modulación están en f_amp ± f_phase. Con beta a
    22 Hz hacen falta >= 44 Hz de ancho; con 40 Hz quedaban fuera y un
    acoplamiento real de k/2 = 0.45 se medía como ~0.14.
    """
    fs = 1012.0
    signal = _modulated_signal(fs, 20.0, k=0.9)

    def mvl_at_target(**kwargs):
        r = compute_pac_matrix(signal, fs=fs, **kwargs)
        m = np.array(r['mvl_matrix'])
        i = int(np.argmin(np.abs(np.array(r['phase_centers']) - 22.0)))
        j = int(np.argmin(np.abs(np.array(r['amp_centers']) - 305.0)))
        return m[j, i]

    wide = mvl_at_target()  # defaults: 80 Hz
    narrow = mvl_at_target(amp_freq_min=50.0, amp_n_bins=12, amp_bandwidth=40.0)

    assert wide == pytest.approx(0.45, abs=0.05)
    assert narrow < wide / 2, (
        f"la banda estrecha debería subestimar claramente: {narrow:.3f} vs {wide:.3f}"
    )


def test_defaults_satisfy_the_band_separation_criteria():
    """Los defaults no deben violar los criterios de Aru et al. 2015."""
    import inspect
    sig = inspect.signature(compute_pac_matrix)
    d = {k: v.default for k, v in sig.parameters.items()}

    # 1. El ancho de amplitud contiene las bandas laterales
    assert d['amp_bandwidth'] >= 2 * d['phase_freq_max']

    # 2. Las bandas de amplitud y fase no se solapan
    assert d['amp_freq_min'] - d['amp_bandwidth'] / 2 > d['phase_freq_max']


def test_peak_is_located_on_the_raw_matrix():
    """
    La matriz normalizada es mal localizador: en bandas casi vacías divide por
    una amplitud minúscula y el máximo se escapa. El pico debe buscarse sobre
    la cruda, que es robusta.
    """
    fs = 1012.0
    signal = _modulated_signal(fs, 20.0, k=0.4)

    result = compute_pac_matrix(signal, fs=fs)
    raw = np.array(result['mvl_matrix_raw'])
    j, i = np.unravel_index(np.argmax(raw), raw.shape)

    assert result['max_phase_freq'] == pytest.approx(result['phase_centers'][i])
    assert result['max_amp_freq'] == pytest.approx(result['amp_centers'][j])
    assert abs(result['max_amp_freq'] - 305.0) <= 40.0
    assert abs(result['max_phase_freq'] - 22.0) <= 2.5


def test_result_exposes_both_matrices_and_noise_floor():
    fs = 1012.0
    signal = _modulated_signal(fs, 20.0, k=0.9)
    result = compute_pac_matrix(signal, fs=fs)

    for key in ('mvl_matrix', 'mvl_matrix_raw', 'amp_means',
                'max_mvl', 'max_mvl_raw', 'noise_floor'):
        assert key in result, f"falta '{key}'"

    # El suelo de ruido debe quedar muy por debajo de un acoplamiento fuerte
    assert result['noise_floor'] < result['max_mvl'] / 5
