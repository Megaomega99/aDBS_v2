"""
Configuración del servidor web - aDBSinador (aDBS 2.0v / ESP32-S3)
Sistema de estimulación cerebral profunda adaptativa (aDBS)

Este archivo centraliza todas las constantes de configuración del sistema:
- Información del hardware (ESP32-S3-DevKitC-1-N32R16V, ADC1 + calibración eFuse en mV)
- Parámetros de red y servidor web
- Configuración de adquisición y muestreo (5000 Hz DSP, 1000 Hz stream)
- Parámetros del filtro por defecto (biquad float64 + Hilbert 127 taps)
- Comunicación serial por USB-Serial-JTAG nativo (/dev/ttyACM0)
- Límites de validación de parámetros
"""

import os
from pathlib import Path


def _get_env_str(name: str, default: str) -> str:
    return os.getenv(name, default).strip()


def _get_env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _get_env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _get_env_list(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name)
    if not raw:
        return default
    return [item.strip() for item in raw.split(',') if item.strip()]


APP_ENV = _get_env_str("ADBS_ENV", "development").lower()

# ===== INFORMACIÓN DEL HARDWARE (ESP32-S3-DevKitC-1-N32R16V) =====
# El firmware aDBS 2.0v calibra internamente el SAR ADC1 de 12 bits mediante la
# LUT Curve Fitting (eFuse) y opera extremo a extremo en milivoltios calibrados
# (float mV), independientemente de la atenuación o de un futuro ADC externo SPI.
HARDWARE_TARGET = "ESP32-S3-DevKitC-1-N32R16V"
ADC_BITS = 12
ADC_MAX_VALUE = 2 ** ADC_BITS - 1  # 4095
ADC_FULL_SCALE = 2 ** ADC_BITS     # 4096
# Rango lineal garantizado por defecto (ADC_ATTEN_DB_6: 0-1600 mV, ±10 mV)
ADC_VOLTAGE_REF = 1.6

# ===== CONFIGURACIÓN DEL SERVIDOR WEB =====
SERVER_HOST = _get_env_str("ADBS_SERVER_HOST", "0.0.0.0")
SERVER_PORT = _get_env_int("ADBS_SERVER_PORT", 8000)
LOG_LEVEL = _get_env_str("ADBS_LOG_LEVEL", "info").lower()

