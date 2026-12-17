"""
Tests de estimate_total_delay(): el retardo recomendado para estimular en la
misma fase de la señal real que se acaba de detectar en la filtrada.

QUÉ RETARDO CUENTA PARA LA FASE
-------------------------------
Sólo el del **filtro de Hilbert**. El biquad pasa-banda RBJ de ganancia unidad
tiene `H(f0) = 1` EXACTAMENTE en su frecuencia central: módulo 1 y fase 0. Su
retardo de grupo (que a bw estrecho llega a cientos de muestras) describe el
retardo de la ENVOLVENTE, no un desplazamiento de la fase de la portadora.

El FIR de Hilbert sí es un retardo real de la señal: el firmware lee
`hilbert_buffer[center_idx]`, que es la señal filtrada retrasada exactamente
(N-1)/2 = 25 muestras, así que la fase que publica corresponde a t-25.

    PREDICTION_DELAY = periodo - (retardo_hilbert mod periodo)

A 20 Hz: 101.20 - 25 = 76.20 -> 76 muestras.

REGRESIONES QUE ESTO ANCLA
--------------------------
1. `1.5 * periodo - retardo_filtros`, de un detector obsoleto que disparaba en
   el MÍNIMO de la filtrada. Devolvía NEGATIVOS: fc=20/bw=3 daba -70.7.
2. `periodo - (iir + hilbert) mod periodo`, que metía el retardo de grupo del
   IIR en el cálculo de fase. A 20 Hz/bw 5.2 sugería 54 muestras en lugar de 76:
   un error de 22 muestras = 79° de fase. Es el defecto que este módulo corrige.
"""
import numpy as np
import pytest
from scipy import signal

import config
from filter_calculator import FilterCalculator

HILBERT_DELAY = (config.HILBERT_TAPS - 1) / 2  # 25


@pytest.fixture(scope="module")
def calc():
    return FilterCalculator(fs=config.DEFAULT_SAMPLE_RATE)


# (fc, bw) reales del proyecto y del benchmark CMPB
REAL_CONFIGS = [
    (20.0, 3.0),     # Fase 3: seno
    (20.0, 5.2),     # el caso del informe: sugería 54, debe sugerir 76
    (22.5, 17.0),    # Fase 3: barrido FM
    (30.0, 10.0),    # defaults del proyecto
    (35.0, 10.0),    # Fase 4: STN
    (13.0, 10.0),    # borde inferior de beta
    (25.0, 8.0),
]


# ===== La premisa física: el IIR no desplaza la fase en su centro =====

@pytest.mark.parametrize("center_freq,bandwidth", REAL_CONFIGS)
def test_bandpass_has_zero_phase_shift_at_its_centre(calc, center_freq, bandwidth):
    """
    Es la razón por la que el retardo de grupo del IIR NO entra en el cálculo.
    Si alguien cambiara la topología del filtro por una que sí desfase en el
    centro, este test avisa de que hay que revisar la fórmula.
    """
    r = calc.calculate_bandpass_coefficients(center_freq, bandwidth)
    w0 = 2 * np.pi * center_freq / config.DEFAULT_SAMPLE_RATE
    _, h = signal.freqz(np.asarray(r["b"]), np.asarray(r["a"]), worN=[w0])

    assert abs(h[0]) == pytest.approx(1.0, abs=1e-9), "el pico no es de ganancia unidad"
    assert np.angle(h[0]) == pytest.approx(0.0, abs=1e-9), (
        f"fc={center_freq} bw={bandwidth}: el biquad desfasa "
        f"{np.rad2deg(np.angle(h[0])):.4f}° en su centro"
    )


@pytest.mark.parametrize("center_freq,bandwidth", REAL_CONFIGS)
def test_iir_group_delay_is_not_used_for_the_phase_prediction(calc, center_freq, bandwidth):
    """
    El retardo recomendado debe ser INDEPENDIENTE del ancho de banda: el ancho
    cambia el retardo de grupo del IIR (mucho), pero no la fase en el centro.
    """
    r = calc.calculate_bandpass_coefficients(center_freq, bandwidth)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=center_freq)

    period = config.DEFAULT_SAMPLE_RATE / center_freq
    expected = period - (HILBERT_DELAY % period)

    assert d["total_delay_samples"] == pytest.approx(expected), (
        f"fc={center_freq} bw={bandwidth}: el retardo de grupo del IIR "
        f"({r['center_delay_samples']:.1f} muestras) se está colando en el cálculo"
    )


