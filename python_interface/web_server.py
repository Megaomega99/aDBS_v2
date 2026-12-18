"""
Backend FastAPI para aDBSinador - Sistema de Estimulación Cerebral Profunda Adaptativa

Este servidor web proporciona:

ENDPOINTS REST (HTTP):
- GET  /api/ports: Lista puertos seriales disponibles
- POST /api/connect: Conecta al Arduino en puerto especificado
- POST /api/disconnect: Desconecta del Arduino
- GET  /api/connection-status: Estado de conexión actual
- POST /api/calculate-filter: Calcula coeficientes de filtro IIR y Hilbert
- POST /api/send-to-arduino: Envía parámetros calculados al Arduino
- POST /api/reset-arduino: Restaura valores por defecto en Arduino
- GET  /api/default-parameters: Obtiene parámetros por defecto (30 Hz)
- POST /api/recording/start: Inicia grabación de datos del stream
- POST /api/recording/stop: Detiene grabación actual
- GET  /api/recording/status: Estado de la grabación actual
- GET  /api/recordings: Lista todas las grabaciones disponibles
- GET  /api/recordings/{filename}: Descarga una grabación específica
- DELETE /api/recordings/{filename}: Elimina una grabación
- POST /api/auto-beta-tracking/enable: Activa seguimiento automático de frecuencia beta
- POST /api/auto-beta-tracking/disable: Desactiva seguimiento automático de frecuencia beta
- GET  /api/auto-beta-tracking/status: Estado del seguimiento automático de frecuencia beta
- GET  /api/stimulation-mode: Modo de estimulación cacheado en el backend
- POST /api/stimulation-mode: Cambia el modo de estimulación (0=Fase+Amplitud, 1=Amplitud)
- GET  /api/arduino-status: Consulta GET_STATUS al firmware (estado real de la placa)
- POST /api/cfc/configure: Configura Cross-Frequency Coupling (MVL)
- POST /api/compute-pac: Calcula el comodulograma PAC on-demand
- GET  /api/health, /api/ready: Sondas de salud

ENDPOINTS WEBSOCKET:
- /ws: Canal de control (ping/pong para mantener conexión)
- /ws/data: Streaming de datos de visualización en tiempo real (1012 Hz)
- Autenticación por subprotocolo 'adbs-key.<clave>' cuando ADBS_API_KEY está definida

INTERFAZ WEB:
- GET /: Página HTML con interfaz gráfica interactiva
- /static/*: Archivos CSS, JavaScript e imágenes
"""

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field, model_validator
from typing import Optional, List, Dict
import asyncio
import os
import math
import logging
import uuid
from contextlib import asynccontextmanager
from urllib.parse import unquote

# Importar módulos del proyecto
from filter_calculator import FilterCalculator
from serial_communication import ArduinoController, list_available_ports
from data_recorder import DataRecorder
from fft_processor import FFTProcessor, compute_pac_matrix
from sspe_calibrator import default_sspe_config, fit_sspe_em
import config

import numpy as np
from collections import deque

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    if data_recorder.is_recording:
        data_recorder.stop_recording()
    if arduino.connected:
        arduino.disconnect()
    logger.info("Recursos liberados correctamente en apagado")


# Inicializar aplicación FastAPI
app = FastAPI(title="aDBSinador - Sistema aDBS", lifespan=lifespan)

app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=config.TRUSTED_HOSTS,
)

# OJO: CORSMiddleware se registra MÁS ABAJO, después de add_request_context.
# Starlette aplica los middleware en orden inverso al de registro (el último
# registrado es el más externo), y CORS tiene que envolver a todo lo demás.
# Ver el comentario de su llamada a add_middleware.

# ===== INSTANCIAS GLOBALES =====
# Calculador de coeficientes de filtros (compartido por todas las peticiones)
filter_calc = FilterCalculator(fs=config.DEFAULT_SAMPLE_RATE)

# Controlador de comunicación serial con Arduino (único por servidor)
arduino = ArduinoController(baudrate=config.SERIAL_BAUDRATE, timeout=config.SERIAL_TIMEOUT)

# Grabador de datos del stream (único por servidor)
data_recorder = DataRecorder(recordings_dir=config.RECORDINGS_DIR)

# Procesador FFT para análisis espectral en tiempo real (método de Welch)
# 8 ventanas de 2s solapadas al 50%, frecuencias de 1-250 Hz.
# Nyquist del stream decimado (1012 Hz) = 506 Hz; se muestra hasta 250 Hz porque
# el Intan RHS está configurado con fH = 500 Hz y por encima ya no hay señal útil.
fft_processor = FFTProcessor(
    sample_rate=config.STREAM_SAMPLE_RATE,
    window_seconds=2.0,
    freq_min=1.0,
    freq_max=250.0,
    overlap=0.5,
    n_windows=8
)

# Buffer rolling de voltaje para cómputo on-demand de PAC comodulogram.
# 30 segundos a STREAM_SAMPLE_RATE (~1012 Hz) ≈ 30360 muestras.
# Se almacena en MILIVOLTIOS para que el MVL crudo del comodulograma comparta
# unidades con el MVL del streaming y con el umbral de magnitud de la interfaz.
PAC_BUFFER_SECONDS = 30.0
voltage_pac_buffer: deque = deque(maxlen=int(PAC_BUFFER_SECONDS * config.STREAM_SAMPLE_RATE))


class RollingMean:
    """
    Media móvil O(1) por muestra sobre una ventana deslizante.

    Necesaria porque se actualiza a 1012 Hz: recalcular sum() sobre una ventana
    de ~5000 elementos en cada paquete serían millones de operaciones por segundo.
    Se recalcula la suma desde cero una vez por ventana completa para que la
    aritmética incremental no acumule deriva de coma flotante.
    """

    def __init__(self, maxlen: int):
        self._values: deque = deque(maxlen=max(1, maxlen))
        self._sum = 0.0
        self._since_rebuild = 0

    def resize(self, maxlen: int) -> None:
        self._values = deque(self._values, maxlen=max(1, maxlen))
        self._rebuild()

    def clear(self) -> None:
        self._values.clear()
        self._sum = 0.0
        self._since_rebuild = 0

    def _rebuild(self) -> None:
        self._sum = float(sum(self._values))
        self._since_rebuild = 0

    def add(self, value: float) -> float:
        if len(self._values) == self._values.maxlen:
            self._sum -= self._values[0]
        self._values.append(value)
        self._sum += value

        self._since_rebuild += 1
        if self._since_rebuild >= self._values.maxlen:
            self._rebuild()

        return self._sum / len(self._values)

    def __len__(self) -> int:
        return len(self._values)


# ===== NORMALIZACIÓN DEL MVL DEL FIRMWARE =====
# El firmware envía el MVL de Canolty PONDERADO POR AMPLITUD: sus unidades son
# las de la envolvente HFO, así que un registro con más ganancia da más MVL
# aunque el acoplamiento sea idéntico. Dividiéndolo por la amplitud HFO media de
# la misma ventana se obtiene una métrica adimensional y comparable:
# para una envolvente A0*(1 + k*sin(phi)) vale exactamente k/2.
#
# Se calcula aquí y no en el firmware para no tocar el protocolo de 34 bytes.
# El backend ve hfo_envelope decimado 2:1, así que promedia la mitad de muestras
# que el firmware, pero es un estimador insesgado de la misma media.
MVL_NORM_MIN_SAMPLES = 32  # por debajo de esto la media aún no es fiable


class NormalizedMvlTracker:
    """
    Convierte el MVL en mV del firmware en una métrica adimensional.

    El valor se CONGELA entre actualizaciones del firmware. El firmware
    recalcula cfc_mvl una vez por ventana (1-5 s) pero lo reenvía en cada
    trama, a 1012 Hz. Si se dividiera por la media móvil en cada muestra, el
    cociente cambiaría continuamente aunque el numerador fuese constante, y el
    resultado dejaría de ser una función escalonada:

      - la serie temporal de la interfaz recibía 1012 puntos/s en vez de uno
        por ventana, y el tope de puntos de Plotly acababa mostrando sólo los
        últimos ~4 segundos;
      - y el propio valor era incoherente, porque el denominador correspondía a
        una ventana distinta de la que generó el numerador.

    La media sigue alimentándose en cada muestra (para que esté al día cuando
    llegue la siguiente actualización), pero el cociente sólo se recalcula
    cuando el MVL crudo cambia.
    """

    def __init__(self, window_samples: int):
        self._mean = RollingMean(window_samples)
        self._last_raw_mvl: Optional[float] = None
        self._value = 0.0

    def resize(self, window_samples: int) -> None:
        self._mean.resize(window_samples)

    def reset(self) -> None:
        self._mean.clear()
        self._last_raw_mvl = None
        self._value = 0.0

    def update(self, mvl_mv: float, hfo_envelope_mv: float) -> float:
        mean_amp = self._mean.add(hfo_envelope_mv)

        if len(self._mean) < MVL_NORM_MIN_SAMPLES or mean_amp <= 1e-9:
            # Todavía no hay media fiable. IMPORTANTE: no marcar este mvl como
            # "ya procesado". Si se cacheara, un MVL que no volviera a cambiar
            # dejaría el valor normalizado clavado en 0 indefinidamente, porque
            # las llamadas siguientes tomarían la rama de "sin cambio".
            return 0.0

        if mvl_mv == self._last_raw_mvl:
            return self._value  # sin cambio en el firmware: valor congelado

        self._last_raw_mvl = mvl_mv
        self._value = mvl_mv / mean_amp
        return self._value


