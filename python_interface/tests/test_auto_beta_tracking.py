"""
Seguimiento automático de la frecuencia beta: qué toca y qué NO toca.

El seguimiento reajusta el FILTRO cuando el pico beta se desplaza y, por
defecto, TAMBIÉN el retardo de predicción.

Hubo una época en la que no lo tocaba, y con razón: la fórmula de entonces
hacía depender el retardo del ancho de banda, que no afecta a la fase, así que
el seguimiento lo movía de forma absurda y congelarlo protegía el ajuste del
operador. La fórmula actual es

    PREDICTION_DELAY = periodo - (hilbert_delay mod periodo)

y depende SÓLO de fc. Al seguir el pico cambia el periodo: congelar el retardo
ya no protege nada, degrada la fase entregada.

Lo que sigue prohibido es que el seguimiento calcule el retardo por su cuenta.
La única fórmula admisible es la del panel de diseño, `estimate_total_delay()`.

El interruptor `delay_follows_tracking` (por defecto activado) permite volver al
comportamiento congelado, que es la condición `trackON_delayOFF` medida en la
campaña y publicada en la Fig. 4a. Sin él, el código publicado no podría
reproducir esa figura.
"""
import inspect

import pytest

import config
import web_server
from web_server import build_auto_beta_arduino_params, calculate_auto_beta_params


# ===== Lo que el seguimiento SÍ ajusta =====

@pytest.mark.parametrize("freq", [13.0, 15.0, 18.0, 20.0, 22.0, 25.0, 28.0, 30.0])
def test_tracking_sets_the_centre_frequency(freq):
    params = calculate_auto_beta_params(freq)
    assert params["center_freq"] == freq


@pytest.mark.parametrize("freq", [13.0, 15.0, 20.0, 25.0, 30.0])
def test_bandwidth_stays_inside_the_beta_band(freq):
    """El ancho se deriva de la distancia al borde de beta, acotado a [2, 15]."""
    params = calculate_auto_beta_params(freq)
    assert 2.0 <= params["bandwidth"] <= 15.0
    assert params["bandwidth"] == pytest.approx(
        max(2.0, min(max(freq - 13.0, 30.0 - freq), 15.0)))


def test_the_users_delay_is_cached_for_the_tracker():
    """
    El seguimiento corre dentro del bucle de /ws/data y no tiene acceso a la
    petición del usuario, así que el retardo tiene que estar en la caché de
    parámetros de UI, igual que los umbrales.
    """
    assert "prediction_delay" in web_server.current_ui_params, (
        "current_ui_params no guarda el retardo del usuario, así que el "
        "seguimiento no tiene de dónde leerlo"
    )
    assert web_server.current_ui_params["prediction_delay"] == config.DEFAULT_PREDICTION_DELAY


def test_send_to_arduino_caches_the_delay():
    """Al enviar parámetros hay que memorizar el retardo, no sólo los umbrales."""
    src = inspect.getsource(web_server.send_to_arduino)
    assert 'current_ui_params["prediction_delay"]' in src, (
        "POST /api/send-to-arduino no memoriza el retardo del usuario"
    )


def test_no_half_period_delay_formula_remains():
    """
    La fórmula propia del seguimiento era `medio_periodo - retardo_hilbert`.
    Anclar su desaparición evita que vuelva por copia-pega.
    """
    src = inspect.getsource(web_server)
    assert "half_period - hilbert_delay" not in src
    assert "DEFAULT_SAMPLE_RATE / (2 * new_freq)" not in src


def test_tracking_state_reports_the_delay_in_use():
    """
    El estado que se expone y se emite por WebSocket debe seguir informando del
    retardo activo — ahora el del usuario, no uno inventado.
    """
    assert "current_delay" in web_server.auto_beta_tracking


# ===== El retardo sigue al seguimiento (por defecto) =====

@pytest.mark.parametrize("freq", [13.0, 16.0, 20.0, 24.0, 30.0])
def test_tracking_returns_a_prediction_delay_by_default(freq):
    params = calculate_auto_beta_params(freq)
    assert "prediction_delay" in params, (
        "el seguimiento no devuelve retardo; la fase entregada se desvía en "
        "cuanto el pico beta se mueve"
    )


def test_tracking_returns_the_filter_parameters_and_the_delay():
    params = calculate_auto_beta_params(20.0)
    assert set(params) == {"center_freq", "bandwidth", "prediction_delay"}, (
        f"el seguimiento devuelve campos inesperados: {sorted(params)}"
    )


@pytest.mark.parametrize("freq", [13.0, 16.0, 20.0, 24.0, 30.0])
def test_the_delay_is_the_one_the_design_panel_would_recommend(freq):
    """
    No basta con que devuelva "un" retardo: tiene que ser EL MISMO que el panel.
    Dos fórmulas para lo mismo es el defecto que ya se corrigió una vez.
    """
    params = calculate_auto_beta_params(freq)
    iir = web_server.filter_calc.calculate_bandpass_coefficients(
        params["center_freq"], params["bandwidth"]
    )
    expected = web_server.filter_calc.estimate_total_delay(
        iir["center_delay_samples"], center_freq=freq
    )["recommended_prediction_delay"]
    assert params["prediction_delay"] == expected


