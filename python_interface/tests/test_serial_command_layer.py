"""
Tests de la capa de comandos ASCII (ArduinoController._send_command_expect_ok).

Cubren las regresiones de la revisión:
- reset_to_defaults y get_current_parameters no tomaban el lock del puerto
- read_line filtraba el timeout modificado si saltaba una excepción
- se reintentaban 3 veces errores de validación deterministas del firmware
- se descartaban en silencio los campos 10-13 de STATUS (todo el bloque CFC)
"""
import threading

import pytest
import serial

import config
from serial_communication import ArduinoController, _is_permanent_error


class ScriptedSerial:
    """Puerto serie falso que responde con líneas predefinidas a cada write()."""

    def __init__(self, responses):
        # responses: lista de listas de bytes; una lista por cada write()
        self._responses = list(responses)
        self._pending = bytearray()
        self.writes = []
        self.timeout = 1.0
        self.is_open = True
        self.raise_on_readline = None

    @property
    def in_waiting(self) -> int:
        return len(self._pending)

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        if self._responses:
            for line in self._responses.pop(0):
                self._pending.extend(line)
        return len(data)

    def flush(self):
        pass

    def read(self, size: int = 1) -> bytes:
        chunk = bytes(self._pending[:size])
        del self._pending[:size]
        return chunk

    def readline(self) -> bytes:
        if self.raise_on_readline:
            raise self.raise_on_readline
        idx = self._pending.find(b'\n')
        if idx == -1:
            out = bytes(self._pending)
            self._pending.clear()
            return out
        out = bytes(self._pending[:idx + 1])
        del self._pending[:idx + 1]
        return out


def make_controller(responses) -> ArduinoController:
    ctrl = ArduinoController()
    ctrl.serial_port = ScriptedSerial(responses)
    ctrl.connected = True
    return ctrl


# ===== Clasificación de errores =====

@pytest.mark.parametrize("response,permanent", [
    ("ERROR:COEFF_OUT_OF_RANGE", True),
    ("ERROR:MAG_THRESHOLD_OUT_OF_RANGE", True),
    ("ERROR:CENTER_FREQ_OUT_OF_RANGE", True),
    ("ERROR:PHASE_TARGET_OUT_OF_RANGE", True),
    ("ERROR:STIM_MODE_MUST_BE_0_OR_1", True),
    ("ERROR:INVALID_ALL_PARAMS:3", False),
    ("ERROR:UNKNOWN_COMMAND:XYZ", False),
    ("ERROR:BUFFER_OVERFLOW", False),
])
def test_error_classification(response, permanent):
    assert _is_permanent_error(response) is permanent


def test_permanent_error_aborts_without_retrying():
    """Un error de rango es determinista: reintentar sólo malgasta ~6 s."""
    ctrl = make_controller([[b"ERROR:COEFF_OUT_OF_RANGE\n"]])
    ok, response = ctrl._send_command_expect_ok("SET_ALL:1,2,3\n")

    assert ok is False
    assert response == "ERROR:COEFF_OUT_OF_RANGE"
    assert len(ctrl.serial_port.writes) == 1, "no debe reintentar un error permanente"


def test_transient_error_is_retried():
    """Un error de parsing suele venir de corrupción; sí merece reintento."""
    ctrl = make_controller([
        [b"ERROR:INVALID_ALL_PARAMS:5\n"],
        [b"OK:ALL_SET:HILBERT_GAIN=0.6974\n"],
    ])
    ok, response = ctrl._send_command_expect_ok("SET_ALL:1,2,3\n")

    assert ok is True
    assert response.startswith("OK:")
    assert len(ctrl.serial_port.writes) == 2


def test_timeout_exhausts_all_retries():
    ctrl = make_controller([[], [], []])
    ok, response = ctrl._send_command_expect_ok("RESET\n")

    assert ok is False
    assert response is None
    assert len(ctrl.serial_port.writes) == 3


def test_disconnected_controller_reports_failure():
    ctrl = ArduinoController()
    ok, response = ctrl._send_command_expect_ok("RESET\n")
    assert (ok, response) == (False, None)


