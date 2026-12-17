"""
Procesador FFT para aDBSinador - Sistema aDBS

Este modulo calcula la FFT de la senal en ventanas de tiempo configurable
y proporciona analisis de bandas de frecuencia cerebral (Alpha, Beta, Gamma).

Caracteristicas:
- Buffer circular para acumular datos
- FFT con ventana de Hanning para reducir spectral leakage
- Extraccion de bandas de frecuencia EEG
- Deteccion de frecuencia dominante
- Preparado para control automatico del filtro
"""

import logging
import numpy as np
from collections import deque
from typing import Dict, List, Optional, Tuple
import time
from scipy.signal import welch as scipy_welch, butter, filtfilt, get_window, hilbert


logger = logging.getLogger(__name__)


class FFTProcessor:
    """
    Procesador de FFT en tiempo real para senales de EEG/LFP.

    Acumula datos en un buffer circular y calcula la FFT cuando
    el buffer esta lleno, proporcionando el espectro de potencia
    y analisis de bandas de frecuencia.
    """

    # Definicion de bandas de frecuencia cerebral (EEG)
    EEG_BANDS = {
        'alpha': {'min': 8, 'max': 13, 'color': '#4CAF50'},   # Verde
        'beta': {'min': 13, 'max': 30, 'color': '#2196F3'},   # Azul
        'gamma': {'min': 30, 'max': 60, 'color': '#9C27B0'}   # Purpura
    }

    def __init__(
        self,
        sample_rate: float = 500.0,
        window_seconds: float = 2.0,
        freq_min: float = 8.0,
        freq_max: float = 60.0,
        overlap: float = 0.5,
        n_windows: int = 8
    ):
        """
        Inicializa el procesador FFT con estimacion espectral de Welch.

        Args:
            sample_rate: Tasa de muestreo de los datos (Hz)
            window_seconds: Duracion de cada sub-ventana Welch (segundos)
            freq_min: Frecuencia minima a mostrar (Hz)
            freq_max: Frecuencia maxima a mostrar (Hz)
            overlap: Solapamiento entre sub-ventanas Welch (0.0 a 0.9)
            n_windows: Numero de sub-ventanas a promediar
        """
        self.sample_rate = sample_rate
        self.window_seconds = window_seconds
        self.freq_min = freq_min
        self.freq_max = freq_max
        self.overlap = overlap
        self.n_windows = n_windows

        # Tamaño de cada sub-ventana Welch
        # A 1012 Hz con window_seconds=2.0: window_size=2024, hop_size=1012.
        # (Los valores 1012/506 que figuraban aquí eran de cuando el stream
        # iba a 506 Hz.)
        self.window_size = int(window_seconds * sample_rate)
        self.hop_size = int(self.window_size * (1 - overlap))

        # Solape que espera scipy.welch, EN MUESTRAS. No es hop_size: el hop es
        # el avance entre ventanas y el solape es lo que comparten, así que
        # noverlap = window_size - hop_size. Ambos coinciden por accidente sólo
        # con overlap=0.5 (window - window/2 = window/2), que es el valor por
        # defecto; con cualquier otro solape divergen y el promediado de Welch se
        # hacía con un solape distinto del configurado.
        self.welch_noverlap = self.window_size - self.hop_size

        # Buffer total para contener todas las ventanas solapadas
        # A 1012 Hz: 2024 + 7*1012 = 9108 muestras (~9 s de historia)
        self.buffer_size = self.window_size + (n_windows - 1) * self.hop_size

        # Buffer circular para acumular muestras
        self.buffer = deque(maxlen=self.buffer_size)

        # Contador de muestras desde el ultimo calculo FFT
        self.samples_since_last_fft = 0

        # Disparar FFT cada hop (una ventana nueva de datos)
        self.samples_for_new_fft = self.hop_size

        # Ultimo resultado de FFT
        self.last_fft_result: Optional[Dict] = None
        self.last_fft_time: float = 0

        # Historial de espectrograma (columnas STFT individuales)
        # Cada columna es un hop = window_seconds*(1-overlap) = 1.0 s con la
        # configuración por defecto (ventana 2 s, solape 50 %, stream 1012 Hz),
        # así que 60 columnas son ~60 s de historia.
        self.spectrogram_max_columns = 60
        self.spectrogram_columns: List[List[float]] = []
        self.spectrogram_times: List[float] = []

        # Pre-calcular los indices de frecuencia
        self._precompute_frequency_indices()

    def _precompute_frequency_indices(self):
        """Pre-calcula los indices de frecuencia para el rango de interes."""
        # Frecuencias del FFT (resolución = sample_rate / window_size)
        self.frequencies = np.fft.rfftfreq(self.window_size, 1.0 / self.sample_rate)

        # Indices para el rango de frecuencias de interes
        self.freq_mask = (self.frequencies >= self.freq_min) & (self.frequencies <= self.freq_max)
        self.display_frequencies = self.frequencies[self.freq_mask]

        # Indices para cada banda EEG
        self.band_indices = {}
        for band_name, band_info in self.EEG_BANDS.items():
            mask = (self.display_frequencies >= band_info['min']) & \
                   (self.display_frequencies < band_info['max'])
            self.band_indices[band_name] = mask

    def add_sample(self, voltage: float) -> Optional[Dict]:
        """
        Agrega una muestra al buffer y calcula FFT si corresponde.

        Args:
            voltage: Valor de voltaje de la muestra

        Returns:
            Diccionario con resultados FFT si se calculo, None si no
        """
        self.buffer.append(voltage)
        self.samples_since_last_fft += 1

        # Verificar si tenemos suficientes datos para calcular FFT
        if len(self.buffer) >= self.buffer_size and \
           self.samples_since_last_fft >= self.samples_for_new_fft:
            return self.compute_fft()

        return None

    def add_samples(self, voltages: List[float]) -> Optional[Dict]:
        """
        Agrega multiples muestras al buffer.

        Args:
            voltages: Lista de valores de voltaje

        Returns:
            Diccionario con resultados FFT si se calculo, None si no
        """
        result = None
        for v in voltages:
            r = self.add_sample(v)
            if r is not None:
                result = r
        return result

    def compute_fft(self) -> Dict:
        """
        Calcula la FFT del buffer actual.

        Returns:
            Diccionario con:
            - frequencies: Array de frecuencias (Hz)
            - power_spectrum: Espectro de potencia (dB o unidades^2/Hz)
            - dominant_freq: Frecuencia dominante (Hz)
            - dominant_power: Potencia en la frecuencia dominante
            - band_powers: Potencia en cada banda EEG
            - timestamp: Timestamp del calculo
        """
        # Resetear contador
        self.samples_since_last_fft = 0

        # Estimacion espectral de Welch: promedia n_windows ventanas de Hann solapadas al 50%
        # scipy maneja el enventanado, la remocion de DC (detrend) y el promediado internamente
        f_welch, pxx = scipy_welch(
            np.array(self.buffer),
            fs=self.sample_rate,
            window='hann',
            nperseg=self.window_size,
            noverlap=self.welch_noverlap,
            detrend='constant',   # elimina media por segmento
            scaling='density'     # PSD en unidades^2/Hz
        )

        # Extraer solo el rango de frecuencias de interes
        display_mask = (f_welch >= self.freq_min) & (f_welch <= self.freq_max)
        display_power = pxx[display_mask]
        display_frequencies = f_welch[display_mask]

        # Convertir a dB para mejor visualizacion
        # Agregar pequeno valor para evitar log(0)
        power_db = 10 * np.log10(display_power + 1e-12)

        # Encontrar frecuencia dominante
        dominant_idx = np.argmax(display_power)
        dominant_freq = display_frequencies[dominant_idx]
        dominant_power = display_power[dominant_idx]
        dominant_power_db = power_db[dominant_idx]

        # Calcular potencia en cada banda
        band_powers = {}
        for band_name, mask in self.band_indices.items():
            if np.any(mask):
                band_power = np.mean(display_power[mask])
                band_powers[band_name] = {
                    'power': float(band_power),
                    'power_db': float(10 * np.log10(band_power + 1e-12)),
                    'color': self.EEG_BANDS[band_name]['color'],
                    'freq_range': [self.EEG_BANDS[band_name]['min'],
                                   self.EEG_BANDS[band_name]['max']]
                }

        # Columna STFT individual: FFT de la ventana mas reciente (ultima ventana
        # del buffer). Debe quedar en la MISMA escala que la PSD de Welch de
        # arriba, porque la interfaz alterna entre ambas vistas con un botón.
        #
        # La densidad espectral unilateral es |FFT(x*w)|^2 * 2/(fs * sum(w^2)).
        # Antes se normalizaba por (fs * N), que ignora la pérdida de potencia de
        # la ventana y el factor 2 del espectro unilateral: con Hann,
        # sum(w^2) ~ 0.375*N, y el resultado quedaba 10*log10(0.375/2) = -7.27 dB
        # por debajo de la traza de Welch para el mismo dato.
        #
        # Se usa get_window('hann', N) en vez de np.hanning(N) porque es
        # exactamente la ventana que scipy_welch construye con window='hann'
        # (periódica, sym=False); np.hanning devuelve la simétrica y dejaba una
        # discrepancia residual entre las dos vistas.
        latest_window = np.array(self.buffer)[-self.window_size:]
        latest_window = latest_window - np.mean(latest_window)  # remover DC
        stft_window = get_window('hann', self.window_size)
        windowed = latest_window * stft_window
        stft_fft = np.abs(np.fft.rfft(windowed)) ** 2
        stft_fft = stft_fft * (2.0 / (self.sample_rate * np.sum(stft_window ** 2)))
        stft_freqs = np.fft.rfftfreq(self.window_size, 1.0 / self.sample_rate)
        stft_mask = (stft_freqs >= self.freq_min) & (stft_freqs <= self.freq_max)
        stft_power_db = 10 * np.log10(stft_fft[stft_mask] + 1e-12)

        # Acumular columna en historial del espectrograma
        self.spectrogram_columns.append(stft_power_db.tolist())
        self.spectrogram_times.append(time.time())
        if len(self.spectrogram_columns) > self.spectrogram_max_columns:
            self.spectrogram_columns.pop(0)
            self.spectrogram_times.pop(0)

        # Construir resultado
        self.last_fft_result = {
            'frequencies': display_frequencies.tolist(),
            'power_spectrum': power_db.tolist(),
            'power_linear': display_power.tolist(),
            'dominant_freq': float(dominant_freq),
            'dominant_power': float(dominant_power),
            'dominant_power_db': float(dominant_power_db),
            'band_powers': band_powers,
            'buffer_filled': len(self.buffer) / self.buffer_size,
            'timestamp': time.time(),
            'window_seconds': self.window_seconds,
            'n_windows': self.n_windows,
            'sample_rate': self.sample_rate,
            'spectrogram': {
                'power_matrix': self.spectrogram_columns,
                'times': self.spectrogram_times,
                'frequencies': display_frequencies.tolist()
            }
        }

        self.last_fft_time = time.time()

        return self.last_fft_result

    def get_buffer_status(self) -> Dict:
        """
        Obtiene el estado actual del buffer.

        Returns:
            Diccionario con informacion del estado del buffer
        """
        return {
            'samples_collected': len(self.buffer),
            'buffer_size': self.buffer_size,
            'fill_percentage': len(self.buffer) / self.buffer_size * 100,
            'samples_until_next_fft': max(0, self.samples_for_new_fft - self.samples_since_last_fft),
            'ready_for_fft': len(self.buffer) >= self.buffer_size
        }

    def reset(self):
        """Reinicia el buffer y el estado del procesador."""
        self.buffer.clear()
        self.samples_since_last_fft = 0
        self.last_fft_result = None
        self.last_fft_time = 0
        self.spectrogram_columns.clear()
        self.spectrogram_times.clear()

    def get_dominant_frequency(self) -> Optional[float]:
        """
        Obtiene la ultima frecuencia dominante calculada.

        Returns:
            Frecuencia dominante en Hz, o None si no hay datos
        """
        if self.last_fft_result:
            return self.last_fft_result['dominant_freq']
        return None

    # TODO: No utilizado actualmente - el auto-beta-tracking usa su propia lógica en web_server.py
    def get_recommended_filter_params(self) -> Optional[Dict]:
        """
        Obtiene parametros de filtro recomendados basados en la FFT.

        Esto es util para el control automatico del filtro.

        Returns:
            Diccionario con center_freq y bandwidth recomendados,
            o None si no hay datos suficientes
        """
        if not self.last_fft_result:
            return None

        dominant_freq = self.last_fft_result['dominant_freq']

        # Determinar en que banda esta la frecuencia dominante
        for band_name, band_info in self.EEG_BANDS.items():
            if band_info['min'] <= dominant_freq < band_info['max']:
                # Recomendar filtro centrado en la frecuencia dominante
                # con ancho de banda adaptativo
                bandwidth = min(9.0, (band_info['max'] - band_info['min']) / 2)

                return {
                    'center_freq': dominant_freq,
                    'bandwidth': bandwidth,
                    'band': band_name,
                    'confidence': self.last_fft_result['dominant_power']
                }

        return None

    def get_beta_dominant_frequency(self) -> Optional[Tuple[float, float]]:
        """
        Obtiene la frecuencia con mayor potencia en banda beta (13-30 Hz).

        Returns:
            Tuple (freq, power) o None si no hay FFT calculada
        """
        if not self.last_fft_result:
            return None

        beta_mask = self.band_indices.get('beta')
        if beta_mask is None or not np.any(beta_mask):
            return None

        power_linear = np.array(self.last_fft_result['power_linear'])
        beta_power = power_linear[beta_mask]
        beta_freqs = self.display_frequencies[beta_mask]

        max_idx = np.argmax(beta_power)
        return (float(beta_freqs[max_idx]), float(beta_power[max_idx]))


