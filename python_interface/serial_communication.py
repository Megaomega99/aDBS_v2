"""
Módulo de comunicación serial v2 con ESP32-S3-DevKitC-1-N32R16V (USB-Serial-JTAG)

Implementa el protocolo bidireccional de aDBS 2.0v sobre el puerto USB nativo
(/dev/ttyACM0), separado físicamente de los logs de consola en UART0 (/dev/ttyUSB0):

CANAL DE COMANDOS (texto ASCII terminado en '\n'):
- SET_ALL:b0,b1,b2,a1,a2,mag_mv,phase_rad,delay,center_freq,phase_target
  Coeficientes IIR biquad normalizados en doble precisión (double), umbral de
  magnitud directamente en milivoltios calibrados (mV).
- SET_CFC:enabled,window_N,hfo_b0,hfo_b1,hfo_b2,hfo_a1,hfo_a2,hfo_center_freq
- SET_STIM_MODE:<0|1>
- GET_STATUS / GET_INFO / RESET

CANAL DE DATOS BINARIO v2 (little-endian, 36 bytes total, 34 bytes payload):
  [0xAA][0x55] | Idx(u32) | Raw_mV(f32) | Filtered_mV(f32) | Env_mV(f32)
  | Phase_rad(f32) | Pulse(u8) | HFO_Env_mV(f32) | MVL_mV(f32)
  | MVL_Phase_rad(f32) | CRC_XOR(u8)
- Tasa de stream: 1000.000 Hz exactos (decimado 5:1 con promedio anti-alias
  desde 5000.000 Hz en Core 1).
"""

import logging
import math
import serial
import struct
import threading
import time
from typing import Dict, Optional, Tuple

import config


logger = logging.getLogger(__name__)

_PERMANENT_ERROR_MARKERS = (
    "OUT_OF_RANGE",
    "MUST_BE_0_OR_1",
)

# Struct de payload v2: 34 bytes exactos (33 datos + 1 checksum XOR)
_PACKET_V2_STRUCT = struct.Struct('<IffffBfffB')


def _is_permanent_error(response: str) -> bool:
    """True si el ERROR: del firmware es una validación determinista."""
    return any(marker in response for marker in _PERMANENT_ERROR_MARKERS)


def _validate_biquad_coeffs(b0: float, b1: float, b2: float, a1: float, a2: float) -> bool:
    """Verifica finitud, cota máxima y estabilidad de Jury (polos dentro de |z| < 1)."""
    for val in (b0, b1, b2, a1, a2):
        if not math.isfinite(val) or abs(val) > config.MAX_IIR_COEFF_ABS:
            return False
    if abs(a2) >= 1.0 or abs(a1) >= (1.0 + a2):
        return False
    return True