def test_recommendation_does_not_depend_on_bandwidth(calc):
    """Mismo fc, anchos muy distintos -> misma recomendación."""
    fc = 20.0
    values = {}
    for bw in (3.0, 5.2, 9.0, 15.0):
        r = calc.calculate_bandpass_coefficients(fc, bw)
        d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=fc)
        values[bw] = d["recommended_prediction_delay"]

    assert len(set(values.values())) == 1, (
        f"la recomendación cambia con el ancho de banda: {values}"
    )


# ===== El caso concreto del informe =====

def test_twenty_hz_recommends_correct_delay(calc):
    """
    A 20 Hz y 5000 Hz el periodo son 250.0 muestras y el Hilbert de 127 taps
    retrasa exactamente 63 muestras (12.60 ms), así que hay que esperar 187.
    """
    fc = 20.0
    r = calc.calculate_bandpass_coefficients(fc, 5.2)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=fc)

    assert d["period_samples"] == pytest.approx(250.0, abs=0.01)
    assert d["phase_delay_samples"] == pytest.approx(63.0)
    assert d["total_delay_samples"] == pytest.approx(187.0, abs=0.01)
    assert d["recommended_prediction_delay"] == 187


def test_the_residual_phase_error_is_negligible(calc):
    """
    Comprobación de cierre: con el retardo recomendado, el desfase acumulado
    entre la fase real y el instante del estímulo debe ser ~0 módulo 360°.
    """
    for fc, bw in REAL_CONFIGS:
        r = calc.calculate_bandpass_coefficients(fc, bw)
        d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=fc)

        total = HILBERT_DELAY + d["recommended_prediction_delay"]
        degrees = (total * 360.0 * fc / config.DEFAULT_SAMPLE_RATE) % 360.0
        error = min(degrees, 360.0 - degrees)

        # El redondeo a muestra entera deja como mucho medio paso de muestra.
        limit = 0.5 * 360.0 * fc / config.DEFAULT_SAMPLE_RATE + 1e-9
        assert error <= limit, (
            f"fc={fc} bw={bw}: con delay={d['recommended_prediction_delay']} "
            f"el estímulo cae a {error:.2f}° de la fase objetivo (límite {limit:.2f}°)"
        )


# ===== Invariantes generales =====

@pytest.mark.parametrize("center_freq,bandwidth", REAL_CONFIGS)
def test_recommended_delay_is_always_positive(calc, center_freq, bandwidth):
    r = calc.calculate_bandpass_coefficients(center_freq, bandwidth)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=center_freq)
    assert d["recommended_prediction_delay"] > 0


@pytest.mark.parametrize("center_freq,bandwidth", REAL_CONFIGS)
def test_recommended_delay_never_exceeds_one_period(calc, center_freq, bandwidth):
    """La fase objetivo reaparece cada periodo: la espera está en (0, periodo]."""
    r = calc.calculate_bandpass_coefficients(center_freq, bandwidth)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=center_freq)
    assert 0 < d["total_delay_samples"] <= d["period_samples"] + 1e-9


@pytest.mark.parametrize("center_freq,bandwidth", REAL_CONFIGS)
def test_recommended_delay_is_accepted_by_the_api_limits(calc, center_freq, bandwidth):
    r = calc.calculate_bandpass_coefficients(center_freq, bandwidth)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=center_freq)
    assert (config.PREDICTION_DELAY_MIN
            <= d["recommended_prediction_delay"]
            <= config.PREDICTION_DELAY_MAX)


def test_high_frequency_wraps_the_hilbert_delay(calc):
    """Si el periodo es menor que 25 muestras, el módulo descuenta ciclos."""
    fc = 200.0
    r = calc.calculate_bandpass_coefficients(fc, 20.0)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=fc)

    period = config.DEFAULT_SAMPLE_RATE / fc  # 10.12
    assert period < HILBERT_DELAY
    assert d["total_delay_samples"] == pytest.approx(period - (HILBERT_DELAY % period))
    assert 0 < d["total_delay_samples"] <= period


# El periodo baja de las 25 muestras del Hilbert a partir de fs/25 = 80.96 Hz.
# Por encima de ahí una resta directa (periodo - 25) daría NEGATIVO, así que esta
# es la zona donde una implementación ingenua se rompe. El firmware acepta
# center_freq hasta 500 Hz, así que es alcanzable.
CROSSOVER_FREQS = [80.0, 80.96, 81.0, 100.0, 150.0, 200.0, 250.0, 300.0, 400.0, 500.0]