# ===== El lock del puerto ahora cubre TODOS los comandos =====

@pytest.mark.parametrize("method,args", [
    ("reset_to_defaults", ()),
    ("get_current_parameters", ()),
    ("send_stimulation_mode", (1,)),
])
def test_commands_acquire_the_port_lock(method, args):
    """
    Regresión: reset_to_defaults y get_current_parameters escribían y leían el
    puerto sin lock, en paralelo con el reader del stream de visualización.
    """
    ctrl = make_controller([[b"OK:DEFAULT_RESTORED\n"]])
    observed = []
    real_write = ctrl.serial_port.write

    def spy_write(data):
        # Dentro del comando, el lock debe estar tomado por este mismo hilo.
        observed.append(ctrl._port_lock.acquire(blocking=False))
        if observed[-1]:
            ctrl._port_lock.release()
        return real_write(data)

    ctrl.serial_port.write = spy_write

    # Un segundo hilo intenta el lock mientras el comando lo tiene.
    blocked = []

    def probe():
        blocked.append(ctrl._port_lock.acquire(blocking=False))
        if blocked[-1]:
            ctrl._port_lock.release()

    getattr(ctrl, method)(*args)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(timeout=5)

    assert observed, f"{method} no llegó a escribir en el puerto"
    # Fuera del comando el lock está libre otra vez.
    assert blocked == [True]


def test_get_estimator_status_queries_the_board_end_to_end():
    """
    Regresión: get_estimator_status llamaba a _send_command_expect_prefix, que no
    existía; POST /api/estimator devolvía 500 tras cambiar de estimador.
    """
    ctrl = make_controller([[b"ESTIMATOR:3,ECHT,0.00,10.00,0.012566371,0.00062831853,50.00,25.00\n"]])

    est = ctrl.get_estimator_status()

    assert ctrl.serial_port.writes == [b"GET_ESTIMATOR\n"]
    assert est is not None
    assert est["estimator_id"] == 3
    assert est["name"] == "ECHT"
    assert est["echt_fc_hz"] == pytest.approx(50.0)
    assert est["echt_bw_hz"] == pytest.approx(25.0)


def test_get_perf_telemetry_queries_the_board_end_to_end():
    ctrl = make_controller([[b"PERF:WIN=7,FS=5000.00,DSP_AVG=6.04,EST=ECHT,OVF=0\n"]])

    perf = ctrl.get_perf_telemetry()

    assert ctrl.serial_port.writes == [b"GET_PERF\n"]
    assert perf == {"win": 7, "fs": 5000.0, "dsp_avg": 6.04, "est": "ECHT", "ovf": 0}


def test_query_without_reply_returns_none():
    ctrl = make_controller([[], [], []])
    assert ctrl.get_estimator_status() is None


def test_reset_sends_reset_command():
    ctrl = make_controller([[b"OK:DEFAULT_RESTORED:HILBERT_GAIN=0.6974\n"]])
    assert ctrl.reset_to_defaults() is True
    assert ctrl.serial_port.writes == [b"RESET\n"]


# ===== read_line: restauración del timeout =====

def test_read_line_restores_timeout_on_success():
    ctrl = make_controller([[b"OK:X\n"]])
    ctrl.serial_port.timeout = 2.0
    ctrl.serial_port.write(b"cmd")

    assert ctrl.read_line(timeout=0.2) == "OK:X"
    assert ctrl.serial_port.timeout == 2.0


def test_read_line_restores_timeout_on_exception():
    """Regresión: el timeout corto se quedaba pegado tras una excepción."""
    ctrl = make_controller([])
    ctrl.serial_port.timeout = 2.0
    ctrl.serial_port.raise_on_readline = serial.SerialException("boom")

    assert ctrl.read_line(timeout=0.2) is None
    assert ctrl.serial_port.timeout == 2.0


# ===== GET_STATUS: parseo completo =====