mvl_tracker = NormalizedMvlTracker(
    int(config.DEFAULT_CFC_WINDOW_SECONDS * config.STREAM_SAMPLE_RATE)
)

# Lista de conexiones WebSocket activas (para broadcast de mensajes)
active_connections: List[WebSocket] = []

# Estado del seguimiento automático de frecuencia beta
auto_beta_tracking = {
    "enabled": False,
    # Por defecto el retardo sigue al seguimiento: la fórmula de
    # estimate_total_delay() depende sólo de fc, así que si fc se mueve y el
    # retardo no, la fase entregada se desvía. Apagarlo reproduce la condición
    # trackON_delayOFF de la campaña (Fig. 4a).
    "delay_follows_tracking": True,
    "current_center_freq": None,
    "current_bandwidth": None,
    "current_delay": None,
    "update_count": 0
}

# Parámetros actuales de UI (para mantener la configuración del operador cuando
# el seguimiento automático de beta reajusta el filtro).
# magnitude_threshold está en mV (UI), se convierte a cuentas antes de enviar al
# Arduino. prediction_delay va en muestras: es del operador, y el seguimiento lo
# conserva SÓLO si delay_follows_tracking está apagado.
current_ui_params = {
    "magnitude_threshold": config.DEFAULT_MAGNITUDE_THRESHOLD_MV,
    "phase_threshold": config.DEFAULT_PHASE_THRESHOLD_DEGREES,
    "phase_target": config.DEFAULT_PHASE_TARGET_DEGREES,
    "prediction_delay": config.DEFAULT_PREDICTION_DELAY,
    "stim_mode": config.DEFAULT_STIMULATION_MODE,
    "estimator_id": 0,
}


# Rutas que deben responder sin clave: los endpoints de salud los consulta el
# orquestador, y la documentación interactiva no expone datos del paciente.
PUBLIC_API_PATHS = frozenset({
    "/api/health", "/api/ready", "/docs", "/openapi.json", "/redoc",
})


def _requires_api_key(path: str) -> bool:
    """True si la ruta está protegida por ADBS_API_KEY (vacía = auth desactivada)."""
    return bool(config.API_KEY) and path.startswith("/api") and path not in PUBLIC_API_PATHS


@app.middleware("http")
async def add_request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))

    # El 401 se construye aquí en lugar de retornarse de inmediato para que caiga
    # en el mismo camino de salida que una respuesta normal y reciba las
    # cabeceras de seguridad. Antes salía por un `return` temprano y llegaba al
    # cliente sin X-Content-Type-Options ni Referrer-Policy.
    if _requires_api_key(request.url.path) and request.headers.get("X-API-Key") != config.API_KEY:
        response = JSONResponse(
            status_code=401,
            content={"success": False, "error": "Unauthorized", "status_code": 401},
        )
    else:
        response = await call_next(request)

    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


# CORS va DESPUÉS de add_request_context a propósito: Starlette aplica los
# middleware en orden inverso al de registro, así que registrar CORS al final lo
# convierte en el más externo. Dos cosas dependen de ello:
#
#   1. El 401 de add_request_context sale por dentro de CORS y recibe
#      Access-Control-Allow-Origin. Sin eso el navegador ve una respuesta opaca
#      y la interfaz muestra un error de red genérico en lugar del 401, sin
#      forma de saber que lo que falta es la clave.
#   2. El preflight OPTIONS lo atiende CORS y nunca llega a la comprobación de
#      clave. Un preflight no lleva cabeceras de aplicación, así que se
#      respondía 401 y la petición real ni se enviaba.
#
# En producción, restringir con ADBS_ALLOWED_ORIGINS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin", "X-Requested-With", "X-API-Key", "X-Request-ID"],
)


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException):
    if exc.status_code >= 500:
        logger.error("HTTPException 5xx: %s", exc.detail)
        error_message = "Internal server error"
    else:
        error_message = str(exc.detail)

    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "error": error_message,
            "status_code": exc.status_code,
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_: Request, exc: Exception):
    logger.exception("Unhandled server exception", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "error": "Internal server error",
            "status_code": 500,
        },
    )


@app.get("/api/health")
async def get_health():
    return {
        "status": "ok",
        "service": "adbs-backend",
        "env": config.APP_ENV,
    }


@app.get("/api/ready")
async def get_ready():
    return {
        "status": "ready",
        "serial_connected": arduino.connected,
        "recordings_dir_ok": os.path.isdir(config.RECORDINGS_DIR),
    }

# ===== MODELOS DE DATOS (PYDANTIC) =====
# Estos modelos validan automáticamente los datos de las peticiones HTTP

class FilterParameters(BaseModel):
    """
    Parámetros para configurar el filtro y la detección.

    Los límites vienen de config.py, que es la fuente única de verdad y refleja
    lo que el firmware acepta. Antes estos campos no tenían restricción alguna:
    una petición con center_freq=5000 llegaba hasta scipy y hasta el puerto
    serie antes de que alguien la rechazara.
    """
    center_freq: float = Field(
        ..., ge=config.FREQ_MIN, le=config.FREQ_MAX,
        description="Frecuencia central del filtro pasa-banda (Hz)",
    )
    bandwidth: float = Field(
        ..., gt=0.0, ge=config.BW_MIN, le=config.BW_MAX,
        description="Ancho de banda del filtro (Hz)",
    )
    magnitude_threshold: float = Field(
        ..., ge=config.MAG_THRESHOLD_MIN_MV, le=config.MAG_THRESHOLD_MAX_MV,
        description="Umbral de envolvente en mV calibrados",
    )
    phase_threshold: float = Field(
        ..., ge=config.PHASE_THRESHOLD_MIN_DEGREES, le=config.PHASE_THRESHOLD_MAX_DEGREES,
        description="Umbral de fase en grados (se convierte a radianes)",
    )
    prediction_delay: int = Field(
        config.DEFAULT_PREDICTION_DELAY,
        ge=config.PREDICTION_DELAY_MIN, le=config.PREDICTION_DELAY_MAX,
        description="Compensación de retardo del filtro (muestras @ 5000 Hz)",
    )
    phase_target: float = Field(
        config.DEFAULT_PHASE_TARGET_DEGREES,
        ge=config.PHASE_TARGET_MIN_DEGREES, le=config.PHASE_TARGET_MAX_DEGREES,
        description="Fase objetivo en grados (-180 a 180)",
    )

class CFCParameters(BaseModel):
    """Parámetros para configurar Cross-Frequency Coupling (CFC/MVL)"""
    enabled: bool = False
    window_seconds: float = Field(
        config.DEFAULT_CFC_WINDOW_SECONDS,
        ge=config.CFC_WINDOW_MIN_SECONDS, le=config.CFC_WINDOW_MAX_SECONDS,
        description="Ventana de acumulación MVL en segundos",
    )
    hfo_center_freq: float = Field(
        config.DEFAULT_HFO_CENTER_FREQ,
        ge=config.HFO_FREQ_MIN, le=config.HFO_FREQ_MAX,
        description="Frecuencia central de la banda HFO (Hz)",
    )
    hfo_bandwidth: float = Field(
        config.DEFAULT_HFO_BANDWIDTH,
        ge=config.HFO_BW_MIN, le=config.HFO_BW_MAX,
        description="Ancho de la banda HFO (Hz)",
    )

class StimulationModeRequest(BaseModel):
    """Cambio del modo de estimulación del Arduino.

    0 = Phase+Amplitude (legacy): 1 pulso de 10 ms cuando |env|>thr Y fase≈target
    1 = Amplitude Stimulation: tren continuo a 130 Hz · 3 ms mientras |env|>thr
    """
    mode: int = Field(..., ge=0, le=1)


class EstimatorSelectRequest(BaseModel):
    """Runtime phase estimator selection (0=HILBERT127, 1=OSCILLTRACK, 2=SSPE, 3=ECHT)."""
    estimator_id: int = Field(..., ge=0, le=3)
    center_freq: Optional[float] = Field(None, ge=config.FREQ_MIN, le=config.FREQ_MAX)
    bandwidth: Optional[float] = Field(None, ge=config.BW_MIN, le=config.BW_MAX)
    oscilltrack_gain_g: Optional[float] = Field(None, gt=0.0, lt=0.5)
    oscilltrack_dc_gain: Optional[float] = Field(None, ge=0.0, lt=0.2)
    sspe_ci_gate_deg: Optional[float] = Field(None, ge=0.0, le=180.0)
    echt_min_amp_mv: Optional[float] = Field(None, ge=0.0, le=5000.0)


class SspeCalibrateRequest(BaseModel):
    """Fit Wodeyar (2021) / Soulat (2019) EM + DARE SSPE on recent 1 kHz stream or provided samples."""
    target_freq_hz: float = Field(config.DEFAULT_CENTER_FREQ, ge=config.FREQ_MIN, le=200.0)
    bandwidth_hz: float = Field(config.DEFAULT_BANDWIDTH, ge=config.BW_MIN, le=80.0)
    n_osc: int = Field(3, ge=1, le=3)
    duration_seconds: float = Field(5.0, ge=1.0, le=20.0)
    ci_gate_deg: float = Field(10.0, ge=0.0, le=180.0)
    max_iter: int = Field(30, ge=5, le=80)
    activate: bool = True
    signal_mv: Optional[List[float]] = None

