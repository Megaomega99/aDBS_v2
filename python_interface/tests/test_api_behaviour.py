"""
Tests de comportamiento de los endpoints HTTP.

Cubren las regresiones de la revisión:
- los modelos Pydantic no validaban nada (center_freq=5000 llegaba a scipy)
- la caché de stim_mode del backend no se resincronizaba tras RESET ni al
  conectar, de modo que el toggle de la UI mentía sobre el estado real
"""
import pytest
from fastapi.testclient import TestClient

import config
import web_server
from web_server import app

HOST = {"host": "localhost"}


@pytest.fixture
def client():
    return TestClient(app)


class FakeArduino:
    """Sustituto del ArduinoController para los tests de endpoints."""

    def __init__(self, connected=True, stim_mode=1, status_available=True):
        self.connected = connected
        self._stim_mode = stim_mode
        self._status_available = status_available
        self.reset_called = False
        self.sent_params = []

    def connect(self, port):
        self.connected = True
        return True

    def disconnect(self):
        self.connected = False

    def reset_to_defaults(self):
        self.reset_called = True
        self._stim_mode = 0
        return True

    def get_current_parameters(self):
        if not self._status_available:
            return None
        return {
            'b0_q15': 500, 'b1_q15': 0, 'b2_q15': -500,
            'a1_q15': -64256, 'a2_q15': 31768,
            'magnitude_threshold': 248.2, 'phase_threshold': 0.1745,
            'prediction_delay': 1, 'hilbert_gain': 0.6974, 'phase_target': 0.0,
            'cfc_enabled': False, 'cfc_window_n': 2024,
            'cfc_mvl': 0.0, 'cfc_phase_angle': 0.0,
            'stim_mode': self._stim_mode,
            'center_freq': 30.0, 'refractory_samples': 50,
        }

    def send_filter_coefficients(self, params):
        self.sent_params.append(params)
        return True

    def send_stimulation_mode(self, mode):
        self._stim_mode = mode
        return True


@pytest.fixture
def fake_arduino(monkeypatch):
    fake = FakeArduino()
    monkeypatch.setattr(web_server, "arduino", fake)
    # Estado inicial de la caché: "Amplitud", como si el usuario lo hubiese puesto.
    monkeypatch.setitem(web_server.current_ui_params, "stim_mode", 1)
    return fake


# ===== Validación de entrada =====

VALID_FILTER = {
    "center_freq": 30.0,
    "bandwidth": 10.0,
    "magnitude_threshold": 200.0,
    "phase_threshold": 10.0,
}


def test_calculate_filter_accepts_valid_parameters(client):
    response = client.post("/api/calculate-filter", json=VALID_FILTER, headers=HOST)
    assert response.status_code == 200
    assert response.json()["success"] is True


@pytest.mark.parametrize("overrides", [
    {"center_freq": config.FREQ_MAX + 1},
    {"center_freq": config.FREQ_MIN - 0.5},
    {"bandwidth": 0},
    {"bandwidth": config.BW_MAX + 1},
    {"magnitude_threshold": config.MAG_THRESHOLD_MAX_MV + 100},
    {"magnitude_threshold": -1},
    {"phase_threshold": config.PHASE_THRESHOLD_MAX_DEGREES + 1},
    {"phase_threshold": 0},
    {"prediction_delay": config.PREDICTION_DELAY_MAX + 1},
    {"prediction_delay": -1},
    {"phase_target": 200},
])
def test_calculate_filter_rejects_out_of_range(client, overrides):
    """Regresión: sin Field(ge/le) estos valores llegaban hasta scipy."""
    payload = {**VALID_FILTER, **overrides}
    response = client.post("/api/calculate-filter", json=payload, headers=HOST)
    assert response.status_code == 422, f"{overrides} debería rechazarse"


@pytest.mark.parametrize("overrides", [
    {"hfo_center_freq": config.HFO_FREQ_MAX + 10},
    {"hfo_center_freq": config.HFO_FREQ_MIN - 10},
    {"hfo_bandwidth": config.HFO_BW_MAX + 10},
    {"window_seconds": config.CFC_WINDOW_MAX_SECONDS + 1},
    {"window_seconds": 0},
])
def test_cfc_configure_rejects_out_of_range(client, overrides):
    payload = {"enabled": True, **overrides}
    response = client.post("/api/cfc/configure", json=payload, headers=HOST)
    assert response.status_code == 422, f"{overrides} debería rechazarse"


@pytest.mark.parametrize("overrides", [
    {"amp_freq_max": 500.0},                       # banda superaría Nyquist
    {"amp_freq_min": 300.0, "amp_freq_max": 100.0},  # min >= max
    {"phase_freq_min": 30.0, "phase_freq_max": 13.0},
    {"phase_freq_min": 1.0, "phase_bandwidth": 10.0},  # borde inferior <= 0
    {"window_seconds": 1000.0},
    {"amp_n_bins": 1},
])
def test_compute_pac_rejects_invalid_bands(client, overrides):
    response = client.post("/api/compute-pac", json=overrides, headers=HOST)
    assert response.status_code == 422, f"{overrides} debería rechazarse"


def test_stimulation_mode_rejects_invalid_mode(client):
    response = client.post("/api/stimulation-mode", json={"mode": 5}, headers=HOST)
    assert response.status_code == 422


def test_recording_filename_length_is_bounded(client):
    response = client.post(
        "/api/recording/start", json={"filename": "x" * 500}, headers=HOST
    )
    assert response.status_code == 422


# ===== Resincronización de stim_mode =====