def test_moving_the_beta_peak_moves_the_delay():
    """El síntoma que motiva todo el cambio."""
    at_20 = calculate_auto_beta_params(20.0)["prediction_delay"]
    at_24 = calculate_auto_beta_params(24.0)["prediction_delay"]
    assert at_20 != at_24


def test_the_delay_does_not_depend_on_the_bandwidth():
    """
    Invariante heredado de test_prediction_delay.py: el ancho de banda no
    desplaza la fase de la portadora, así que no puede entrar en el retardo.
    """
    calc = web_server.filter_calc
    narrow = calc.calculate_bandpass_coefficients(20.0, 3.0)
    wide = calc.calculate_bandpass_coefficients(20.0, 15.0)
    d_narrow = calc.estimate_total_delay(
        narrow["center_delay_samples"], center_freq=20.0
    )["recommended_prediction_delay"]
    d_wide = calc.estimate_total_delay(
        wide["center_delay_samples"], center_freq=20.0
    )["recommended_prediction_delay"]
    assert d_narrow == d_wide
    assert calculate_auto_beta_params(20.0)["prediction_delay"] == d_narrow


@pytest.mark.parametrize("freq", [13.0, 20.0, 30.0])
def test_the_tracked_delay_is_accepted_by_the_api_limits(freq):
    """Si el seguimiento propone algo que la API rechaza, el envío falla."""
    delay = calculate_auto_beta_params(freq)["prediction_delay"]
    assert config.PREDICTION_DELAY_MIN <= delay <= config.PREDICTION_DELAY_MAX


# ===== El interruptor =====

def test_the_switch_is_on_by_default():
    assert web_server.auto_beta_tracking["delay_follows_tracking"] is True


@pytest.mark.parametrize("freq", [16.0, 24.0])
def test_with_the_switch_off_the_operators_delay_is_left_alone(freq):
    """
    Condición trackON_delayOFF de la Fig. 4a. Si esto se rompe, el código
    publicado no puede reproducir una figura del propio artículo.
    """
    params = calculate_auto_beta_params(freq, delay_follows_tracking=False)
    assert "prediction_delay" not in params
    assert set(params) == {"center_freq", "bandwidth"}


# ===== build_auto_beta_arduino_params: el camino completo, no una búsqueda
# ===== de cadena. Extraída de websocket_data_stream para poder comprobar de
# ===== verdad qué llega a arduino_params y qué se informa junto a ello.

def test_with_the_switch_on_arduino_params_carries_the_tracked_delay():
    arduino_params, params, tracked_delay, delay_followed, _clamped = (
        build_auto_beta_arduino_params(20.0, delay_follows_tracking=True)
    )
    iir = web_server.filter_calc.calculate_bandpass_coefficients(
        20.0, params["bandwidth"]
    )
    expected = web_server.filter_calc.estimate_total_delay(
        iir["center_delay_samples"], center_freq=20.0
    )["recommended_prediction_delay"]

    assert delay_followed is True
    assert arduino_params["prediction_delay"] == expected
    assert tracked_delay == expected


def test_with_the_switch_off_arduino_params_carries_the_operators_delay(monkeypatch):
    monkeypatch.setitem(web_server.current_ui_params, "prediction_delay", 321)

    arduino_params, _params, tracked_delay, delay_followed, delay_clamped = (
        build_auto_beta_arduino_params(20.0, delay_follows_tracking=False)
    )

    assert delay_followed is False
    assert delay_clamped is False
    assert arduino_params["prediction_delay"] == 321
    assert tracked_delay == 321


@pytest.mark.parametrize("switch", [True, False])
def test_arduino_params_and_the_reported_delay_never_diverge(switch):
    """
    El invariante del hallazgo 2: lo que se manda y lo que se informa tienen
    que ser exactamente el mismo valor, en los dos estados del interruptor.
    """
    arduino_params, _params, tracked_delay, _followed, _clamped = (
        build_auto_beta_arduino_params(24.0, delay_follows_tracking=switch)
    )
    assert arduino_params["prediction_delay"] == tracked_delay


@pytest.mark.parametrize("switch", [True, False])
def test_the_switch_never_moves_the_phase_target(switch, monkeypatch):
    """El interruptor gobierna el retardo, nunca la fase objetivo."""
    monkeypatch.setitem(web_server.current_ui_params, "phase_target", 45.0)

    arduino_params, _params, _delay, _followed, _clamped = (
        build_auto_beta_arduino_params(20.0, delay_follows_tracking=switch)
    )

    expected_radians = 45.0 * (3.141592653589793 / 180.0)
    assert arduino_params["phase_target"] == pytest.approx(expected_radians)