class PACParameters(BaseModel):
    """
    Parámetros para cálculo on-demand del PAC Comodulogram (Canolty 2006 — MVL).

    Los topes de frecuencia están acotados por el Nyquist del stream decimado
    (506 Hz). Además, con el Intan RHS configurado a fH = 500 Hz, el contenido
    real por encima de ~450 Hz ya está atenuado por el hardware.
    """
    phase_freq_min: float = Field(13.0, ge=config.FREQ_MIN, le=config.STREAM_NYQUIST)
    phase_freq_max: float = Field(30.0, ge=config.FREQ_MIN, le=config.STREAM_NYQUIST)
    phase_n_bins: int = Field(9, ge=2, le=64)
    phase_bandwidth: float = Field(4.0, gt=0.0, le=100.0)
    amp_freq_min: float = Field(100.0, ge=config.FREQ_MIN, le=config.STREAM_NYQUIST)
    amp_freq_max: float = Field(400.0, ge=config.FREQ_MIN, le=config.STREAM_NYQUIST)
    amp_n_bins: int = Field(10, ge=2, le=64)
    amp_bandwidth: float = Field(80.0, gt=0.0, le=200.0)
    window_seconds: float = Field(
        20.0, gt=0.0, le=PAC_BUFFER_SECONDS,
        description="Cuánto del buffer rolling usar (recortado al disponible)",
    )

    @model_validator(mode="after")
    def _check_band_ordering(self):
        """min < max en ambos ejes, y las bandas deben caber bajo Nyquist."""
        if self.phase_freq_min >= self.phase_freq_max:
            raise ValueError("phase_freq_min must be lower than phase_freq_max")
        if self.amp_freq_min >= self.amp_freq_max:
            raise ValueError("amp_freq_min must be lower than amp_freq_max")

        # El borde superior de la banda más alta no puede alcanzar Nyquist:
        # _bandpass_filter lo recortaría y devolvería un filtro sin sentido.
        top_edge = self.amp_freq_max + self.amp_bandwidth / 2.0
        if top_edge >= config.STREAM_NYQUIST:
            raise ValueError(
                f"amp_freq_max + amp_bandwidth/2 = {top_edge:.1f} Hz reaches the "
                f"stream Nyquist ({config.STREAM_NYQUIST:.0f} Hz); "
                f"lower amp_freq_max or amp_bandwidth"
            )

        bottom_edge = self.phase_freq_min - self.phase_bandwidth / 2.0
        if bottom_edge <= 0.0:
            raise ValueError(
                f"phase_freq_min - phase_bandwidth/2 = {bottom_edge:.1f} Hz is not positive"
            )

        # Criterios de Aru et al. 2015: sin ellos el PAC sale subestimado o
        # directamente espurio. Ver el docstring de compute_pac_matrix().
        if self.amp_bandwidth < 2 * self.phase_freq_max:
            raise ValueError(
                f"amp_bandwidth must be >= 2 x phase_freq_max "
                f"({2 * self.phase_freq_max:.0f} Hz) so the modulation sidebands "
                f"fit; with {self.amp_bandwidth:.0f} Hz the coupling is "
                f"underestimated"
            )

        amp_bottom = self.amp_freq_min - self.amp_bandwidth / 2.0
        if amp_bottom <= self.phase_freq_max:
            raise ValueError(
                f"the lowest amplitude band starts at {amp_bottom:.0f} Hz and "
                f"overlaps the phase band (up to {self.phase_freq_max:.0f} Hz): "
                f"the signal would couple with itself. Raise amp_freq_min or "
                f"lower amp_bandwidth"
            )
        return self

class DelayFollowsRequest(BaseModel):
    """Cuerpo de POST /api/auto-beta-tracking/delay-follows."""
    enabled: bool

class ConnectionRequest(BaseModel):
    """Petición de conexión a puerto serial"""
    port: str  # Nombre del puerto (ej: 'COM3', '/dev/ttyACM0')

class RecordingStartRequest(BaseModel):
    """Petición para iniciar grabación"""
    # DataRecorder ya sanea el nombre y bloquea traversal; el límite de longitud
    # simplemente evita que llegue basura enorme hasta esa capa.
    filename: Optional[str] = Field(None, max_length=128)

# ===== FUNCIONES HELPER =====

# Prefijo del subprotocolo WebSocket que transporta la API key.
# Se usa subprotocolo en vez de cookie porque los WebSockets del navegador no
# permiten cabeceras personalizadas, y una cookie de autenticación expondría los
# endpoints mutantes (DELETE /api/recordings) a CSRF.
_WS_KEY_PREFIX = "adbs-key."
_WS_BASE_PROTOCOL = "adbs"


def _extract_ws_api_key(websocket: WebSocket) -> Optional[str]:
    """Extrae la API key del subprotocolo o de la cabecera (clientes no-navegador)."""
    header_key = websocket.headers.get("X-API-Key")
    if header_key:
        return header_key

    raw = websocket.headers.get("sec-websocket-protocol", "")
    for token in (part.strip() for part in raw.split(",")):
        if token.startswith(_WS_KEY_PREFIX):
            return unquote(token[len(_WS_KEY_PREFIX):])
    return None


async def _accept_ws_or_close(websocket: WebSocket) -> bool:
    """
    Valida la API key y acepta la conexión. Devuelve False si se rechazó.

    Al aceptar hay que devolver un subprotocolo si el cliente ofreció alguno,
    o el navegador aborta el handshake.
    """
    if config.API_KEY and _extract_ws_api_key(websocket) != config.API_KEY:
        await websocket.close(code=1008)
        return False

    offered = websocket.headers.get("sec-websocket-protocol", "")
    subprotocol = _WS_BASE_PROTOCOL if _WS_BASE_PROTOCOL in offered else None
    await websocket.accept(subprotocol=subprotocol)
    return True


def calculate_auto_beta_params(new_freq: float,
                               delay_follows_tracking: bool = True) -> dict:
    """
    Calcula parámetros para seguimiento automático de frecuencia beta.

    Devuelve los del filtro y, si `delay_follows_tracking`, también el retardo
    de predicción. El retardo se obtiene de `estimate_total_delay()`, LA MISMA
    función que usa el panel de diseño: dos fórmulas para lo mismo es el defecto
    que corrigió 6cf4376 y no se vuelve a introducir.

    Por qué el retardo sigue al seguimiento: la fórmula es
    `periodo - (hilbert_delay mod periodo)`, que depende sólo de fc. Cuando el
    pico beta se mueve, el periodo cambia; si el retardo no cambia con él, el
    estímulo deja de caer en la fase que el operador eligió.

    Con el interruptor apagado el retardo se conserva tal cual, que es la
    condición `trackON_delayOFF` medida en la campaña (Fig. 4a).

    Args:
        new_freq: Nueva frecuencia central detectada en banda beta (13-30 Hz)
        delay_follows_tracking: Si el retardo se recalcula con la fc nueva

    Returns:
        dict con center_freq, bandwidth y —si el interruptor está activo—
        prediction_delay
    """
    # Ancho de banda = distancia más larga al límite de beta (13-30 Hz)
    bandwidth = max(new_freq - 13.0, 30.0 - new_freq)
    bandwidth = max(2.0, min(bandwidth, 15.0))  # Limitar a rango razonable

    params = {
        "center_freq": new_freq,
        "bandwidth": bandwidth,
    }

    if delay_follows_tracking:
        # El retardo de grupo del IIR se pasa porque la firma lo pide y porque
        # se informa; NO entra en el cálculo de fase (ver su docstring).
        iir = filter_calc.calculate_bandpass_coefficients(new_freq, bandwidth)
        delay_info = filter_calc.estimate_total_delay(
            iir["center_delay_samples"],
            center_freq=new_freq,
        )
        params["prediction_delay"] = delay_info["recommended_prediction_delay"]

    return params


