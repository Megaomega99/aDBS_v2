"""
Escalado del estimador espectral: Welch y espectrograma en la MISMA escala.

Dos defectos independientes:

1. `noverlap` se pasaba como `hop_size`. El solape correcto es
   `window_size - hop_size`; ambos coinciden por accidente sólo con
   `overlap=0.5` (el valor por defecto), y divergen con cualquier otro.

2. La columna del espectrograma se normalizaba por `fs*N` mientras que la PSD
   unilateral de Welch usa `2/(fs*sum(w^2))`. Con Hann, `sum(w^2) ~ 0.375*N`, así
   que las dos vistas del MISMO dato quedaban desplazadas ~7.3 dB entre sí. El
   usuario alterna entre PSD y espectrograma con un botón y leía dos escalas
   distintas sin ninguna indicación.
"""
import numpy as np
import pytest
from scipy.signal import get_window

import fft_processor
from fft_processor import FFTProcessor

STREAM_FS = 1012.0


def _processor(**kwargs):
    defaults = dict(
        sample_rate=STREAM_FS,
        window_seconds=2.0,
        freq_min=1.0,
        freq_max=250.0,
        overlap=0.5,
        n_windows=8,
    )
    defaults.update(kwargs)
    return FFTProcessor(**defaults)


def _fill_with_tone(processor, freq_hz, amplitude=1.0):
    """Llena el buffer justo hasta disparar un cálculo y devuelve el resultado."""
    n = processor.buffer_size
    t = np.arange(n) / processor.sample_rate
    tone = amplitude * np.sin(2 * np.pi * freq_hz * t)
    result = processor.add_samples(tone.tolist())
    assert result is not None, "el buffer no llegó a disparar el cálculo"
    return result


# ===== 1. noverlap =====

@pytest.mark.parametrize("overlap", [0.0, 0.25, 0.5, 0.75])
def test_welch_receives_the_correct_noverlap(monkeypatch, overlap):
    """
    El solape en muestras es `window_size - hop_size`. Pasar `hop_size` sólo
    acierta cuando overlap=0.5, porque entonces hop = window/2 = window - hop.
    """
    captured = {}

    def spy_welch(x, fs, **kwargs):
        captured.update(kwargs)
        freqs = np.fft.rfftfreq(kwargs["nperseg"], 1.0 / fs)
        return freqs, np.ones_like(freqs)

    monkeypatch.setattr(fft_processor, "scipy_welch", spy_welch)

    processor = _processor(overlap=overlap)
    _fill_with_tone(processor, 40.0)

    expected = processor.window_size - processor.hop_size
    assert captured["noverlap"] == expected, (
        f"con overlap={overlap} el solape debe ser {expected} muestras "
        f"(window_size={processor.window_size} - hop_size={processor.hop_size}), "
        f"no {captured['noverlap']}"
    )


def test_default_overlap_is_the_case_where_the_bug_was_invisible():
    """Documenta por qué el defecto no se veía: con 0.5 ambas fórmulas coinciden."""
    processor = _processor(overlap=0.5)
    assert processor.hop_size == processor.window_size - processor.hop_size


# ===== 2. Escala del espectrograma =====

def test_spectrogram_column_matches_welch_at_the_tone(monkeypatch):
    """
    Sobre una señal estacionaria, la columna del espectrograma y la PSD de Welch
    describen lo mismo y deben coincidir en dB en el bin del tono.
    """
    processor = _processor()
    result = _fill_with_tone(processor, 40.0)

    freqs = np.asarray(result["frequencies"])
    welch_db = np.asarray(result["power_spectrum"])
    column_db = np.asarray(result["spectrogram"]["power_matrix"][-1])

    assert column_db.shape == welch_db.shape, (
        "la columna del espectrograma y la PSD no comparten la rejilla de frecuencias"
    )

    peak = int(np.argmax(welch_db))
    assert abs(freqs[peak] - 40.0) < 1.0, "el pico no cayó en el tono inyectado"

    delta = float(column_db[peak] - welch_db[peak])
    assert abs(delta) < 0.5, (
        f"el espectrograma está {delta:+.2f} dB respecto a Welch en el bin del "
        f"tono; las dos vistas del mismo dato deben usar la misma escala"
    )


def test_spectrogram_uses_the_one_sided_density_normalisation():
    """
    Comprueba la fórmula, no sólo el resultado: la densidad unilateral es
    `|FFT(x*w)|^2 * 2/(fs*sum(w^2))`. Normalizar por `fs*N` deja un sesgo de
    10*log10(sum(w^2)/(2N)) = -7.3 dB con Hann.
    """
    processor = _processor()
    window = get_window("hann", processor.window_size)
    wrong = 1.0 / (processor.sample_rate * processor.window_size)
    right = 2.0 / (processor.sample_rate * np.sum(window ** 2))
    bias_db = 10 * np.log10(wrong / right)

    # El sesgo que tenía el código; si alguien revierte el fix, este número
    # explica cuánto se desplaza la vista.
    assert -7.5 < bias_db < -7.0, f"sesgo esperado ~-7.3 dB, calculado {bias_db:.2f}"

    result = _fill_with_tone(processor, 40.0)
    welch_db = np.asarray(result["power_spectrum"])
    column_db = np.asarray(result["spectrogram"]["power_matrix"][-1])
    peak = int(np.argmax(welch_db))
    # Y con el fix aplicado, la columna NO lleva ese sesgo.
    assert abs(column_db[peak] - welch_db[peak]) < abs(bias_db) / 2


def test_absolute_psd_level_of_a_known_tone():
    """
    Un seno de amplitud A tiene potencia A^2/2, concentrada en un bin de ancho
    equivalente de ruido. Integrar la PSD alrededor del pico debe recuperarla:
    ancla la escala en valor absoluto, no sólo la coherencia entre vistas.
    """
    amplitude = 2.0
    processor = _processor()
    result = _fill_with_tone(processor, 40.0, amplitude=amplitude)

    freqs = np.asarray(result["frequencies"])
    psd = np.asarray(result["power_linear"])

    df = float(freqs[1] - freqs[0])
    near_tone = np.abs(freqs - 40.0) <= 3.0
    integrated = float(np.sum(psd[near_tone]) * df)

    expected = amplitude ** 2 / 2
    assert 0.9 * expected < integrated < 1.1 * expected, (
        f"la potencia integrada del tono es {integrated:.4f}, se esperaba "
        f"~{expected:.4f} (A^2/2)"
    )
