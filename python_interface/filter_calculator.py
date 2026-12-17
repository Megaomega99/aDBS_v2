"""
Calculadora de coeficientes de filtros digitales para aDBS

Este módulo proporciona herramientas para calcular coeficientes de filtros digitales
que serán utilizados en el Arduino para procesamiento en tiempo real:
- Filtro IIR pasa-banda (biquad) para aislar frecuencias de interés
- Filtro FIR de Hilbert para cálculo de envolvente analítica y fase instantánea
- Estimación de retardos introducidos por los filtros
"""

import logging
import numpy as np
from scipy import signal
from typing import Dict, Any

import config


logger = logging.getLogger(__name__)


class FilterCalculator:
    """
    Calcula coeficientes de filtros digitales para Arduino

    Genera coeficientes en formato Q15 (punto fijo) para procesamiento eficiente
    en microcontroladores de 32 bits.
    """

    def __init__(self, fs: float = config.DEFAULT_SAMPLE_RATE):
        """
        Inicializa el calculador de filtros

        Args:
            fs: Frecuencia de muestreo en Hz (por defecto 5000.0 Hz en aDBS 2.0v)
        """
        self.fs = fs

    def calculate_bandpass_coefficients(self,
                                       center_freq: float,
                                       bandwidth: float = 9.0,
                                       q_factor: float = 2.333) -> Dict[str, Any]:
        """
        Calcula coeficientes de un filtro IIR pasa-banda de segundo orden (biquad)

        Utiliza el método de diseño por transformada bilineal con igualación de BW.
        El filtro resultante es de la forma:
            H(z) = (b0 + b1*z^-1 + b2*z^-2) / (1 + a1*z^-1 + a2*z^-2)

        Args:
            center_freq: Frecuencia central del filtro en Hz
            bandwidth: Ancho de banda (-3dB) en Hz (si >0, se recalcula Q)
            q_factor: Factor de calidad Q (se ignora si bandwidth > 0)

        Returns:
            Diccionario con:
            - Coeficientes normalizados (b, a) como arrays numpy
            - Coeficientes en formato Q15 entero para Arduino (b0_q15, b1_q15, etc)
            - Respuesta en frecuencia (magnitud dB y fase)
            - Información de retardo de grupo en la frecuencia central
        """
        # Calcular frecuencia angular normalizada
        w0 = 2.0 * np.pi * center_freq / self.fs

        # Si se especifica bandwidth, recalcular Q
        if bandwidth > 0:
            q_factor = center_freq / bandwidth

        # Calcular parámetro alpha para el diseño del filtro
        alpha = np.sin(w0) / (2.0 * q_factor)

        # Coeficientes del numerador (pasa-banda)
        b0 = alpha
        b1 = 0.0
        b2 = -alpha

        # Coeficientes del denominador
        a0 = 1.0 + alpha
        a1 = -2.0 * np.cos(w0)
        a2 = 1.0 - alpha

        # Normalizar dividiendo por a0 (forma canónica con a0=1)
        b0_norm = b0 / a0
        b1_norm = b1 / a0
        b2_norm = b2 / a0
        a1_norm = a1 / a0
        a2_norm = a2 / a0

        # Arrays numpy para análisis de respuesta en frecuencia
        b = np.array([b0_norm, b1_norm, b2_norm])
        a = np.array([1.0, a1_norm, a2_norm])

        # Convertir a formato Q15 (punto fijo 16 bits con 15 bits fraccionarios)
        # Escala: 1.0 = 32768 (2^15)
        q15_scale = 2**15

        b0_q15 = int(round(b0_norm * q15_scale))
        b1_q15 = int(round(b1_norm * q15_scale))
        b2_q15 = int(round(b2_norm * q15_scale))
        a1_q15 = int(round(a1_norm * q15_scale))
        a2_q15 = int(round(a2_norm * q15_scale))

        # Factor de escala (no se usa actualmente, reservado para normalización de ganancia)
        scale_factor = 1.0

        # Calcular respuesta en frecuencia del filtro (2048 puntos)
        w, h = signal.freqz(b, a, worN=2048, fs=self.fs)

        # Calcular retardo de grupo (group delay) en la frecuencia central
        # El retardo de grupo indica cuántas muestras se retrasa la señal al pasar por el filtro
        try:
            import warnings
            with warnings.catch_warnings():
                # Suprimir advertencias de división por cero en frecuencias de corte
                warnings.filterwarnings('ignore', category=RuntimeWarning)
                warnings.filterwarnings('ignore', category=UserWarning)

                # Calcular retardo de grupo a través de todas las frecuencias
                w_delay, gd = signal.group_delay((b, a), fs=self.fs)

                # Reemplazar valores NaN/Inf por 0 (pueden ocurrir en frecuencias de corte)
                gd = np.nan_to_num(gd, nan=0.0, posinf=0.0, neginf=0.0)

                # Interpolar para obtener el retardo exacto en la frecuencia central
                center_delay_samples = np.interp(center_freq, w_delay, gd)

                # Si el resultado no es válido, usar aproximación analítica
                if not np.isfinite(center_delay_samples) or center_delay_samples <= 0:
                    # Aproximación para filtro pasa-banda: tau_g ≈ 1/(π*BW) en segundos
                    # o equivalente: tau_g ≈ 2*Q/ω0 donde ω0 = 2*π*f0/fs
                    center_delay_samples = self.fs / (np.pi * bandwidth)
        except (ValueError, RuntimeError, FloatingPointError) as exc:
            logger.warning("No se pudo calcular group delay con scipy (%s). Usando aproximación.", exc)
            # Si falla el cálculo, usar aproximación: delay ≈ 1/(π*BW) en segundos
            center_delay_samples = self.fs / (np.pi * bandwidth)

        return {
            'b': b,
            'a': a,
            'b0': float(b0_norm),
            'b1': float(b1_norm),
            'b2': float(b2_norm),
            'a1': float(a1_norm),
            'a2': float(a2_norm),
            'b0_q15': b0_q15,
            'b1_q15': b1_q15,
            'b2_q15': b2_q15,
            'a1_q15': a1_q15,
            'a2_q15': a2_q15,
            'frequency': w,
            'magnitude_db': 20 * np.log10(np.abs(h) + 1e-10),
            'phase': np.angle(h),
            'center_delay_samples': center_delay_samples,
            'center_delay_ms': (center_delay_samples / self.fs) * 1000,
            'center_freq': center_freq,
            'bandwidth': bandwidth,
            'q_factor': q_factor,
            'scale_factor': scale_factor
        }

    def calculate_hilbert_coefficients(self,
                                     center_freq: float,
                                     num_taps: int = config.HILBERT_TAPS) -> Dict[str, Any]:
        """
        Calcula coeficientes de un filtro FIR transformador de Hilbert

        El transformador de Hilbert genera un desfase de -90° para calcular la
        señal analítica (componente real + j*componente imaginaria). Esto permite
        calcular la envolvente y fase instantánea de la señal.

        Los coeficientes son float (no Q15) para precisión de señal analítica y fase.
        Solo los índices impares desde el centro son no-cero (~N/2 MACs efectivos).

        Args:
            center_freq: Frecuencia central para calcular ganancia del Hilbert a esa freq
            num_taps: Número de coeficientes del filtro FIR (debe ser impar)

        Returns:
            Diccionario con:
            - coefficients_float: coeficientes float para firmware
            - gain_at_center: ganancia real del filtro a center_freq (DFT compleja)
            - Respuesta en frecuencia (magnitud y fase)
            - Retardo del filtro (siempre (num_taps-1)/2)
        """
        # Asegurar que num_taps sea impar (requisito del transformador de Hilbert)
        if num_taps % 2 == 0:
            num_taps += 1

        # Índice central del filtro (punto de simetría)
        center = (num_taps - 1) // 2
        n = np.arange(num_taps) - center

        # Calcular kernel ideal del transformador de Hilbert
        # h[n] = (2/π) * sin²(πn/2) / n para n≠0, h[0]=0
        # Equivalente: h[n] = 2/(πk) para k impar, 0 para k par (donde k = n - center)
        hilbert_kernel = np.zeros(num_taps)
        for i, ni in enumerate(n):
            if ni != 0:
                hilbert_kernel[i] = (2.0 / np.pi) * (np.sin(np.pi * ni / 2.0)**2) / ni

        # Aplicar ventana de Hamming para reducir efectos de Gibbs (oscilaciones)
        window = signal.windows.hamming(num_taps)
        hilbert_kernel *= window

        # Calcular respuesta en frecuencia del filtro diseñado
        w, h_response = signal.freqz(hilbert_kernel, worN=2048, fs=self.fs)

        # Calcular ganancia real a la frecuencia central usando DFT compleja
        # |H(ω)| = |Σ h[n] * exp(-jωn)|  (NO la fórmula buggy |Σ h[n]*sin(ωn)|)
        omega = 2.0 * np.pi * center_freq / self.fs
        H_complex = sum(hilbert_kernel[i] * np.exp(-1j * omega * i) for i in range(num_taps))
        gain_at_center = abs(H_complex)

        return {
            'coefficients': hilbert_kernel,
            'coefficients_float': hilbert_kernel.tolist(),
            'num_taps': num_taps,
            'frequency': w,
            'magnitude': np.abs(h_response),
            'magnitude_db': 20 * np.log10(np.abs(h_response) + 1e-10),
            'phase': np.angle(h_response),
            'center_freq': center_freq,
            'gain_at_center': gain_at_center,
            'delay_samples': (num_taps - 1) / 2.0
        }

    def estimate_total_delay(self,
                           iir_delay: float,
                           hilbert_taps: int = config.HILBERT_TAPS,
                           center_freq: float = None) -> Dict[str, float]:
        """
        Calcula cuánto hay que esperar para estimular en la MISMA fase de la
        señal real que se acaba de detectar en la señal filtrada.

        QUÉ RETARDO CUENTA PARA LA FASE (y cuál no)
        -------------------------------------------
        Sólo el del **filtro de Hilbert**. El biquad pasa-banda RBJ de ganancia
        unidad que diseña `calculate_bandpass_coefficients` cumple

            H(f0) = 1   exactamente:  |H| = 1  y  fase = 0

        en su frecuencia central (se puede comprobar sustituyendo z = e^{jw0} en
        la función de transferencia; hay un test que lo verifica). Así que una
        sinusoide en f0 **no sufre ningún desplazamiento de fase** al pasar por
        el IIR. Su retardo de grupo —que con bandas estrechas llega a cientos de
        muestras: 214.9 con bw=3 Hz— describe el retardo de la ENVOLVENTE, no de
        la portadora. Meterlo en un cálculo de fase es un error de categoría.

        El FIR de Hilbert sí es un retardo real de la señal: el firmware toma la
        parte real de `hilbert_buffer[center_idx]`, que es la señal filtrada
        retrasada exactamente (N-1)/2 = 25 muestras, y la imaginaria del FIR
        centrado en la misma muestra. La fase que publica corresponde a t-25.

        MODELO DEL DETECTOR (verificado contra src/main.cpp)
        ---------------------------------------------------
        El firmware dispara cuando la fase que publica se acerca a PHASE_TARGET
        (0° = pico positivo por defecto). En ese instante la señal real pasó por
        esa fase hace `hilbert_delay` muestras, así que para estimular en su
        siguiente aparición hay que esperar lo que le falta al ciclo:

            PREDICTION_DELAY = periodo - (hilbert_delay mod periodo)

        El resultado está en (0, periodo], es INDEPENDIENTE de PHASE_TARGET, e
        INDEPENDIENTE DEL ANCHO DE BANDA. A 20 Hz: 101.20 - 25 = 76.20 -> 76.

        El módulo cubre el caso de frecuencias altas, donde el periodo es menor
        que las 25 muestras del Hilbert (por encima de ~81 Hz).

        NOTAS HISTÓRICAS
        ----------------
        1. `1.5 * periodo - filter_delay`, derivada de un detector antiguo que
           disparaba en el MÍNIMO de la señal filtrada para estimular en el
           máximo siguiente. Devolvía NEGATIVOS cuando el retardo de los filtros
           superaba 1.5 periodos: con fc=20/bw=3 daba -70.7 muestras.
        2. `periodo - (iir_delay + hilbert_delay) mod periodo`, que incluía el
           retardo de grupo del IIR. Como ese retardo depende fuertemente del
           ancho de banda, la recomendación variaba de forma absurda con un
           parámetro que no afecta a la fase: a 20 Hz sugería 81 muestras con
           bw=3, 58 con bw=5.2, 6 con bw=9 y 33 con bw=15, cuando las cuatro
           deben sugerir 76.

        Args:
            iir_delay: Retardo de grupo del filtro IIR en muestras. Se informa
                (determina la latencia de DETECCIÓN, cuándo la envolvente cruza
                el umbral) pero NO entra en el cálculo de fase.
            hilbert_taps: Número de coeficientes del filtro de Hilbert
            center_freq: Frecuencia central de la oscilación en Hz (opcional).
                Sin ella no se puede predecir el siguiente ciclo y sólo se
                informa del retardo de los filtros.

        Returns:
            Diccionario con retardos en muestras y milisegundos, más
            `recommended_prediction_delay` para configurar en el Arduino.
        """
        # Retardo del filtro FIR de Hilbert (siempre simétrico). Es el ÚNICO que
        # desplaza la fase de la portadora, y por tanto el único que cuenta aquí.
        hilbert_delay = (hilbert_taps - 1) / 2.0

        # Retardo total de los filtros: se informa porque determina la latencia
        # con la que la ENVOLVENTE cruza el umbral (latencia de detección), pero
        # no interviene en la predicción de fase.
        filter_delay_samples = iir_delay + hilbert_delay

        # Si se proporciona frecuencia central, predecir la siguiente aparición
        # de la fase detectada en la señal real.
        if center_freq and center_freq > 0:
            period_samples = self.fs / center_freq  # Período completo en muestras
            half_period_samples = period_samples / 2.0  # Informativo para la interfaz

            # La señal real pasó por la fase objetivo hace hilbert_delay muestras.
            # El módulo descuenta los ciclos completos ya transcurridos (relevante
            # sólo por encima de ~81 Hz, donde el periodo baja de 25 muestras), y
            # el resto es lo que falta para que la fase vuelva a aparecer.
            # Resultado garantizado en (0, period_samples].
            residual = hilbert_delay % period_samples
            total_delay_samples = period_samples - residual

        else:
            # Sin frecuencia central, solo compensar retardo del filtro
            half_period_samples = 0.0
            period_samples = 0.0
            total_delay_samples = filter_delay_samples

        # Convertir a milisegundos
        filter_delay_ms = (filter_delay_samples / self.fs) * 1000
        half_period_ms = (half_period_samples / self.fs) * 1000 if center_freq else 0.0
        period_ms = (period_samples / self.fs) * 1000 if center_freq else 0.0
        total_delay_ms = (total_delay_samples / self.fs) * 1000

        # Recomendar un valor entero que el Arduino y la API puedan aceptar.
        # A frecuencias muy bajas el periodo supera el máximo configurable
        # (p. ej. a 1 Hz el periodo son 2024 muestras frente al tope de 1000),
        # así que se acota y se informa de que se hizo.
        raw_recommended = int(round(total_delay_samples))
        recommended_delay = max(
            config.PREDICTION_DELAY_MIN,
            min(raw_recommended, config.PREDICTION_DELAY_MAX),
        )

        return {
            'recommended_raw_samples': raw_recommended,
            'recommended_clamped': recommended_delay != raw_recommended,
            'iir_delay_samples': iir_delay,
            'hilbert_delay_samples': hilbert_delay,
            # El retardo que realmente desplaza la fase de la portadora: sólo el
            # Hilbert. Es el que se usa para calcular la recomendación.
            'phase_delay_samples': hilbert_delay,
            'phase_delay_ms': (hilbert_delay / self.fs) * 1000,
            # IIR + Hilbert: latencia con la que la ENVOLVENTE cruza el umbral.
            # Se informa para la latencia de detección, no para la fase.
            'filter_delay_samples': filter_delay_samples,
            'filter_delay_ms': filter_delay_ms,
            'period_samples': period_samples if center_freq else 0.0,
            'period_ms': period_ms,
            'half_period_samples': half_period_samples,
            'half_period_ms': half_period_ms,
            'total_delay_samples': total_delay_samples,
            'total_delay_ms': total_delay_ms,
            'recommended_prediction_delay': recommended_delay,
            'current_prediction_delay': config.DEFAULT_PREDICTION_DELAY,
            'center_freq': center_freq if center_freq else 0.0
        }

    # TODO: No utilizado actualmente - método de conveniencia para pruebas
    def get_default_coefficients(self) -> Dict[str, Any]:
        """
        Retorna coeficientes por defecto para filtro de 30 Hz ± 10 Hz

        Estos son los valores predefinidos en el firmware del Arduino.
        Útil para verificación y pruebas.

        Returns:
            Diccionario con coeficientes Q15 y parámetros del filtro
        """
        result = self.calculate_bandpass_coefficients(30.0, 10.0)
        return {
            'b0_q15': result['b0_q15'],
            'b1_q15': result['b1_q15'],
            'b2_q15': result['b2_q15'],
            'a1_q15': result['a1_q15'],
            'a2_q15': result['a2_q15'],
            'center_freq': 30.0,
            'bandwidth': 10.0,
            'q_factor': result['q_factor'],
            'prediction_delay_samples': 1
        }