def build_auto_beta_arduino_params(new_freq: float,
                                   delay_follows_tracking: bool) -> tuple:
    """
    Construye lo que el seguimiento automático de beta enviaría al Arduino,
    y el retardo/estado que se informa junto a ello.

    Se extrae de `websocket_data_stream` para poder comprobar con un test el
    comportamiento clínicamente relevante del seguimiento —qué retardo entra
    en `arduino_params`, qué se informa como retardo activo, si ese retardo
    fue seguido o es el del operador— en vez de depender de una inspección
    del código fuente.

    `arduino_params['prediction_delay']` y el `tracked_delay` devuelto son
    SIEMPRE el mismo valor: hay una sola expresión que los calcula, no dos
    que puedan divergir con el tiempo.

    Args:
        new_freq: Nueva frecuencia central detectada en banda beta
        delay_follows_tracking: Estado de
            `auto_beta_tracking["delay_follows_tracking"]`

    Returns:
        (arduino_params, params, tracked_delay, delay_followed, delay_clamped)
        - arduino_params: dict listo para `arduino.send_filter_coefficients()`
        - params: el dict de `calculate_auto_beta_params` (center_freq,
          bandwidth y, si se siguió, prediction_delay)
        - tracked_delay: el retardo en muestras, igual al que lleva
          arduino_params
        - delay_followed: True si el retardo vino de `estimate_total_delay()`;
          False si es el de `current_ui_params` (interruptor apagado)
        - delay_clamped: True si `estimate_total_delay()` tuvo que acotar el
          retardo a los límites de la API (sólo puede pasar con
          delay_followed=True)
    """
    params = calculate_auto_beta_params(new_freq, delay_follows_tracking)

    # Coeficientes del filtro IIR: el seguimiento SIEMPRE reajusta el filtro,
    # siga o no el retardo.
    iir_result = filter_calc.calculate_bandpass_coefficients(
        params["center_freq"],
        params["bandwidth"]
    )

    delay_followed = "prediction_delay" in params
    delay_clamped = False
    if delay_followed:
        delay_info = filter_calc.estimate_total_delay(
            iir_result["center_delay_samples"],
            center_freq=params["center_freq"],
        )
        delay_clamped = delay_info["recommended_clamped"]

    # El retardo del seguimiento si lo trae; el del operador si el
    # interruptor está apagado. Única expresión: la usan tanto lo que se
    # envía como lo que se informa.
    tracked_delay = params.get("prediction_delay", current_ui_params["prediction_delay"])

    # Convertir umbral de fase de grados a radianes
    phase_threshold_radians = current_ui_params["phase_threshold"] * (math.pi / 180.0)

    # Umbral de magnitud directamente en mV calibrados (aDBS 2.0v)
    magnitude_threshold_mv = float(current_ui_params["magnitude_threshold"])

    # Convertir fase objetivo de grados a radianes. El interruptor gobierna
    # sólo el retardo: la fase objetivo es siempre la del operador.
    phase_target_radians = current_ui_params["phase_target"] * (math.pi / 180.0)

    arduino_params = {
        'b0': float(iir_result['b0']),
        'b1': float(iir_result['b1']),
        'b2': float(iir_result['b2']),
        'a1': float(iir_result['a1']),
        'a2': float(iir_result['a2']),
        'magnitude_threshold': magnitude_threshold_mv,
        'phase_threshold': float(phase_threshold_radians),
        'prediction_delay': int(tracked_delay),
        'center_freq': float(params["center_freq"]),
        'phase_target': float(phase_target_radians)
    }

    return arduino_params, params, tracked_delay, delay_followed, delay_clamped


# ===== WEBSOCKET =====

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if not await _accept_ws_or_close(websocket):
        return

    active_connections.append(websocket)

    # Un cliente recién conectado (p.ej. tras recargar la página) no tiene
    # forma de saber si el operador apagó `delay_follows_tracking` en una
    # sesión anterior: el HTML no trae ningún valor fiable cableado. Mismo
    # defecto que el toggle de modo de estimulación (ver stim_mode_status
    # en /api/connect y /api/reset-arduino); aquí no hace falta esperar a un
    # evento de conexión al Arduino porque el estado vive en el backend, así
    # que se envía en cuanto el cliente acepta la conexión WS.
    await websocket.send_json({
        "type": "auto_beta_delay_follows",
        "enabled": auto_beta_tracking["delay_follows_tracking"],
    })

    try:
        while True:
            await websocket.receive_text()
            await websocket.send_json({"type": "ping", "status": "alive"})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning("WebSocket control error: %s", e)
    finally:
        if websocket in active_connections:
            active_connections.remove(websocket)

@app.websocket("/ws/data")
async def websocket_data_stream(websocket: WebSocket):
    """
    WebSocket para streaming de datos de visualización en tiempo real

    Transmite datos del Arduino al navegador a ~1012 Hz (decimado 2:1 de 2024 Hz).
    Estrategia anti-backpressure: procesa múltiples paquetes por ciclo
    para vaciar el buffer serial y evitar que el Arduino se bloquee.

    Formato de mensaje JSON:
    {
        "type": "data",
        "sample_index": número de muestra,
        "timestamp": tiempo de la muestra (s),
        "host_timestamp": timestamp del host (s),
        "sample_rate": 1012.0,
        "voltage": voltaje ADC crudo (V),
        "filtered": señal filtrada (V),
        "magnitude": envolvente (mV),
        "phase_degrees": fase instantánea (grados),
        "pulse_active": true/false
    }
    """
    if not await _accept_ws_or_close(websocket):
        return

    logger.info("Cliente conectado al stream de datos")

    try:
        while True:
            if arduino.connected:
                # ESTRATEGIA ANTI-BACKPRESSURE:
                # Procesar múltiples paquetes (hasta 50) del buffer serial en cada ciclo
                # para evitar que el Arduino se bloquee esperando que Python lea.
                # A 1012 Hz llega ~1 paquete por ms, así que un solo paquete por
                # iteración del event loop no daría abasto.
                packets_read = 0
                while packets_read < 50:
                    data = arduino.read_visualization_data()
                    if data:
                        # MVL adimensional a partir del MVL en mV del firmware.
                        data['mvl_normalized'] = mvl_tracker.update(
                            data['mvl'], data['hfo_envelope']
                        )

                        # Preparar datos para envío
                        stream_data = {
                            "type": "data",
                            "sample_index": data['sample_index'],
                            "timestamp": data['timestamp'],
                            "host_timestamp": data['host_timestamp'],
                            "sample_rate": config.STREAM_SAMPLE_RATE,
                            "voltage": data['voltage'],
                            "filtered": data['filtered'],
                            "magnitude": data['magnitude'],
                            "phase_degrees": data['phase_degrees'],
                            "pulse_active": data['pulse_active'],
                            "hfo_envelope": data.get('hfo_envelope', 0.0),
                            "mvl": data.get('mvl', 0.0),
                            "mvl_normalized": data.get('mvl_normalized', 0.0),
                            "mvl_phase_degrees": data.get('mvl_phase_degrees', 0.0)
                        }

                        # Enviar datos al navegador por WebSocket
                        await websocket.send_json(stream_data)

                        # Grabar datos si la grabación está activa
                        if data_recorder.is_recording:
                            data_recorder.record_sample(data)

                        # Acumular voltaje para PAC comodulogram on-demand, en mV
                        # para que su MVL crudo comparta unidades con el del stream
                        voltage_pac_buffer.append(data['voltage'] * 1000.0)

                        # Procesar FFT: agregar muestra y enviar resultado si está listo
                        fft_result = fft_processor.add_sample(data['voltage'])
                        if fft_result:
                            # Enviar resultado FFT al navegador
                            await websocket.send_json({
                                "type": "fft",
                                "frequencies": fft_result['frequencies'],
                                "power_spectrum": fft_result['power_spectrum'],
                                "dominant_freq": fft_result['dominant_freq'],
                                "dominant_power_db": fft_result['dominant_power_db'],
                                "band_powers": fft_result['band_powers'],
                                "timestamp": fft_result['timestamp'],
                                "window_seconds": fft_result['window_seconds'],
                                "n_windows": fft_result['n_windows'],
                                "spectrogram": fft_result.get('spectrogram')
                            })

                            # === AUTO BETA TRACKING ===
                            if auto_beta_tracking["enabled"]:
                                beta_result = fft_processor.get_beta_dominant_frequency()
                                if beta_result:
                                    new_freq, power = beta_result
                                    current = auto_beta_tracking["current_center_freq"]

                                    # Verificar si cambió >= 2 Hz
                                    if current is None or abs(new_freq - current) >= 2.0:
                                        (arduino_params, params, tracked_delay,
                                         delay_followed, delay_clamped) = build_auto_beta_arduino_params(
                                            new_freq,
                                            auto_beta_tracking["delay_follows_tracking"],
                                        )

                                        # Enviar al Arduino. send_filter_coefficients
                                        # ya reintenta 3 veces internamente y aborta
                                        # de inmediato ante errores permanentes, así
                                        # que aquí no se reintenta otra vez (antes se
                                        # anidaban 3x3 = hasta ~20 s de bloqueo).
                                        # to_thread evita congelar el event loop.
                                        # Sin conexión se trata igual que un envío
                                        # fallido: nada se aplicó de verdad, así que
                                        # no se actualiza estado ni se informa de un
                                        # retardo que el Arduino no tiene.
                                        send_success = False
                                        if arduino.connected:
                                            try:
                                                send_success = await asyncio.to_thread(
                                                    arduino.send_filter_coefficients, arduino_params
                                                )
                                            except Exception as e:
                                                logger.exception("Auto-Beta: fallo al enviar parámetros")
                                                await broadcast_message({
                                                    "type": "log",
                                                    "message": f"Auto-Beta: failed to send parameters: {e}",
                                                    "level": "error"
                                                })

                                        if not send_success:
                                            await broadcast_message({
                                                "type": "log",
                                                "message": "Auto-Beta: the parameters could not be applied",
                                                "level": "error"
                                            })
                                            # Contabilizar el paquete antes de
                                            # abandonar la iteración: si no, el
                                            # presupuesto de 50 paquetes por ciclo
                                            # dejaba de acotar el lote.
                                            packets_read += 1
                                            continue  # No actualizar estado si falló

                                        # Actualizar estado: sólo se llega aquí si
                                        # algo se aplicó de verdad.
                                        auto_beta_tracking["current_center_freq"] = new_freq
                                        auto_beta_tracking["current_bandwidth"] = params["bandwidth"]
                                        auto_beta_tracking["current_delay"] = tracked_delay
                                        auto_beta_tracking["update_count"] += 1

                                        if delay_followed:
                                            # Con el interruptor encendido el
                                            # retardo deja de ser la palanca del
                                            # operador y pasa a ser estado
                                            # derivado de fc: si no se refleja
                                            # aquí, un envío posterior que sólo
                                            # cambie otro campo (p. ej. el umbral)
                                            # reenviaría el retardo viejo sin que
                                            # nada lo avise.
                                            current_ui_params["prediction_delay"] = tracked_delay

                                        await websocket.send_json({
                                            "type": "auto_beta_update",
                                            "new_freq": new_freq,
                                            "bandwidth": params["bandwidth"],
                                            "delay": tracked_delay,
                                            "delay_followed": delay_followed,
                                            "delay_clamped": delay_clamped,
                                            "update_count": auto_beta_tracking["update_count"]
                                        })

                                        await broadcast_message({
                                            "type": "log",
                                            "message": (
                                                f"Auto-Beta: fc={new_freq:.1f} Hz, "
                                                f"BW={params['bandwidth']:.1f} Hz, "
                                                f"delay={tracked_delay} samples "
                                                + ("(tracked, clamped)" if delay_followed and delay_clamped
                                                   else "(tracked)" if delay_followed
                                                   else "(unchanged, operator's)")
                                            ),
                                            "level": "info"
                                        })

                        packets_read += 1
                    else:
                        # No hay más datos disponibles en el buffer
                        break

            # Pausa mínima para ceder control al event loop de asyncio
            # 0.1 ms permite procesar ~10 lotes/ms sin bloquear otros handlers
            await asyncio.sleep(0.0001)

    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning("WebSocket data stream error: %s", e)
    finally:
        logger.info("Cliente desconectado del stream de datos")