CORS_ALLOWED_ORIGINS = _get_env_list(
    "ADBS_ALLOWED_ORIGINS",
    [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
)

TRUSTED_HOSTS = _get_env_list(
    "ADBS_TRUSTED_HOSTS",
    ["*"] if APP_ENV == "development" else ["localhost", "127.0.0.1"],
)

RECORDINGS_DIR = _get_env_str(
    "ADBS_RECORDINGS_DIR",
    str(Path(__file__).resolve().parent / "recordings"),
)

API_KEY = _get_env_str("ADBS_API_KEY", "")

# ===== CONFIGURACIÓN DE ADQUISICIÓN DE DATOS =====
# ADC1 GDMA @ 50,000 Hz (interval=50 exacto) con promediado boxcar 10:1 -> 5000.0 Hz
ADC_DMA_RAW_SAMPLE_RATE = 50000.0
ADC_OVERSAMPLE_RATIO = 10
DEFAULT_SAMPLE_RATE = 5000.0  # Frecuencia efectiva del pipeline DSP en Core 1 (200.0 us)
SERIAL_DECIMATION = 5         # Promedio boxcar 5:1 para stream USB -> 1000.0 Hz exactos
STREAM_SAMPLE_RATE = DEFAULT_SAMPLE_RATE / SERIAL_DECIMATION  # 1000.0 Hz
STREAM_SAMPLE_INTERVAL = 1.0 / STREAM_SAMPLE_RATE             # 0.001 s (1.0 ms)
STREAM_NYQUIST = STREAM_SAMPLE_RATE / 2.0                     # 500.0 Hz

# ===== PARÁMETROS DEL FILTRO POR DEFECTO =====
DEFAULT_CENTER_FREQ = 30.0  # Hz
DEFAULT_BANDWIDTH = 10.0    # Hz (±5 Hz alrededor de fc)

# ===== PARÁMETROS DEL FILTRO DE HILBERT =====
# Type-III FIR Hilbert (4*31 + 3 = 127 taps, centro = 63 -> 12.60 ms @ 5000 Hz)
HILBERT_TAPS = 127
HILBERT_DELAY_SAMPLES = (HILBERT_TAPS - 1) // 2  # = 63 muestras (12.60 ms)

# ===== CONFIGURACIÓN DE COMUNICACIÓN SERIAL (USB-SERIAL-JTAG /dev/ttyACM0) =====
SERIAL_BAUDRATE = 460800  # Nominal (USB 2.0 Full-Speed 12 Mbps ignora baudrate)
                          # Con decimación 5:1: 36 bytes × 1000 Hz = 36,000 bytes/s
SERIAL_TIMEOUT = _get_env_float("ADBS_SERIAL_TIMEOUT", 2.0)

# ===== UMBRALES DE DETECCIÓN POR DEFECTO (EN mV CALIBRADOS) =====
MV_PER_COUNT = (ADC_VOLTAGE_REF / ADC_FULL_SCALE) * 1000.0  # Referencia informativa
COUNTS_PER_MV = ADC_FULL_SCALE / (ADC_VOLTAGE_REF * 1000.0)

DEFAULT_MAGNITUDE_THRESHOLD_MV = 200.0     # Umbral directo en mV calibrados
DEFAULT_PHASE_THRESHOLD_RADIANS = 0.17453  # ~10°
DEFAULT_PHASE_THRESHOLD_DEGREES = 10.0
DEFAULT_PREDICTION_DELAY = 1               # muestras @ 5000 Hz

# ===== PHASE_TARGET =====
DEFAULT_PHASE_TARGET_DEGREES = 0.0
DEFAULT_PHASE_TARGET_RADIANS = 0.0
PHASE_TARGET_MIN_DEGREES = -180.0
PHASE_TARGET_MAX_DEGREES = 180.0

# ===== LÍMITES DE VALIDACIÓN DE PARÁMETROS (FUENTE ÚNICA DE VERDAD) =====
# Coeficientes normalizados double del biquad IIR (a0 = 1.0)
MAX_IIR_COEFF_ABS = 10.0

# Límite práctico de ±π usado por el firmware al validar radianes
PHASE_RADIANS_LIMIT = 3.15

# Rango permitido para frecuencia central del filtro
FREQ_MIN = 1.0    # Hz
FREQ_MAX = 500.0  # Hz (coincide con STREAM_NYQUIST y fH del Intan RHS)

# Rango permitido para ancho de banda
BW_MIN = 1.0    # Hz
BW_MAX = 100.0  # Hz

# Rango permitido para umbral de magnitud (en mV calibrados)
MAG_THRESHOLD_MIN_MV = 0.5
MAG_THRESHOLD_MAX_MV = 5000.0

# Rango permitido para umbral de fase (grados)
PHASE_THRESHOLD_MIN_DEGREES = 0.1
PHASE_THRESHOLD_MAX_DEGREES = 180.0

# Rango permitido para compensación de retardo (muestras @ 5000 Hz -> hasta 500 ms)
PREDICTION_DELAY_MIN = 0
PREDICTION_DELAY_MAX = 2500

# ===== CFC / MVL (Cross-Frequency Coupling) =====
DEFAULT_CFC_ENABLED = False
DEFAULT_CFC_WINDOW_SECONDS = 1.0
DEFAULT_HFO_CENTER_FREQ = 300.0
DEFAULT_HFO_BANDWIDTH = 200.0
CFC_WINDOW_MIN_SECONDS = 0.25
CFC_WINDOW_MAX_SECONDS = 5.0
CFC_WINDOW_MIN_SAMPLES = 250    # 0.05 s @ 5000 Hz
CFC_WINDOW_MAX_SAMPLES = 25000  # 5.00 s @ 5000 Hz
HFO_FREQ_MIN = 50.0
HFO_FREQ_MAX = 500.0
HFO_BW_MIN = 20.0
HFO_BW_MAX = 400.0

# ===== PROTOCOLO BINARIO v2 (36 BYTES, FLOAT32 EN mV CALIBRADOS) =====
PACKET_TOTAL_LEN = 36  # 2 sync + 34 payload (33 datos + 1 XOR checksum)
PAYLOAD_LEN = 34

# ===== MODO DE ESTIMULACIÓN =====
# 0 = Phase+Amplitude: 1 pulso de 10 ms en GPIO6
# 1 = Amplitude Stimulation: tren continuo a 130 Hz · 3 ms en GPIO6
DEFAULT_STIMULATION_MODE = 0
AMPLITUDE_STIM_FREQUENCY_HZ = 130
AMPLITUDE_STIM_PULSE_DURATION_MS = 3