class ArduinoController:
    """
    Controlador de comunicación serial v2 con la placa ESP32-S3 (mantiene el
    nombre de clase para compatibilidad con web_server.py y tests).
    """

    def __init__(self, baudrate: int = config.SERIAL_BAUDRATE, timeout: float = 2.0):
        self.baudrate = baudrate
        self.timeout = timeout
        self.serial_port: Optional[serial.Serial] = None
        self.connected = False
        self._port_lock = threading.RLock()

    def connect(self, port: str) -> bool:
        """
        Conecta al puerto USB-Serial-JTAG (/dev/ttyACM0) sin forzar reset del MCU.
        """
        with self._port_lock:
            self.disconnect()
            try:
                ser = serial.Serial()
                ser.port = port
                ser.baudrate = self.baudrate
                ser.timeout = self.timeout
                ser.write_timeout = self.timeout
                # Evitar toggle de DTR/RTS para no reiniciar la ESP32-S3 al abrir /dev/ttyACM0
                ser.dtr = False
                ser.rts = False
                ser.open()

                self.serial_port = ser
                time.sleep(0.15)
                self.serial_port.reset_input_buffer()
                self.serial_port.reset_output_buffer()

                self.connected = True
                return True

            except serial.SerialException as e:
                logger.error("Error al conectar con %s: %s", port, e)
                self.serial_port = None
                self.connected = False
                return False

    def disconnect(self):
        """Desconecta y libera el descriptor de puerto de forma atómica."""
        with self._port_lock:
            if self.serial_port and self.serial_port.is_open:
                self.serial_port.close()
            self.serial_port = None
            self.connected = False

    def _send_command_expect_ok(
        self,
        cmd: str,
        expected_prefix: str = "OK:",
        max_retries: int = 3,
    ) -> Tuple[bool, Optional[str]]:
        if not self.connected or not self.serial_port:
            logger.error("No hay conexión con la placa; se descarta %r", cmd.strip())
            return False, None

        with self._port_lock:
            for attempt in range(max_retries):
                if attempt > 0:
                    logger.info("Reintento %d/%d de %r", attempt + 1, max_retries, cmd.strip())

                try:
                    time.sleep(0.02)
                    if self.serial_port.in_waiting > 0:
                        discarded = self.serial_port.read(self.serial_port.in_waiting)
                        logger.debug("Buffer limpiado: %d bytes", len(discarded))

                    self.serial_port.write(cmd.encode('ascii'))
                    self.serial_port.flush()

                    # El firmware entra en commandMode 200 ms; breve pausa antes de leer
                    time.sleep(0.08)

                    for _ in range(10):
                        response = self.read_line(timeout=0.2)
                        if not response:
                            break

                        logger.debug("  <- %s", response)

                        if response.startswith(expected_prefix):
                            return True, response

                        if response.startswith("ERROR:"):
                            if _is_permanent_error(response):
                                logger.error("Firmware rechazó %r: %s", cmd.strip(), response)
                                return False, response
                            logger.warning("Error transitorio del firmware: %s", response)
                            break

                except serial.SerialException as exc:
                    logger.error("Error serial al enviar %r: %s", cmd.strip(), exc)
                    return False, None
                except Exception:
                    logger.exception("Error inesperado al enviar %r", cmd.strip())
                    return False, None

        logger.warning("Sin confirmación de %r tras %d intentos", cmd.strip(), max_retries)
        return False, None

    def _send_command_expect_prefix(self, cmd: str, prefix: str) -> Optional[str]:
        """Envía una consulta (GET_*) y devuelve la línea que empieza por `prefix`, o None."""
        ok, response = self._send_command_expect_ok(cmd, expected_prefix=prefix)
        return response if ok else None

    def send_filter_coefficients(self, params: Dict) -> bool:
        """
        Envía coeficientes IIR normalizados (double) y umbrales en mV vía SET_ALL.

        Protocolo ASCII:
          SET_ALL:b0,b1,b2,a1,a2,mag_mv,phase_rad,delay,center_freq,phase_target\n
        """
        if not self.connected or not self.serial_port:
            logger.error("No hay conexión con la placa")
            return False

        try:
            b0 = float(params['b0'])
            b1 = float(params['b1'])
            b2 = float(params['b2'])
            a1 = float(params['a1'])
            a2 = float(params['a2'])

            if not _validate_biquad_coeffs(b0, b1, b2, a1, a2):
                logger.error("Coeficientes biquad inválidos o inestables: b=(%s,%s,%s) a=(%s,%s)",
                             b0, b1, b2, a1, a2)
                return False

            mag_threshold_mv = float(params['magnitude_threshold'])
            if not math.isfinite(mag_threshold_mv) or not (0.0 <= mag_threshold_mv <= config.MAG_THRESHOLD_MAX_MV):
                logger.error("magnitude_threshold = %s mV fuera de rango [0, %s]",
                             mag_threshold_mv, config.MAG_THRESHOLD_MAX_MV)
                return False

            phase_threshold = float(params['phase_threshold'])
            if not math.isfinite(phase_threshold) or not (0.0 <= phase_threshold <= config.PHASE_RADIANS_LIMIT):
                logger.error("phase_threshold = %s fuera del rango [0, %.2f] rad",
                             phase_threshold, config.PHASE_RADIANS_LIMIT)
                return False

            prediction_delay = int(params['prediction_delay'])
            if not (config.PREDICTION_DELAY_MIN <= prediction_delay <= config.PREDICTION_DELAY_MAX):
                logger.error("prediction_delay = %s fuera de rango [%d, %d]",
                             prediction_delay, config.PREDICTION_DELAY_MIN, config.PREDICTION_DELAY_MAX)
                return False

            center_freq = float(params.get('center_freq', config.DEFAULT_CENTER_FREQ))
            if not math.isfinite(center_freq) or not (config.FREQ_MIN <= center_freq <= config.FREQ_MAX):
                logger.error("center_freq = %s fuera de rango [%s, %s] Hz",
                             center_freq, config.FREQ_MIN, config.FREQ_MAX)
                return False

            phase_target = float(params.get('phase_target', 0.0))
            if not math.isfinite(phase_target) or not (-config.PHASE_RADIANS_LIMIT <= phase_target <= config.PHASE_RADIANS_LIMIT):
                logger.error("phase_target = %s fuera del rango [-π, π]", phase_target)
                return False

            cmd = (
                f"SET_ALL:"
                f"{b0:.10g},{b1:.10g},{b2:.10g},{a1:.10g},{a2:.10g},"
                f"{mag_threshold_mv:.4f},"
                f"{phase_threshold:.6f},"
                f"{prediction_delay},"
                f"{center_freq:.2f},"
                f"{phase_target:.6f}\n"
            )

            logger.info(
                "SET_ALL -> b=(%.6g,%.6g,%.6g) a=(%.6g,%.6g) mag=%.2f mV "
                "fase=%.5f rad (%.1f°) delay=%d fc=%.2f Hz objetivo=%.5f rad (%.1f°)",
                b0, b1, b2, a1, a2,
                mag_threshold_mv,
                phase_threshold, math.degrees(phase_threshold),
                prediction_delay, center_freq,
                phase_target, math.degrees(phase_target),
            )

            ok, response = self._send_command_expect_ok(cmd)
            if ok:
                logger.info("Parámetros configurados correctamente (%s)", response)
            return ok

        except (KeyError, TypeError, ValueError):
            logger.exception("Parámetros de filtro malformados")
            return False

    def reset_to_defaults(self) -> bool:
        """Restaura los parámetros por defecto en la ESP32-S3."""
        logger.info("Restaurando valores por defecto en ESP32-S3")
        ok, response = self._send_command_expect_ok("RESET\n")
        if ok:
            logger.info("Valores por defecto restaurados (%s)", response)
        return ok

    def get_current_parameters(self) -> Optional[Dict]:
        """Consulta GET_STATUS al firmware (17 campos, biquad double + umbrales mV)."""
        ok, response = self._send_command_expect_ok("GET_STATUS\n", expected_prefix="STATUS:")
        if not ok or not response:
            return None

        try:
            values = response.split(':', 1)[1].split(',')
        except IndexError:
            logger.error("Respuesta STATUS malformada: %r", response)
            return None

        if len(values) < 8:
            logger.error("STATUS con %d campos, se esperaban al menos 8", len(values))
            return None

        def _get(index: int, caster, default):
            if index >= len(values):
                return default
            try:
                return caster(values[index])
            except (TypeError, ValueError):
                logger.warning("Campo STATUS[%d]=%r no parseable", index, values[index])
                return default

        params = {
            'b0': _get(0, float, 0.0),
            'b1': _get(1, float, 0.0),
            'b2': _get(2, float, 0.0),
            'a1': _get(3, float, 0.0),
            'a2': _get(4, float, 0.0),
            'magnitude_threshold': _get(5, float, 0.0),
            'phase_threshold': _get(6, float, 0.0),
            'prediction_delay': _get(7, int, 0),
            'hilbert_gain': _get(8, float, 0.0),
            'phase_target': _get(9, float, 0.0),
            'cfc_enabled': bool(_get(10, int, 0)),
            'cfc_window_n': _get(11, int, 0),
            'cfc_mvl': _get(12, float, 0.0),
            'cfc_phase_angle': _get(13, float, 0.0),
            'stim_mode': _get(14, int, 0),
            'center_freq': _get(15, float, config.DEFAULT_CENTER_FREQ),
            'refractory_samples': _get(16, int, 0),
        }
        logger.info("Parámetros obtenidos del firmware (%d campos)", len(values))
        return params

    def send_cfc_config(self, params: Dict) -> bool:
        """Envía configuración CFC/MVL (biquad HFO en double) vía SET_CFC."""
        try:
            enabled = bool(params['enabled'])
            window_n = int(params['window_n'])
            hfo_b0 = float(params['hfo_b0'])
            hfo_b1 = float(params['hfo_b1'])
            hfo_b2 = float(params['hfo_b2'])
            hfo_a1 = float(params['hfo_a1'])
            hfo_a2 = float(params['hfo_a2'])
            hfo_center = float(params['hfo_center_freq'])

            if not (config.CFC_WINDOW_MIN_SAMPLES <= window_n <= config.CFC_WINDOW_MAX_SAMPLES):
                logger.error("window_n=%d fuera de rango [%d, %d]",
                             window_n, config.CFC_WINDOW_MIN_SAMPLES, config.CFC_WINDOW_MAX_SAMPLES)
                return False

            if enabled and not _validate_biquad_coeffs(hfo_b0, hfo_b1, hfo_b2, hfo_a1, hfo_a2):
                logger.error("Coeficientes HFO inválidos o inestables")
                return False

            cmd = (
                f"SET_CFC:"
                f"{1 if enabled else 0},"
                f"{window_n},"
                f"{hfo_b0:.10g},{hfo_b1:.10g},{hfo_b2:.10g},{hfo_a1:.10g},{hfo_a2:.10g},"
                f"{hfo_center:.2f}\n"
            )
        except (KeyError, TypeError, ValueError):
            logger.exception("Parámetros CFC malformados")
            return False

        logger.info("SET_CFC -> %s", cmd.strip())
        ok, response = self._send_command_expect_ok(cmd)
        if ok:
            logger.info("CFC configurado correctamente (%s)", response)
        return ok

    def send_stimulation_mode(self, mode: int) -> bool:
        """Envía modo de estimulación: 0=Phase+Amplitude (10 ms), 1=Amplitude (130 Hz · 3 ms)."""
        if mode not in (0, 1):
            logger.error("mode=%s debe ser 0 o 1", mode)
            return False

        logger.info("SET_STIM_MODE -> %d", mode)
        ok, response = self._send_command_expect_ok(
            f"SET_STIM_MODE:{mode}\n", expected_prefix="OK:STIM_MODE_SET"
        )
        if ok:
            logger.info("Modo de estimulación aplicado (%s)", response)
        return ok

    def set_estimator(self, estimator_id: int) -> Tuple[bool, str]:
        """Select runtime phase estimator: 0=HILBERT127, 1=OSCILLTRACK, 2=SSPE, 3=ECHT."""
        if estimator_id not in (0, 1, 2, 3):
            logger.error("estimator_id=%s debe estar en 0..3", estimator_id)
            return False, "ERROR:INVALID_ESTIMATOR_TYPE"

        logger.info("SET_ESTIMATOR -> %d", estimator_id)
        return self._send_command_expect_ok(
            f"SET_ESTIMATOR:{estimator_id}\n", expected_prefix="OK:ESTIMATOR_SET"
        )

    def get_estimator_status(self) -> Optional[Dict]:
        """Query GET_ESTIMATOR and parse active estimator parameters."""
        response = self._send_command_expect_prefix("GET_ESTIMATOR\n", "ESTIMATOR:")
        if response is None:
            return None

        parts = response[len("ESTIMATOR:"):].split(",")
        if len(parts) < 8:
            logger.error("Respuesta GET_ESTIMATOR malformada: %s", response)
            return None

        try:
            return {
                "estimator_id": int(parts[0]),
                "name": parts[1].strip(),
                "last_ci95_deg": float(parts[2]),
                "sspe_ci_gate_deg": float(parts[3]),
                "oscill_gain_g": float(parts[4]),
                "oscill_dc_gain": float(parts[5]),
                "echt_fc_hz": float(parts[6]),
                "echt_bw_hz": float(parts[7]),
            }
        except ValueError:
            logger.exception("Error parseando GET_ESTIMATOR: %s", response)
            return None

    def set_oscilltrack_params(self, gain_g: float, dc_gain: float) -> bool:
        """Configure OscillTrack LMS gain g and slow DC tracker gain g_dc."""
        cmd = f"SET_OSCILLTRACK:{float(gain_g):.10g},{float(dc_gain):.10g}\n"
        logger.info("SET_OSCILLTRACK -> %s", cmd.strip())
        ok, _ = self._send_command_expect_ok(cmd, expected_prefix="OK:OSCILLTRACK_SET")
        return ok

    def set_sspe_command(self, cmd_str: str) -> Tuple[bool, str]:
        """Download a formatted SET_SSPE:... LTI Kalman bank to the ESP32-S3."""
        clean = cmd_str.strip()
        if not clean.startswith("SET_SSPE:"):
            return False, "ERROR:INVALID_SSPE_COMMAND"
        logger.info("SET_SSPE -> %s", clean)
        return self._send_command_expect_ok(clean + "\n", expected_prefix="OK:SSPE_SET")

    def set_echt_params(self, fc_hz: float, bw_hz: float, min_amp_mv: float = 0.0) -> bool:
        """Configure ecHT center frequency, causal Butterworth bandwidth, and amplitude gate."""
        cmd = f"SET_ECHT:{float(fc_hz):.4f},{float(bw_hz):.4f},{float(min_amp_mv):.4f}\n"
        logger.info("SET_ECHT -> %s", cmd.strip())
        ok, _ = self._send_command_expect_ok(cmd, expected_prefix="OK:ECHT_SET")
        return ok

    def get_perf_telemetry(self) -> Optional[Dict]:
        """Query GET_PERF to inspect latest 1-second Core 1 cycle timings."""
        response = self._send_command_expect_prefix("GET_PERF\n", "PERF:")
        if response is None:
            return None

        out: Dict[str, object] = {}
        for item in response[len("PERF:"):].split(","):
            if "=" not in item:
                continue
            k, v = item.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k in ("win", "ovf"):
                try:
                    out[k] = int(v)
                except ValueError:
                    out[k] = v
            elif k == "est":
                out[k] = v
            else:
                try:
                    out[k] = float(v)
                except ValueError:
                    out[k] = v
        return out if out else None

    def read_line(self, timeout: Optional[float] = None) -> Optional[str]:
        """Lee una línea ASCII ignorando tramas binarias en vuelo."""
        if not self.connected or not self.serial_port:
            return None

        old_timeout = self.serial_port.timeout
        try:
            if timeout is not None:
                self.serial_port.timeout = timeout

            deadline = time.monotonic() + (timeout if timeout is not None else old_timeout or 1.0)
            for _ in range(100):
                raw_line = self.serial_port.readline()
                if not raw_line:
                    if time.monotonic() >= deadline:
                        break
                    continue
                if b'\xaa\x55' in raw_line or b'\xaa\xaa' in raw_line:
                    continue

                line = raw_line.decode('utf-8', errors='ignore').strip()
                if line and sum(1 for c in line if ord(c) > 127) < len(line) / 2:
                    return line
            return None

        except serial.SerialException as exc:
            logger.error("Error serial al leer línea: %s", exc)
            return None
        except Exception:
            logger.exception("Error inesperado al leer línea")
            return None
        finally:
            try:
                self.serial_port.timeout = old_timeout
            except Exception:
                pass

    def read_visualization_data(self) -> Optional[Dict[str, float]]:
        """
        Lee un paquete binario v2 (36 bytes total, 34 payload) en mV calibrados.

        Conversión a unidades físicas para el resto del backend / CSV / UI:
        - voltage:      raw_mv / 1000.0  (V)
        - filtered:     filtered_mv / 1000.0  (V)
        - magnitude:    envelope_mv  (mV)
        - hfo_envelope: hfo_env_mv   (mV)
        - mvl:          mvl_mv       (mV)
        """
        if not self.connected or not self.serial_port:
            return None

        if not self._port_lock.acquire(blocking=False):
            return None

        try:
            packet_total_len = config.PACKET_TOTAL_LEN  # 36
            payload_len = config.PAYLOAD_LEN            # 34

            if self.serial_port.in_waiting < packet_total_len:
                return None

            while self.serial_port.in_waiting >= packet_total_len:
                byte1 = self.serial_port.read(1)
                if byte1 == b'\xAA':
                    byte2 = self.serial_port.read(1)
                    if byte2 == b'\x55':
                        payload = self.serial_port.read(payload_len)
                        if len(payload) != payload_len:
                            continue

                        checksum_calc = 0
                        for i in range(payload_len - 1):
                            checksum_calc ^= payload[i]

                        (
                            sample_index,
                            raw_mv,
                            filtered_mv,
                            envelope_mv,
                            phase_rad,
                            pulse_flag,
                            hfo_env_mv,
                            mvl_mv,
                            mvl_phase_rad,
                            checksum_rx,
                        ) = _PACKET_V2_STRUCT.unpack(payload)

                        if checksum_calc != checksum_rx:
                            continue

                        sample_time = sample_index * config.STREAM_SAMPLE_INTERVAL
                        host_timestamp = time.time()

                        return {
                            'timestamp': sample_time,
                            'host_timestamp': host_timestamp,
                            'sample_index': sample_index,
                            'raw_mv': raw_mv,
                            'voltage': raw_mv * 1e-3,
                            'filtered': filtered_mv * 1e-3,
                            'magnitude': envelope_mv,
                            'phase_degrees': math.degrees(phase_rad),
                            'phase_radians': phase_rad,
                            'pulse_active': bool(pulse_flag),
                            'hfo_envelope': hfo_env_mv,
                            'mvl': mvl_mv,
                            'mvl_phase_radians': mvl_phase_rad,
                            'mvl_phase_degrees': math.degrees(mvl_phase_rad),
                        }

            return None

        except serial.SerialException as exc:
            logger.error("Error serial al leer datos de visualización; enlace caído: %s", exc)
            self.connected = False
            return None
        except Exception:
            logger.exception("Error inesperado al leer datos de visualización")
            return None
        finally:
            self._port_lock.release()


def list_available_ports():
    import serial.tools.list_ports
    ports = serial.tools.list_ports.comports()
    return [(port.device, port.description) for port in ports]


def test_connection(port: str, baudrate: int = config.SERIAL_BAUDRATE) -> bool:
    controller = ArduinoController(baudrate=baudrate)
    if controller.connect(port):
        logger.info("Conexión exitosa en %s", port)
        controller.disconnect()
        return True
    logger.error("No se pudo conectar a %s", port)
    return False