async def broadcast_message(message: dict):
    """Envía mensaje a todos los clientes conectados"""
    stale_connections: List[WebSocket] = []
    for connection in active_connections:
        try:
            await connection.send_json(message)
        except Exception:
            stale_connections.append(connection)

    for connection in stale_connections:
        if connection in active_connections:
            active_connections.remove(connection)

# ===== ENDPOINTS DE PUERTOS SERIALES =====

@app.get("/api/ports")
async def get_ports():
    """Obtiene la lista de puertos seriales disponibles"""
    try:
        ports = list_available_ports()
        return {
            "success": True,
            "ports": [{"device": device, "description": desc} for device, desc in ports]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/connect")
async def connect_arduino(request: ConnectionRequest):
    """Conecta al Arduino en el puerto especificado"""
    try:
        # arduino.connect() duerme 2.5 s esperando el reset de la placa.
        if await asyncio.to_thread(arduino.connect, request.port):
            # Sembrar la caché de modo de estimulación con el estado REAL de la
            # placa. Al conectar (o reconectar) el firmware arranca en su valor
            # por defecto; sin esta consulta el backend podía seguir reportando
            # un modo obsoleto de una sesión anterior.
            status = await asyncio.to_thread(arduino.get_current_parameters)
            if status is not None:
                current_ui_params["stim_mode"] = status.get(
                    "stim_mode", config.DEFAULT_STIMULATION_MODE
                )
            else:
                current_ui_params["stim_mode"] = config.DEFAULT_STIMULATION_MODE
                logger.warning(
                    "No se pudo leer GET_STATUS al conectar; se asume stim_mode=%d",
                    config.DEFAULT_STIMULATION_MODE,
                )

            await broadcast_message({
                "type": "stim_mode_status",
                "mode": current_ui_params["stim_mode"],
            })
            await broadcast_message({
                "type": "log",
                "message": f"Connected to {request.port}",
                "level": "success"
            })
            return {
                "success": True,
                "message": f"Connected to {request.port}",
                "connected": True,
                "stim_mode": current_ui_params["stim_mode"],
            }
        else:
            return {
                "success": False,
                "message": f"Could not connect to {request.port}",
                "connected": False
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/disconnect")
async def disconnect_arduino():
    """Desconecta del Arduino"""
    try:
        arduino.disconnect()
        await broadcast_message({
            "type": "log",
            "message": "Disconnected from the Arduino",
            "level": "info"
        })
        return {
            "success": True,
            "message": "Disconnected",
            "connected": False
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/connection-status")
async def get_connection_status():
    """Obtiene el estado de la conexión"""
    return {
        "connected": arduino.connected
    }

# ===== ENDPOINTS DE FILTRO =====

@app.post("/api/calculate-filter")
async def calculate_filter(params: FilterParameters):
    """
    Calcula coeficientes de filtro IIR pasa-banda y transformador de Hilbert

    Endpoint que:
    1. Calcula coeficientes del filtro IIR biquad (según parámetros recibidos)
    2. Calcula coeficientes del transformador de Hilbert (51 taps, informativo:
       el firmware lleva su propio kernel fijo y sólo recibe center_freq)
    3. Estima retardos del sistema para ajustar PREDICTION_DELAY
    4. Genera respuesta en frecuencia para visualización

    Args:
        params: Parámetros del filtro (center_freq, bandwidth, etc)

    Returns:
        JSON con coeficientes Q15, información de retardo y datos para gráficas
    """
    try:
        # Calcular factor de calidad Q del filtro
        q = params.center_freq / params.bandwidth if params.bandwidth > 0 else 2.0

        await broadcast_message({
            "type": "log",
            "message": f"Computing IIR filter: {params.center_freq} Hz, BW={params.bandwidth} Hz, Q={q:.3f}",
            "level": "info"
        })

        # Calcular coeficientes del filtro IIR pasa-banda (biquad)
        result = filter_calc.calculate_bandpass_coefficients(
            params.center_freq,
            params.bandwidth
        )

        # Calcular coeficientes del transformador de Hilbert (informativo para UI)
        hilbert_result = filter_calc.calculate_hilbert_coefficients(
            params.center_freq,
            config.HILBERT_TAPS
        )

        # Estimar cuánto falta para la siguiente aparición de la fase objetivo
        # en la señal real, para recomendar PREDICTION_DELAY
        delay_info = filter_calc.estimate_total_delay(
            result['center_delay_samples'],
            center_freq=params.center_freq  # necesaria para conocer el periodo
        )

        half_int = round(delay_info['half_period_samples'])
        full_int = round(delay_info['period_samples'])
        await broadcast_message({
            "type": "log",
            "message": (
                f"Filter computed. Recommended PREDICTION_DELAY: {delay_info['recommended_prediction_delay']} samples "
                f"| ½ cycle: {half_int} samples | Cycle: {full_int} samples "
                f"| Filters: {delay_info['filter_delay_samples']:.1f} samples ({delay_info['filter_delay_ms']:.1f} ms)"
            ),
            "level": "success"
        })

        return {
            "success": True,
            "iir": {
                "b0": float(result['b0']),
                "b1": float(result['b1']),
                "b2": float(result['b2']),
                "a1": float(result['a1']),
                "a2": float(result['a2']),
                "b0_q15": int(result['b0_q15']),
                "b1_q15": int(result['b1_q15']),
                "b2_q15": int(result['b2_q15']),
                "a1_q15": int(result['a1_q15']),
                "a2_q15": int(result['a2_q15']),
                "center_freq": result['center_freq'],
                "bandwidth": result['bandwidth'],
                "q_factor": result['q_factor']
            },
            "hilbert": {
                "gain_at_center": hilbert_result['gain_at_center'],
                "num_taps": hilbert_result['num_taps'],
                "delay_samples": hilbert_result['delay_samples']
            },
            "delay": delay_info,
            "plot_data": {
                "frequency": result['frequency'].tolist(),
                "magnitude_db": result['magnitude_db'].tolist(),
                "phase_degrees": (result['phase'] * 180 / 3.14159265359).tolist()
            }
        }
    except Exception as e:
        await broadcast_message({
            "type": "log",
            "message": f"Failed to compute filter: {str(e)}",
            "level": "error"
        })
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/send-to-arduino")
async def send_to_arduino(params: FilterParameters):
    """
    Calcula y envía parámetros al Arduino

    Proceso completo:
    1. Calcula coeficientes IIR basados en params
    2. Convierte umbral de fase y fase objetivo de grados a radianes
    3. Envía todos los parámetros al Arduino (comando SET_ALL de 10 campos)

    El Arduino calcula la ganancia Hilbert internamente a partir de center_freq.

    Args:
        params: Parámetros completos del filtro y detección

    Returns:
        JSON con success=True/False y mensaje descriptivo
    """
    try:
        # Guardar umbrales actuales para uso en auto-tracking
        current_ui_params["magnitude_threshold"] = params.magnitude_threshold
        current_ui_params["phase_threshold"] = params.phase_threshold
        current_ui_params["phase_target"] = params.phase_target
        # El retardo también se memoriza: el seguimiento automático de beta lo
        # reutiliza tal cual en lugar de calcular uno propio.
        current_ui_params["prediction_delay"] = params.prediction_delay

        if not arduino.connected:
            return {
                "success": False,
                "message": "No connection to the Arduino"
            }

        # Calcular coeficientes del filtro IIR
        result = filter_calc.calculate_bandpass_coefficients(
            params.center_freq,
            params.bandwidth
        )

        # Convertir umbral de fase de grados (UI) a radianes (firmware)
        phase_threshold_radians = params.phase_threshold * (math.pi / 180.0)

        # Umbral de magnitud directamente en mV calibrados (aDBS 2.0v)
        magnitude_threshold_mv = float(params.magnitude_threshold)

        # Convertir fase objetivo de grados (UI) a radianes (firmware)
        phase_target_radians = params.phase_target * (math.pi / 180.0)

        # Preparar diccionario de parámetros para ESP32-S3 (SET_ALL de 10 campos, double + mV)
        arduino_params = {
            'b0': float(result['b0']),
            'b1': float(result['b1']),
            'b2': float(result['b2']),
            'a1': float(result['a1']),
            'a2': float(result['a2']),
            'magnitude_threshold': magnitude_threshold_mv,
            'phase_threshold': float(phase_threshold_radians),
            'prediction_delay': params.prediction_delay,
            'center_freq': float(params.center_freq),
            'phase_target': float(phase_target_radians)
        }

        await broadcast_message({
            "type": "log",
            "message": "Sending parameters to the Arduino...",
            "level": "info"
        })

        # Enviar todos los parámetros al Arduino (SET_ALL de 10 campos).
        # to_thread es obligatorio: send_filter_coefficients duerme hasta ~6.5 s
        # entre reintentos y, ejecutado en el event loop, congelaba /ws/data y
        # todos los demás handlers durante ese tiempo.
        if not await asyncio.to_thread(arduino.send_filter_coefficients, arduino_params):
            await broadcast_message({
                "type": "log",
                "message": "Failed to send parameters to the Arduino",
                "level": "error"
            })
            return {
                "success": False,
                "message": "Failed to send parameters to the Arduino"
            }

        await broadcast_message({
            "type": "log",
            "message": "Parameters sent to the Arduino successfully",
            "level": "success"
        })
        return {
            "success": True,
            "message": "All parameters sent to the Arduino"
        }

    except Exception as e:
        await broadcast_message({
            "type": "log",
            "message": f"Error: {str(e)}",
            "level": "error"
        })
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/reset-arduino")
async def reset_arduino():
    """Restaura los valores por defecto en el Arduino"""
    try:
        if not arduino.connected:
            return {
                "success": False,
                "message": "No connection to the Arduino"
            }

        await broadcast_message({
            "type": "log",
            "message": "Restoring default values on the Arduino...",
            "level": "info"
        })

        # to_thread: reset_to_defaults bloquea hasta ~6.5 s entre reintentos.
        if await asyncio.to_thread(arduino.reset_to_defaults):
            # El firmware vuelve a STIM_MODE=0 en RESET. Sin esto la caché del
            # backend seguía diciendo "Amplitud" mientras la placa ya estaba en
            # Phase+Amplitude, y el toggle de la UI quedaba mintiendo.
            current_ui_params["stim_mode"] = config.DEFAULT_STIMULATION_MODE
            current_ui_params["estimator_id"] = 0
            await broadcast_message({
                "type": "stim_mode_status",
                "mode": config.DEFAULT_STIMULATION_MODE,
            })
            await broadcast_message({
                "type": "log",
                "message": "Default values restored on the Arduino",
                "level": "success"
            })
            return {
                "success": True,
                "message": "Default values restored",
                "stim_mode": config.DEFAULT_STIMULATION_MODE,
            }
        else:
            await broadcast_message({
                "type": "log",
                "message": "Failed to restore the default values",
                "level": "error"
            })
            return {
                "success": False,
                "message": "Failed to restore the default values"
            }

    except Exception as e:
        await broadcast_message({
            "type": "log",
            "message": f"Error: {str(e)}",
            "level": "error"
        })
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/default-parameters")
async def get_default_parameters():
    """Obtiene los parámetros por defecto (30 Hz)"""
    return {
        "center_freq": config.DEFAULT_CENTER_FREQ,
        "bandwidth": config.DEFAULT_BANDWIDTH,
        "magnitude_threshold": config.DEFAULT_MAGNITUDE_THRESHOLD_MV,  # En mV para UI
        "phase_threshold": config.DEFAULT_PHASE_THRESHOLD_DEGREES,
        "prediction_delay": config.DEFAULT_PREDICTION_DELAY,
        "phase_target": config.DEFAULT_PHASE_TARGET_DEGREES,  # En grados para UI
        "stim_mode": current_ui_params["stim_mode"],
        "amplitude_stim_frequency_hz": config.AMPLITUDE_STIM_FREQUENCY_HZ,
        "amplitude_stim_pulse_ms": config.AMPLITUDE_STIM_PULSE_DURATION_MS,
    }

# ===== ENDPOINT DE MODO DE ESTIMULACIÓN =====

@app.post("/api/stimulation-mode")
async def set_stimulation_mode(req: StimulationModeRequest):
    """Cambia el modo de estimulación del Arduino (0=Phase+Amplitude, 1=Amplitude)."""
    if req.mode not in (0, 1):
        raise HTTPException(status_code=400, detail="mode must be 0 or 1")

    if not arduino.connected:
        return {"success": False, "message": "No connection to the Arduino"}

    mode_label = "Amplitude (130 Hz · 3 ms)" if req.mode == 1 else "Phase+Amplitude (10 ms)"
    await broadcast_message({
        "type": "log",
        "message": f"Switching stimulation mode to: {mode_label}",
        "level": "info",
    })

    ok = await asyncio.to_thread(arduino.send_stimulation_mode, req.mode)

    if ok:
        current_ui_params["stim_mode"] = req.mode
        await broadcast_message({
            "type": "log",
            "message": f"Stimulation mode applied: {mode_label}",
            "level": "success",
        })
        return {"success": True, "mode": req.mode}

    await broadcast_message({
        "type": "log",
        "message": "Failed to change the stimulation mode on the Arduino",
        "level": "error",
    })
    return {"success": False, "message": "Failed to change the stimulation mode"}

@app.get("/api/stimulation-mode")
async def get_stimulation_mode():
    """
    Devuelve el modo de estimulación actual (cacheado en el backend).

    La caché se siembra desde la placa en /api/connect y se resincroniza en
    /api/reset-arduino. Para leer el estado real del firmware use
    /api/arduino-status.
    """
    return {"mode": current_ui_params["stim_mode"]}


@app.get("/api/arduino-status")
async def get_arduino_status():
    """
    Consulta GET_STATUS al firmware y devuelve sus parámetros reales.

    Útil para verificar que la placa y el backend están sincronizados: devuelve
    coeficientes IIR, umbrales, ganancia Hilbert, bloque CFC/MVL, modo de
    estimulación, frecuencia central y periodo refractario activos.

    Como efecto lateral resincroniza la caché de stim_mode del backend.
    """
    if not arduino.connected:
        return {"success": False, "message": "No connection to the Arduino"}

    status = await asyncio.to_thread(arduino.get_current_parameters)
    if status is None:
        return {"success": False, "message": "The Arduino did not answer GET_STATUS"}

    previous_mode = current_ui_params["stim_mode"]
    current_ui_params["stim_mode"] = status.get("stim_mode", previous_mode)
    if current_ui_params["stim_mode"] != previous_mode:
        logger.info(
            "Caché de stim_mode resincronizada: %s -> %s",
            previous_mode, current_ui_params["stim_mode"],
        )
        await broadcast_message({
            "type": "stim_mode_status",
            "mode": current_ui_params["stim_mode"],
        })

    return {"success": True, "status": status}


# ===== ENDPOINTS DE ESTIMADOR DE FASE (HILBERT127 / OSCILLTRACK / SSPE / ECHT) =====

ESTIMATOR_CATALOG = [
    {"id": 0, "name": "HILBERT127", "label": "Hilbert-127 (12.6 ms FIR)", "group_delay_ms": 12.6},
    {"id": 1, "name": "OSCILLTRACK", "label": "OscillTrack (0-delay LMS)", "group_delay_ms": 0.0},
    {"id": 2, "name": "SSPE", "label": "SSPE (Kalman LTI + 95% CI)", "group_delay_ms": 0.0},
    {"id": 3, "name": "ECHT", "label": "ecHT (128-pt FIR @ 500 Hz)", "group_delay_ms": 0.0},
]


@app.get("/api/estimator")
async def get_estimator():
    """Return active phase estimator status from ESP32-S3 (or cached state if disconnected)."""
    if arduino.connected:
        est = await asyncio.to_thread(arduino.get_estimator_status)
        if est is not None:
            current_ui_params["estimator_id"] = est["estimator_id"]
            return {"success": True, "connected": True, "estimator": est, "catalog": ESTIMATOR_CATALOG}
    return {
        "success": True,
        "connected": arduino.connected,
        "estimator": {
            "estimator_id": current_ui_params["estimator_id"],
            "name": ESTIMATOR_CATALOG[current_ui_params["estimator_id"]]["name"],
        },
        "catalog": ESTIMATOR_CATALOG,
    }


@app.post("/api/estimator")
async def select_estimator(req: EstimatorSelectRequest):
    """Switch active real-time phase estimator on the ESP32-S3 without reflashing."""
    if not arduino.connected:
        return {"success": False, "message": "No connection to the ESP32-S3"}

    # Optional algorithm-specific tuning prior to/alongside switching
    if req.estimator_id == 1 and req.oscilltrack_gain_g is not None:
        dc_g = req.oscilltrack_dc_gain if req.oscilltrack_dc_gain is not None else 0.0006283185
        ok_ot = await asyncio.to_thread(arduino.set_oscilltrack_params, req.oscilltrack_gain_g, dc_g)
        if not ok_ot:
            return {"success": False, "message": "Failed to configure OscillTrack gains"}

    if req.estimator_id == 2 and (req.sspe_ci_gate_deg is not None or req.center_freq is not None):
        fc = req.center_freq or config.DEFAULT_CENTER_FREQ
        bw = req.bandwidth or config.DEFAULT_BANDWIDTH
        ci_gate = req.sspe_ci_gate_deg if req.sspe_ci_gate_deg is not None else 0.0
        preset = default_sspe_config(fc, bw, ci_gate_deg=ci_gate, fs=config.STREAM_SAMPLE_RATE)
        ok_sspe, resp_sspe = await asyncio.to_thread(arduino.set_sspe_command, preset.to_set_sspe_command())
        if not ok_sspe:
            return {"success": False, "message": f"Failed to send SSPE DARE preset ({resp_sspe})"}

    if req.estimator_id == 3 and req.center_freq is not None:
        # ecHT always uses BW = f0/2 (Schreglmann 2021; floor 2 Hz, same as firmware
        # applySetAll). The UI bandwidth slider belongs to the HILBERT127 IIR: a narrow
        # value (e.g. 2 Hz) is below the 3.9 Hz bin spacing of the 128-pt @ 500 Hz
        # window and makes ecHT under-estimate the envelope so it never crosses threshold.
        bw = max(req.center_freq * 0.5, 2.0)
        min_amp = req.echt_min_amp_mv if req.echt_min_amp_mv is not None else 0.0
        ok_echt = await asyncio.to_thread(arduino.set_echt_params, req.center_freq, bw, min_amp)
        if not ok_echt:
            return {"success": False, "message": "Failed to configure ecHT parameters"}

    ok, resp = await asyncio.to_thread(arduino.set_estimator, req.estimator_id)
    if not ok:
        return {"success": False, "message": f"Failed to switch estimator ({resp})"}

    current_ui_params["estimator_id"] = req.estimator_id
    est_status = await asyncio.to_thread(arduino.get_estimator_status)
    entry = ESTIMATOR_CATALOG[req.estimator_id]

    await broadcast_message({
        "type": "log",
        "message": f"Phase estimator switched to {entry['label']} ({resp})",
        "level": "success",
    })
    return {
        "success": True,
        "response": resp,
        "estimator": est_status or {"estimator_id": req.estimator_id, "name": entry["name"]},
    }


@app.post("/api/sspe/calibrate")
async def calibrate_sspe(req: SspeCalibrateRequest):
    """
    Fit Wodeyar (2021) / Soulat (2019) SSPE via EM + DARE on the live 1 kHz
    raw voltage buffer (or an explicit signal_mv array) and download SET_SSPE
    to the ESP32-S3.
    """
    if req.signal_mv is not None:
        samples = np.asarray(req.signal_mv, dtype=np.float64)
    else:
        n_needed = int(round(req.duration_seconds * config.STREAM_SAMPLE_RATE))
        if len(voltage_pac_buffer) < int(0.5 * config.STREAM_SAMPLE_RATE):
            return {
                "success": False,
                "message": (
                    f"Not enough live stream data in buffer "
                    f"({len(voltage_pac_buffer)} samples; start stream for at least 1 s first)"
                ),
            }
        buf_snapshot = list(voltage_pac_buffer)
        samples = np.asarray(buf_snapshot[-n_needed:], dtype=np.float64)

    try:
        cal = await asyncio.to_thread(
            fit_sspe_em,
            samples,
            config.STREAM_SAMPLE_RATE,
            req.target_freq_hz,
            req.bandwidth_hz,
            req.n_osc,
            req.ci_gate_deg,
            req.max_iter,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    uploaded = False
    activated = False
    hw_response = None
    if arduino.connected:
        ok_cmd, hw_response = await asyncio.to_thread(arduino.set_sspe_command, cal.to_set_sspe_command())
        uploaded = ok_cmd
        if ok_cmd and req.activate:
            ok_act, _ = await asyncio.to_thread(arduino.set_estimator, 2)
            activated = ok_act
            if ok_act:
                current_ui_params["estimator_id"] = 2

    target_osc = cal.oscillators[cal.target_idx]
    await broadcast_message({
        "type": "log",
        "message": (
            f"SSPE EM fit ({len(samples)} pts, {cal.em_iterations} iters): "
            f"target={target_osc.freq_hz:.2f} Hz (a={target_osc.a:.4f}), "
            f"uploaded={uploaded}, active={activated}"
        ),
        "level": "success" if (uploaded or not arduino.connected) else "error",
    })

    return {
        "success": True if (not arduino.connected or uploaded) else False,
        "samples_used": len(samples),
        "uploaded": uploaded,
        "activated": activated,
        "hw_response": hw_response,
        "calibration": cal.to_dict(),
    }


@app.get("/api/perf")
async def get_perf():
    """Return latest 1-second Core 1 timing benchmark from the ESP32-S3 (GET_PERF)."""
    if not arduino.connected:
        return {"success": False, "message": "No connection to the ESP32-S3"}
    perf = await asyncio.to_thread(arduino.get_perf_telemetry)
    if perf is None:
        return {"success": False, "message": "ESP32-S3 did not answer GET_PERF"}
    return {"success": True, "perf": perf}

# ===== ENDPOINTS CFC / MVL =====

@app.post("/api/cfc/configure")
async def configure_cfc(params: CFCParameters):
    """
    Configura Cross-Frequency Coupling (CFC) con Mean Vector Length (MVL)

    Calcula coeficientes IIR para banda HFO y envía SET_CFC al Arduino.
    """
    try:
        if not arduino.connected:
            return {"success": False, "message": "No connection to the Arduino"}

        # Calcular coeficientes IIR para banda HFO
        hfo_result = filter_calc.calculate_bandpass_coefficients(
            params.hfo_center_freq,
            params.hfo_bandwidth
        )

        # Convertir ventana de segundos a muestras (a 5000 Hz, no decimado)
        window_n = int(params.window_seconds * config.DEFAULT_SAMPLE_RATE)
        window_n = max(config.CFC_WINDOW_MIN_SAMPLES, min(window_n, config.CFC_WINDOW_MAX_SAMPLES))

        cfc_params = {
            'enabled': params.enabled,
            'window_n': window_n,
            'hfo_b0': float(hfo_result['b0']),
            'hfo_b1': float(hfo_result['b1']),
            'hfo_b2': float(hfo_result['b2']),
            'hfo_a1': float(hfo_result['a1']),
            'hfo_a2': float(hfo_result['a2']),
            'hfo_center_freq': float(params.hfo_center_freq)
        }

        await broadcast_message({
            "type": "log",
            "message": f"CFC: {'enabling' if params.enabled else 'disabling'} MVL, HFO={params.hfo_center_freq}±{params.hfo_bandwidth/2:.0f} Hz, window={params.window_seconds}s ({window_n} samples)",
            "level": "info"
        })

        if await asyncio.to_thread(arduino.send_cfc_config, cfc_params):
            # La media móvil que normaliza el MVL debe cubrir la MISMA ventana
            # temporal que usa el firmware, pero contada en muestras del stream
            # (decimado 2:1), no en muestras del ADC.
            mvl_tracker.resize(max(
                MVL_NORM_MIN_SAMPLES,
                int(window_n / config.SERIAL_DECIMATION),
            ))
            mvl_tracker.reset()

            await broadcast_message({
                "type": "log",
                "message": "CFC configured successfully",
                "level": "success"
            })
            return {"success": True, "message": "CFC configured", "window_n": window_n}
        else:
            await broadcast_message({
                "type": "log",
                "message": "Failed to configure CFC on the Arduino",
                "level": "error"
            })
            return {"success": False, "message": "Failed to configure CFC"}

    except Exception as e:
        await broadcast_message({
            "type": "log",
            "message": f"Error CFC: {str(e)}",
            "level": "error"
        })
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/compute-pac")
async def compute_pac_endpoint(params: PACParameters):
    """
    Calcula PAC Comodulogram on-demand usando el buffer rolling de voltaje crudo.

    Filtra el voltaje en N bandas de fase (beta) y M bandas de amplitud (HFO),
    aplica Hilbert y calcula MVL para cada par. Retorna matriz NxM lista para Plotly heatmap.
    """
    fs = config.STREAM_SAMPLE_RATE

    if len(voltage_pac_buffer) < int(fs * 2):
        raise HTTPException(
            status_code=400,
            detail=f"Buffer too small: {len(voltage_pac_buffer)} samples (needs at least {int(fs * 2)})"
        )

    # Recortar al rango solicitado
    window_samples = int(min(params.window_seconds, PAC_BUFFER_SECONDS) * fs)
    buffer_array = np.fromiter(voltage_pac_buffer, dtype=np.float64)
    if buffer_array.size > window_samples:
        buffer_array = buffer_array[-window_samples:]

    # Delegamos el cómputo pesado (filtfilt + Hilbert × N×M bandas) a un thread
    # del executor. NumPy/SciPy liberan el GIL durante las operaciones
    # vectorizadas, por lo que un ThreadPoolExecutor (vía asyncio.to_thread)
    # es suficiente para que el event loop siga despachando /ws/data sin
    # microcortes. Un ProcessPoolExecutor añadiría costos de pickle del
    # buffer (~30k floats) y arranque del worker sin beneficio real aquí.
    try:
        result = await asyncio.to_thread(
            compute_pac_matrix,
            buffer_array,
            fs=fs,
            phase_freq_min=params.phase_freq_min,
            phase_freq_max=params.phase_freq_max,
            phase_n_bins=params.phase_n_bins,
            phase_bandwidth=params.phase_bandwidth,
            amp_freq_min=params.amp_freq_min,
            amp_freq_max=params.amp_freq_max,
            amp_n_bins=params.amp_n_bins,
            amp_bandwidth=params.amp_bandwidth,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.exception("Error calculando PAC comodulogram")
        raise HTTPException(status_code=500, detail=f"PAC error: {str(e)}")

    await broadcast_message({
        "type": "log",
        "message": (
            f"PAC computed: max MVL={result['max_mvl']:.4f} (norm.) / "
            f"{result['max_mvl_raw']:.2f} mV at "
            f"({result['max_phase_freq']:.1f} Hz × {result['max_amp_freq']:.1f} Hz), "
            f"window={result['duration_seconds']:.1f}s"
        ),
        "level": "info"
    })

    return {"success": True, **result}


# ===== ENDPOINTS DE AUTO BETA TRACKING =====

@app.post("/api/auto-beta-tracking/enable")
async def enable_auto_beta_tracking():
    """Activa el seguimiento automático de frecuencia beta."""
    auto_beta_tracking["enabled"] = True
    auto_beta_tracking["current_center_freq"] = None
    auto_beta_tracking["update_count"] = 0
    await broadcast_message({
        "type": "log",
        "message": "Auto Beta Tracking enabled",
        "level": "success"
    })
    await broadcast_message({
        "type": "auto_beta_status",
        "enabled": True
    })
    return {"success": True, "status": "enabled"}

@app.post("/api/auto-beta-tracking/disable")
async def disable_auto_beta_tracking():
    """Desactiva el seguimiento automático de frecuencia beta."""
    auto_beta_tracking["enabled"] = False
    await broadcast_message({
        "type": "log",
        "message": "Auto Beta Tracking disabled",
        "level": "info"
    })
    await broadcast_message({
        "type": "auto_beta_status",
        "enabled": False
    })
    return {"success": True, "status": "disabled"}

@app.post("/api/auto-beta-tracking/delay-follows")
async def set_delay_follows_tracking(request: DelayFollowsRequest):
    """
    Decide si el seguimiento recalcula el retardo de predicción.

    Apagarlo reproduce la condición `trackON_delayOFF` de la campaña: el
    seguimiento reajusta el filtro y conserva el retardo del operador.
    """
    auto_beta_tracking["delay_follows_tracking"] = request.enabled
    await broadcast_message({
        "type": "log",
        "message": (
            "Auto-Beta: the prediction delay now follows the tracked frequency"
            if request.enabled else
            "Auto-Beta: the prediction delay stays as the operator set it"
        ),
        "level": "info"
    })
    await broadcast_message({
        "type": "auto_beta_delay_follows",
        "enabled": request.enabled
    })
    return {"success": True, "delay_follows_tracking": request.enabled}

@app.get("/api/auto-beta-tracking/status")
async def get_auto_beta_status():
    """Obtiene el estado del seguimiento automático de frecuencia beta."""
    return auto_beta_tracking

# ===== ENDPOINTS DE GRABACIÓN =====

@app.post("/api/recording/start")
async def start_recording(request: RecordingStartRequest = None):
    """
    Inicia la grabación de datos del stream

    Los datos se guardan en formato CSV con las siguientes columnas:
    - sample_index: Índice de la muestra (contador a 1012 Hz)
    - timestamp: Timestamp derivado del índice de muestra (s)
    - host_timestamp: Timestamp del host (s)
    - voltage: Voltaje del ADC decimado con promedio anti-alias (V)
    - filtered: Señal filtrada, muestra retrasada y alineada con fase/envolvente (V)
    - magnitude: Envolvente beta (mV)
    - phase_degrees: Fase instantánea beta (grados)
    - pulse_active: Estado del pin de estimulación (0/1, válido en ambos modos)
    - mvl: Mean Vector Length ponderado por amplitud (mV, 0 si CFC deshabilitado)
    - mvl_normalized: MVL adimensional = mvl / amplitud HFO media (~k/2)
    - mvl_phase_degrees: Fase preferida del acoplamiento (grados)
    - hfo_envelope: Envolvente de la banda HFO (mV, 0 si CFC deshabilitado)

    Args:
        request: Opcional - nombre del archivo (se generará automáticamente si no se proporciona)

    Returns:
        JSON con estado de la operación
    """
    try:
        filename = request.filename if request else None
        result = data_recorder.start_recording(filename)

        if result["success"]:
            await broadcast_message({
                "type": "log",
                "message": result["message"],
                "level": "success"
            })
            await broadcast_message({
                "type": "recording_status",
                "is_recording": True,
                "filename": result["filename"]
            })
        else:
            await broadcast_message({
                "type": "log",
                "message": result["message"],
                "level": "warning"
            })

        return result

    except Exception as e:
        error_msg = f"Failed to start recording: {str(e)}"
        await broadcast_message({
            "type": "log",
            "message": error_msg,
            "level": "error"
        })
        raise HTTPException(status_code=500, detail=error_msg)

@app.post("/api/recording/stop")
async def stop_recording():
    """
    Detiene la grabación actual

    Returns:
        JSON con información de la grabación (samples, duración, etc)
    """
    try:
        result = data_recorder.stop_recording()

        if result["success"]:
            message = f"Recording finished: {result['samples_recorded']} samples in {result['duration_seconds']:.1f}s"
            await broadcast_message({
                "type": "log",
                "message": message,
                "level": "success"
            })
            await broadcast_message({
                "type": "recording_status",
                "is_recording": False,
                "filename": None
            })
        else:
            await broadcast_message({
                "type": "log",
                "message": result["message"],
                "level": "warning"
            })

        return result

    except Exception as e:
        error_msg = f"Failed to stop recording: {str(e)}"
        await broadcast_message({
            "type": "log",
            "message": error_msg,
            "level": "error"
        })
        raise HTTPException(status_code=500, detail=error_msg)

@app.get("/api/recording/status")
async def get_recording_status():
    """
    Obtiene el estado actual de la grabación

    Returns:
        JSON con información del estado:
        - is_recording: bool
        - filename: str (null si no está grabando)
        - samples_recorded: int
        - duration_seconds: float
    """
    try:
        return data_recorder.get_status()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/recordings")
async def list_recordings():
    """
    Lista todas las grabaciones disponibles

    Returns:
        JSON con lista de grabaciones, cada una con:
        - filename: nombre del archivo
        - size_bytes: tamaño en bytes
        - size_mb: tamaño en MB
        - created: fecha de creación
        - modified: fecha de modificación
    """
    try:
        recordings = data_recorder.list_recordings()
        return {
            "success": True,
            "count": len(recordings),
            "recordings": recordings
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/recordings/{filename}")
async def download_recording(filename: str):
    """
    Descarga una grabación específica

    Args:
        filename: Nombre del archivo de grabación

    Returns:
        Archivo CSV para descarga
    """
    try:
        filepath = data_recorder.get_recording_path(filename)
        if filepath:
            return FileResponse(
                filepath,
                media_type="text/csv",
                filename=filename
            )
        else:
            raise HTTPException(status_code=404, detail="Recording not found")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/recordings/{filename}")
async def delete_recording(filename: str):
    """
    Elimina una grabación

    Args:
        filename: Nombre del archivo a eliminar

    Returns:
        JSON con resultado de la operación
    """
    try:
        result = data_recorder.delete_recording(filename)

        if result["success"]:
            await broadcast_message({
                "type": "log",
                "message": result["message"],
                "level": "info"
            })
        else:
            await broadcast_message({
                "type": "log",
                "message": result["message"],
                "level": "warning"
            })

        return result

    except Exception as e:
        error_msg = f"Failed to delete recording: {str(e)}"
        await broadcast_message({
            "type": "log",
            "message": error_msg,
            "level": "error"
        })
        raise HTTPException(status_code=500, detail=error_msg)

# ===== ARCHIVOS ESTÁTICOS =====

static_dir = os.path.join(os.path.dirname(__file__), "static")
if not os.path.exists(static_dir):
    os.makedirs(static_dir)

app.mount("/static", StaticFiles(directory=static_dir), name="static")

@app.get("/")
async def read_root():
    """Sirve la página principal"""
    html_path = os.path.join(os.path.dirname(__file__), "templates", "index.html")
    if os.path.exists(html_path):
        return FileResponse(html_path)
    else:
        return HTMLResponse(content="<h1>Interface not found. Run the server after creating the templates.</h1>")

# ===== PUNTO DE ENTRADA =====

if __name__ == "__main__":
    import uvicorn
    logger.info("=" * 60)
    logger.info("aDBSinador - Sistema de Estimulación Cerebral Profunda Adaptativa")
    logger.info("Arduino DUE")
    logger.info("Megaomega engineering for well-being © 2025")
    logger.info("=" * 60)
    logger.info("Iniciando servidor web en http://localhost:%s", config.SERVER_PORT)
    logger.info("Presione Ctrl+C para detener el servidor")

    uvicorn.run(app, host=config.SERVER_HOST, port=config.SERVER_PORT, log_level=config.LOG_LEVEL, ws="wsproto")