def test_get_status_parses_cfc_block_and_new_fields():
    """
    Regresión: el parser saltaba de values[9] a values[14], descartando
    cfc_enabled, cfc_window_n, cfc_mvl y cfc_phase_angle.
    """
    status = (
        b"STATUS:0.0062435,0,-0.0062435,-1.986104,0.987513,"  # 0-4  biquad double
        b"200.0000,0.17453,1,"                                # 5-7  mag_mv, fase, delay
        b"0.7067,0.0000,"                                     # 8-9  hilbert_gain, phase_target
        b"1,5000,12.3400,-0.7854,"                            # 10-13 bloque CFC
        b"1,"                                                 # 14   stim_mode
        b"30.00,83\n"                                         # 15-16 center_freq, refractory
    )
    ctrl = make_controller([[status]])

    params = ctrl.get_current_parameters()

    assert params is not None
    assert params['b0'] == pytest.approx(0.0062435)
    assert params['a1'] == pytest.approx(-1.986104)
    assert params['magnitude_threshold'] == pytest.approx(200.0)
    assert params['hilbert_gain'] == pytest.approx(0.7067)
    assert params['cfc_enabled'] is True
    assert params['cfc_window_n'] == 5000
    assert params['cfc_mvl'] == pytest.approx(12.34)
    assert params['cfc_phase_angle'] == pytest.approx(-0.7854)
    assert params['stim_mode'] == 1
    assert params['center_freq'] == pytest.approx(30.0)
    assert params['refractory_samples'] == 83


def test_get_status_tolerates_older_firmware():
    """Firmware con respuesta corta (10 campos): el resto se rellena con valores neutros."""
    status = b"STATUS:0.0062435,0,-0.0062435,-1.986104,0.987513,200.0,0.1745,1,0.7067,0.0000\n"
    ctrl = make_controller([[status]])

    params = ctrl.get_current_parameters()

    assert params is not None
    assert params['stim_mode'] == 0
    assert params['cfc_enabled'] is False
    assert params['center_freq'] == config.DEFAULT_CENTER_FREQ


def test_get_status_rejects_truncated_response():
    ctrl = make_controller([[b"STATUS:1,2,3\n"]])
    assert ctrl.get_current_parameters() is None


# ===== Validación previa al puerto serie =====

def _valid_params(**overrides):
    params = {
        'b0': 0.0062435, 'b1': 0.0, 'b2': -0.0062435,
        'a1': -1.986104, 'a2': 0.987513,
        'magnitude_threshold': 200.0,
        'phase_threshold': 0.17453,
        'prediction_delay': 1,
        'center_freq': 30.0,
        'phase_target': 0.0,
    }
    params.update(overrides)
    return params


@pytest.mark.parametrize("overrides", [
    {'b0': config.MAX_IIR_COEFF_ABS + 1.0},
    {'a2': 1.05},  # inestable (polo fuera del círculo unitario)
    {'magnitude_threshold': config.MAG_THRESHOLD_MAX_MV + 1.0},
    {'phase_threshold': 4.0},
    {'phase_threshold': -0.1},
    {'prediction_delay': config.PREDICTION_DELAY_MAX + 1},
    {'center_freq': config.FREQ_MAX + 1},
    {'phase_target': -4.0},
])
def test_out_of_range_params_never_reach_the_port(overrides):
    ctrl = make_controller([[b"OK:ALL_SET\n"]])
    assert ctrl.send_filter_coefficients(_valid_params(**overrides)) is False
    assert ctrl.serial_port.writes == [], "no debe escribirse nada en el puerto"


def test_valid_params_are_sent():
    ctrl = make_controller([[b"OK:ALL_SET:HILBERT_GAIN=0.7067:REFRACTORY=83\n"]])
    assert ctrl.send_filter_coefficients(_valid_params()) is True

    sent = ctrl.serial_port.writes[0].decode()
    assert sent.startswith("SET_ALL:0.0062435,0,-0.0062435,-1.986104,0.987513,")
    assert sent.endswith("\n")
    assert len(sent.strip().split("SET_ALL:")[1].split(",")) == 10


def test_stim_mode_rejects_invalid_value():
    ctrl = make_controller([[b"OK:STIM_MODE_SET:1\n"]])
    assert ctrl.send_stimulation_mode(2) is False
    assert ctrl.serial_port.writes == []