def test_reset_arduino_resets_stim_mode_cache(client, fake_arduino):
    """
    Regresión: el firmware vuelve a STIM_MODE=0 en RESET, pero el backend
    seguía reportando el modo anterior y el toggle de la UI quedaba mintiendo.
    """
    assert client.get("/api/stimulation-mode", headers=HOST).json()["mode"] == 1

    response = client.post("/api/reset-arduino", headers=HOST)

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert fake_arduino.reset_called is True
    assert response.json()["stim_mode"] == config.DEFAULT_STIMULATION_MODE
    assert client.get("/api/stimulation-mode", headers=HOST).json()["mode"] == 0


def test_connect_seeds_stim_mode_from_board(client, fake_arduino):
    """Al conectar, la caché debe venir del GET_STATUS real, no de la sesión previa."""
    fake_arduino._stim_mode = 0
    web_server.current_ui_params["stim_mode"] = 1

    response = client.post("/api/connect", json={"port": "/dev/fake"}, headers=HOST)

    assert response.status_code == 200
    assert response.json()["stim_mode"] == 0
    assert web_server.current_ui_params["stim_mode"] == 0


def test_connect_falls_back_when_status_unavailable(client, fake_arduino):
    """Si GET_STATUS no responde, se asume el valor por defecto del firmware."""
    fake_arduino._status_available = False
    web_server.current_ui_params["stim_mode"] = 1

    response = client.post("/api/connect", json={"port": "/dev/fake"}, headers=HOST)

    assert response.status_code == 200
    assert response.json()["stim_mode"] == config.DEFAULT_STIMULATION_MODE


def test_arduino_status_endpoint_returns_full_status(client, fake_arduino):
    response = client.get("/api/arduino-status", headers=HOST)

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    # El bloque CFC debe estar presente: antes el parser lo descartaba.
    for key in ("cfc_enabled", "cfc_window_n", "cfc_mvl", "cfc_phase_angle",
                "center_freq", "refractory_samples", "stim_mode"):
        assert key in body["status"], f"falta {key} en /api/arduino-status"


def test_arduino_status_resyncs_cache(client, fake_arduino):
    fake_arduino._stim_mode = 0
    web_server.current_ui_params["stim_mode"] = 1

    client.get("/api/arduino-status", headers=HOST)

    assert web_server.current_ui_params["stim_mode"] == 0


def test_arduino_status_reports_disconnection(client, monkeypatch):
    monkeypatch.setattr(web_server, "arduino", FakeArduino(connected=False))
    response = client.get("/api/arduino-status", headers=HOST)
    assert response.status_code == 200
    assert response.json()["success"] is False


# ===== Resincronización de delay_follows_tracking al conectar el WS =====

def test_ws_connect_reports_the_real_delay_follows_state(client, monkeypatch):
    """
    Regresión: un cliente WS recién conectado (p.ej. tras recargar la página)
    no se enteraba de si el operador había apagado delay_follows_tracking en
    una sesión anterior; el HTML traía la casilla marcada por defecto sin
    que nada la corrigiera.
    """
    monkeypatch.setitem(web_server.auto_beta_tracking, "delay_follows_tracking", False)

    with client.websocket_connect("/ws") as ws:
        message = ws.receive_json()

    assert message == {"type": "auto_beta_delay_follows", "enabled": False}


def test_ws_connect_reports_the_default_delay_follows_state(client):
    with client.websocket_connect("/ws") as ws:
        message = ws.receive_json()

    assert message == {"type": "auto_beta_delay_follows", "enabled": True}


# ===== MVL normalizado: debe ser una función escalonada =====

def test_normalized_mvl_is_a_step_function():
    """
    Regresión: el MVL normalizado se recalculaba en cada muestra porque la media
    móvil del denominador se desliza continuamente. El firmware sólo actualiza
    cfc_mvl una vez por ventana, así que el resultado debe ser escalonado.

    Con el bug, la serie temporal de la interfaz recibía 1012 puntos/s y el tope
    de puntos de Plotly acababa mostrando sólo los últimos ~4 segundos.
    """
    tracker = web_server.NormalizedMvlTracker(window_samples=100)

    # El firmware repite el mismo MVL en cada trama y sólo cambia por ventana.
    # La envolvente HFO sí varía muestra a muestra (es una señal real).
    envelopes = [40.0 + (i % 7) for i in range(600)]
    raw_mvl = [10.0] * 200 + [20.0] * 200 + [20.0] * 200

    out = [tracker.update(m, e) for m, e in zip(raw_mvl, envelopes)]

    changes = sum(1 for a, b in zip(out, out[1:]) if a != b)
    assert changes <= 2, (
        f"el valor normalizado cambió {changes} veces; debería ser escalonado "
        f"(un cambio por actualización del firmware)"
    )


def test_normalized_mvl_recovers_the_ratio():
    """MVL_norm = mvl / amplitud HFO media."""
    tracker = web_server.NormalizedMvlTracker(window_samples=100)

    for _ in range(200):
        value = tracker.update(20.0, 50.0)

    assert value == pytest.approx(0.4, rel=1e-9)


def test_normalized_mvl_waits_for_enough_samples():
    """Con la media aún sin poblar no se debe publicar un cociente inventado."""
    tracker = web_server.NormalizedMvlTracker(window_samples=1000)
    assert tracker.update(20.0, 50.0) == 0.0


def test_normalized_mvl_resets_on_reconfigure():
    tracker = web_server.NormalizedMvlTracker(window_samples=100)
    for _ in range(200):
        tracker.update(20.0, 50.0)
    assert tracker.update(20.0, 50.0) > 0

    tracker.reset()
    assert tracker.update(20.0, 50.0) == 0.0