def _bandpass_filter(signal: np.ndarray, fs: float, low: float, high: float, order: int = 4) -> np.ndarray:
    """Filtro Butterworth pasa-banda bidireccional (filtfilt, fase cero)."""
    nyq = 0.5 * fs
    low_n = max(low / nyq, 1e-4)
    high_n = min(high / nyq, 0.999)
    b, a = butter(order, [low_n, high_n], btype='band')
    return filtfilt(b, a, signal)


def _make_band_edges(f_min: float, f_max: float, n_bins: int, bandwidth: float) -> List[Tuple[float, float, float]]:
    """Genera lista de (low, high, center) para n_bins bandas distribuidas en [f_min, f_max]."""
    centers = np.linspace(f_min, f_max, n_bins)
    return [(c - bandwidth / 2, c + bandwidth / 2, float(c)) for c in centers]


def compute_pac_matrix(
    voltage_buffer: np.ndarray,
    fs: float,
    phase_freq_min: float = 13.0,
    phase_freq_max: float = 30.0,
    phase_n_bins: int = 9,
    phase_bandwidth: float = 4.0,
    amp_freq_min: float = 100.0,
    amp_freq_max: float = 400.0,
    amp_n_bins: int = 10,
    amp_bandwidth: float = 80.0,
) -> Dict:
    """
    Calcula matriz Phase-Amplitude Coupling (PAC) usando Mean Vector Length (Canolty 2006).

    Para cada par (banda de fase i, banda de amplitud j):
      MVL_raw[i,j]  = | mean( A_j(t) * exp(i * phi_i(t)) ) |
      MVL_norm[i,j] = MVL_raw[i,j] / mean( A_j(t) )

    NORMALIZACIÓN
    -------------
    El MVL crudo de Canolty está PONDERADO POR AMPLITUD: sus unidades son las de
    la señal de entrada. Eso hace que el comodulograma esté dominado por las
    bandas con más energía, y no por las que realmente están acopladas — en una
    señal con un HFO fuerte a 305 Hz, toda la fila de 305 Hz se ilumina aunque no
    haya acoplamiento, simplemente porque ahí hay amplitud.

    Dividir por la amplitud media de la banda elimina ese sesgo y da una métrica
    adimensional y comparable entre bandas, sujetos y ganancias distintas.

    Interpretación: para una envolvente modulada sinusoidalmente
    A(t) = A0*(1 + k*sin(phi)), se cumple MVL_norm = k/2. Es decir, el valor
    normalizado es la MITAD de la profundidad de modulación:
        k = 0.9 -> 0.45  |  k = 0.4 -> 0.20  |  k = 0 (sin acoplar) -> ~0

    LOCALIZACIÓN DEL PICO
    ---------------------
    El máximo se busca sobre la matriz CRUDA, no sobre la normalizada. La
    normalizada es buen estimador del tamaño del efecto pero mal localizador:
    en bandas casi vacías divide por una amplitud minúscula y amplifica el
    ruido, de modo que el máximo se escapa a bandas adyacentes sin señal.
    Se localiza con la cruda (robusta) y se reporta el valor normalizado ahí.

    REQUISITOS DE LAS BANDAS (Aru et al. 2015)
    ------------------------------------------
    Los valores por defecto cumplen dos condiciones que, si se violan, producen
    PAC espurio o subestimado. El llamante puede romperlas; se avisa por log.

    1. amp_bandwidth >= 2 * phase_freq_max
       La modulación crea bandas laterales en f_amp ± f_phase. Si la banda de
       amplitud no las contiene, el acoplamiento se subestima. Con el ancho
       antiguo de 40 Hz y beta a 22 Hz, un acoplamiento real de k/2 = 0.45 se
       medía como 0.14: un factor 3 de subestimación.

    2. amp_freq_min - amp_bandwidth/2 > phase_freq_max
       Las bandas de amplitud y de fase no pueden solaparse, o la señal se
       acopla consigo misma. Con amp_freq_min = 50 y ancho 80, la banda más
       baja cubría 10-90 Hz, solapando la banda beta 13-30 Hz y generando un
       pico espurio incluso en señales sin ningún acoplamiento.

    Args:
        voltage_buffer: Señal cruda (1D ndarray)
        fs: Frecuencia de muestreo (Hz)
        phase_freq_min/max/n_bins: Rango y resolución de bandas de fase (típicamente beta 13-30 Hz)
        phase_bandwidth: Ancho de cada banda de fase (Hz)
        amp_freq_min/max/n_bins: Rango y resolución de bandas de amplitud (típicamente HFO 50-400 Hz)
        amp_bandwidth: Ancho de cada banda de amplitud (Hz)

    Returns:
        Diccionario con:
          - phase_centers: Lista de centros de bandas de fase (Hz)
          - amp_centers: Lista de centros de bandas de amplitud (Hz)
          - mvl_matrix: Matriz [amp_n_bins x phase_n_bins] NORMALIZADA (adimensional).
                        Es la que se representa: filas = freq HFO, cols = freq beta
          - mvl_matrix_raw: La misma matriz sin normalizar, en unidades de la
                        señal de entrada (mV si el buffer viene en mV)
          - amp_means: Amplitud media de cada banda de amplitud (denominador usado)
          - max_mvl / max_mvl_raw: Máximos de cada matriz
          - max_phase_freq, max_amp_freq: Coordenadas del máximo NORMALIZADO
          - n_samples, duration_seconds
    """
    if voltage_buffer.size < int(fs * 2):
        raise ValueError(f"Buffer demasiado corto: {voltage_buffer.size} muestras (mínimo {int(fs * 2)})")

    # Criterios de Aru et al. 2015 (ver docstring). No se aborta: hay usos
    # legítimos fuera de estas condiciones, pero el resultado deja de ser
    # interpretable sin saberlo.
    if amp_bandwidth < 2 * phase_freq_max:
        logger.warning(
            "amp_bandwidth=%.0f Hz < 2*phase_freq_max=%.0f Hz: las bandas laterales "
            "de la modulación quedan fuera de la banda de amplitud y el PAC se "
            "SUBESTIMARÁ.", amp_bandwidth, 2 * phase_freq_max,
        )
    if amp_freq_min - amp_bandwidth / 2 <= phase_freq_max:
        logger.warning(
            "La banda de amplitud más baja (%.0f-%.0f Hz) solapa la banda de fase "
            "(hasta %.0f Hz): la señal se acopla consigo misma y aparecerá PAC "
            "espurio.", amp_freq_min - amp_bandwidth / 2,
            amp_freq_min + amp_bandwidth / 2, phase_freq_max,
        )

    # Remover DC y normalizar para mejor estabilidad numérica
    signal = np.asarray(voltage_buffer, dtype=np.float64)
    signal = signal - np.mean(signal)

    phase_bands = _make_band_edges(phase_freq_min, phase_freq_max, phase_n_bins, phase_bandwidth)
    amp_bands = _make_band_edges(amp_freq_min, amp_freq_max, amp_n_bins, amp_bandwidth)

    # Pre-calcular fases instantáneas para cada banda de fase
    phases = []
    for low, high, _ in phase_bands:
        filtered = _bandpass_filter(signal, fs, low, high)
        phases.append(np.angle(hilbert(filtered)))

    # Pre-calcular envolventes para cada banda de amplitud
    amplitudes = []
    for low, high, _ in amp_bands:
        filtered = _bandpass_filter(signal, fs, low, high)
        amplitudes.append(np.abs(hilbert(filtered)))

    # Amplitud media de cada banda: denominador de la normalización
    amp_means = np.array([np.mean(a) for a in amplitudes], dtype=np.float64)

    # Calcular MVL para cada par
    mvl_raw = np.zeros((amp_n_bins, phase_n_bins), dtype=np.float64)
    for i, phi in enumerate(phases):
        complex_phase = np.exp(1j * phi)
        for j, amp in enumerate(amplitudes):
            mvl_raw[j, i] = np.abs(np.mean(amp * complex_phase))

    # Normalizar fila a fila por la amplitud media de esa banda. Sin esto el
    # comodulograma mide "dónde hay energía", no "dónde hay acoplamiento".
    safe_means = np.where(amp_means > 1e-12, amp_means, np.inf)
    mvl_matrix = mvl_raw / safe_means[:, np.newaxis]

    # Máximo localizado sobre la matriz CRUDA (ver docstring): es robusta,
    # mientras que la normalizada se desvía a bandas vacías.
    max_idx = np.unravel_index(np.argmax(mvl_raw), mvl_raw.shape)
    phase_centers = [c for _, _, c in phase_bands]
    amp_centers = [c for _, _, c in amp_bands]

    # Suelo de ruido aproximado del MVL normalizado: la envolvente de una banda
    # de ancho B decorrelaciona cada ~1/B s, así que en T segundos hay ~T*B
    # muestras independientes y el vector medio de fases aleatorias cae como
    # 1/sqrt(T*B). Un pico por debajo de esto no es distinguible del ruido.
    duration = signal.size / fs
    noise_floor = float(1.0 / np.sqrt(max(duration * amp_bandwidth, 1.0)))

    return {
        'phase_centers': phase_centers,
        'amp_centers': amp_centers,
        'mvl_matrix': mvl_matrix.tolist(),
        'mvl_matrix_raw': mvl_raw.tolist(),
        'amp_means': amp_means.tolist(),
        'max_mvl': float(mvl_matrix[max_idx]),
        'max_mvl_raw': float(mvl_raw[max_idx]),
        'max_phase_freq': phase_centers[max_idx[1]],
        'max_amp_freq': amp_centers[max_idx[0]],
        'noise_floor': noise_floor,
        'n_samples': int(signal.size),
        'duration_seconds': float(duration),
    }