# ===== PROGRAMA DE PRUEBA =====
if __name__ == "__main__":
    # Crear instancia del calculador
    calc = FilterCalculator(fs=2024.0)

    # Calcular coeficientes para filtro de 30 Hz ± 10 Hz
    result = calc.calculate_bandpass_coefficients(30.0, 10.0)

    print("Coeficientes del filtro (30 Hz ± 10 Hz):")
    print(f"b0_q15 = {result['b0_q15']}")
    print(f"b1_q15 = {result['b1_q15']}")
    print(f"b2_q15 = {result['b2_q15']}")
    print(f"a1_q15 = {result['a1_q15']}")
    print(f"a2_q15 = {result['a2_q15']}")
    print(f"\nRetraso en frecuencia central: {result['center_delay_samples']:.2f} muestras")
    print(f"Retraso en frecuencia central: {result['center_delay_ms']:.2f} ms")

    # Calcular coeficientes Hilbert (51 taps float)
    hilbert = calc.calculate_hilbert_coefficients(30.0, 51)
    print(f"\nHilbert FIR ({hilbert['num_taps']} taps):")
    print(f"  Ganancia a 30 Hz: {hilbert['gain_at_center']:.4f}")
    print(f"  Retardo: {hilbert['delay_samples']:.0f} muestras")
    print(f"  Coeficientes no-cero: {sum(1 for c in hilbert['coefficients_float'] if c != 0.0)}")

    # Calcular PREDICTION_DELAY
    delay_info = calc.estimate_total_delay(
        result['center_delay_samples'],
        hilbert_taps=51,
        center_freq=30.0
    )
    print(f"\n=== ANALISIS DE TIMING ===")
    print(f"Retardo filtros (IIR+Hilbert): {delay_info['filter_delay_samples']:.2f} muestras ({delay_info['filter_delay_ms']:.2f} ms)")
    print(f"PREDICTION_DELAY recomendado: {delay_info['recommended_prediction_delay']} muestras")