@pytest.mark.parametrize("center_freq", CROSSOVER_FREQS)
def test_above_the_crossover_the_naive_subtraction_would_break(calc, center_freq):
    """
    Comprueba a la vez que la resta directa fallaría y que el módulo no.
    """
    period = config.DEFAULT_SAMPLE_RATE / center_freq
    bw = max(2.0, min(center_freq * 0.3, 100.0))
    r = calc.calculate_bandpass_coefficients(center_freq, bw)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=center_freq)

    naive = period - HILBERT_DELAY
    if center_freq > config.DEFAULT_SAMPLE_RATE / HILBERT_DELAY:
        assert naive < 0, "el caso ya no está por encima del cruce"

    assert 0 <= d["total_delay_samples"] <= period + 1e-9
    assert d["total_delay_samples"] == pytest.approx(
        period - (HILBERT_DELAY % period), abs=1e-9)
    assert (config.PREDICTION_DELAY_MIN
            <= d["recommended_prediction_delay"]
            <= config.PREDICTION_DELAY_MAX)


@pytest.mark.parametrize("center_freq", CROSSOVER_FREQS)
def test_phase_error_above_the_crossover_is_bounded_by_the_sample_grid(calc, center_freq):
    """
    Documenta la limitación real de esta zona: el error de fase que queda NO es
    de la fórmula sino de la rejilla de 2024 Hz. Una muestra son 360*fc/fs
    grados (88.9° a 500 Hz), así que redondear al entero deja como mucho medio
    paso. En beta (13-30 Hz) eso son <=2.7°; a 500 Hz, hasta 44°.
    """
    bw = max(2.0, min(center_freq * 0.3, 100.0))
    r = calc.calculate_bandpass_coefficients(center_freq, bw)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=center_freq)

    total = HILBERT_DELAY + d["recommended_prediction_delay"]
    degrees = (total * 360.0 * center_freq / config.DEFAULT_SAMPLE_RATE) % 360.0
    error = min(degrees, 360.0 - degrees)
    grid_limit = 0.5 * 360.0 * center_freq / config.DEFAULT_SAMPLE_RATE + 1e-9

    assert error <= grid_limit, (
        f"fc={center_freq}: error {error:.2f}° por encima del suelo de la "
        f"rejilla ({grid_limit:.2f}°), así que no es cuantización — revisar"
    )


def test_the_iir_delay_is_still_reported(calc):
    """
    Se sigue informando del retardo de grupo del IIR: es real y determina la
    latencia de DETECCIÓN (cuándo la envolvente cruza el umbral). Sólo deja de
    entrar en el cálculo de FASE.
    """
    r = calc.calculate_bandpass_coefficients(20.0, 5.2)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=20.0)

    assert d["iir_delay_samples"] == pytest.approx(r["center_delay_samples"])
    assert d["iir_delay_samples"] > 100, "el caso debe tener un IIR de retardo grande"
    assert d["hilbert_delay_samples"] == pytest.approx(HILBERT_DELAY)
    # Y el total de los filtros, para la latencia de envolvente.
    assert d["filter_delay_samples"] == pytest.approx(
        r["center_delay_samples"] + HILBERT_DELAY)


def test_old_formulas_are_not_reintroduced(calc):
    """Ancla las dos regresiones históricas a la vez."""
    for fc, bw in ((20.0, 3.0), (20.0, 5.2), (35.0, 10.0)):
        r = calc.calculate_bandpass_coefficients(fc, bw)
        period = config.DEFAULT_SAMPLE_RATE / fc
        filter_delay = r["center_delay_samples"] + HILBERT_DELAY
        d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=fc)
        got = d["total_delay_samples"]

        v1 = 1.5 * period - filter_delay                 # fórmula obsoleta 1
        v2 = period - (filter_delay % period)            # fórmula obsoleta 2
        assert not np.isclose(got, v1), f"fc={fc}: volvió la fórmula 1.5*periodo"
        assert not np.isclose(got, v2), (
            f"fc={fc} bw={bw}: volvió a meterse el retardo de grupo del IIR "
            f"(daría {v2:.2f} en vez de {got:.2f})"
        )


def test_clamping_is_reported(calc):
    """A frecuencias muy bajas el periodo supera el máximo configurable."""
    fc = 1.0
    r = calc.calculate_bandpass_coefficients(fc, 1.0)
    d = calc.estimate_total_delay(r["center_delay_samples"], center_freq=fc)

    assert d["recommended_clamped"] is True
    assert d["recommended_raw_samples"] > config.PREDICTION_DELAY_MAX
    assert d["recommended_prediction_delay"] == config.PREDICTION_DELAY_MAX


def test_without_center_freq_only_reports_the_filter_delay(calc):
    """Sin fc no se puede predecir el siguiente ciclo."""
    d = calc.estimate_total_delay(50.0)

    assert d["period_samples"] == 0.0
    assert d["total_delay_samples"] == pytest.approx(50.0 + HILBERT_DELAY)
    assert d["recommended_clamped"] is False
