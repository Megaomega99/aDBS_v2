#!/usr/bin/env python3
"""
Generador de señales sintéticas con acoplamiento fase-amplitud (PAC) para
validar el sistema aDBS con un Analog Discovery 3 (Digilent) + WaveForms.

MODELO DE SEÑAL (Canolty 2006 / Tort 2010)
------------------------------------------
    s(t) = A_beta * sin(2*pi*f_beta*t)
         + A_hfo  * m(t) * sin(2*pi*f_hfo*t)
         + ruido

    m(t) = 1 + k * sin(2*pi*f_beta*t - phi_pref)

`m(t)` modula la amplitud del HFO con la FASE del componente beta:
- k = 0.0  -> HFO de amplitud constante: NO hay acoplamiento (control negativo)
- k = 0.9  -> acoplamiento fuerte
- phi_pref -> fase beta preferida a la que el HFO alcanza su máximo.
              Con phi_pref = 0 el HFO es máximo en el pico positivo del beta.

ELECCIÓN DE FRECUENCIAS
-----------------------
f_beta = 22 Hz y f_hfo = 305 Hz. Son enteros, así que un buffer de 1 segundo
contiene un número entero de ciclos de ambos (y de las bandas laterales de
modulación, 305±22 = 283 y 327 Hz). Eso permite que WaveForms repita el buffer
indefinidamente sin discontinuidad en el punto de bucle.

Además caen cerca de los centros de bin del comodulograma PAC del proyecto:
- eje de fase:     linspace(13, 30, 9)   -> bin 4 = 21.5 Hz  (22 está a 0.5 Hz)
- eje de amplitud: linspace(100, 400, 10) -> bin 6 = 300 Hz  (305 está a 5 Hz)
y 305 Hz queda en el centro de la banda HFO por defecto del firmware (200-400 Hz).

La relación 305/22 = 13.86 NO es armónica, de modo que el pico de PAC no puede
explicarse por armónicos del beta (el artefacto clásico de los análisis PAC).

Uso:
    python generate_pac_test_signal.py                 # genera y verifica todo
    python generate_pac_test_signal.py --no-verify     # sólo genera
"""

import argparse
import sys
from pathlib import Path

import numpy as np

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
sys.path.insert(0, str(REPO_ROOT / "python_interface"))

import config  # noqa: E402
from fft_processor import compute_pac_matrix  # noqa: E402

# ===== PARÁMETROS DE LA SEÑAL =====
BUFFER_SECONDS = 1.0      # 1 s -> Frequency = 1 Hz en WaveForms
# Debe COINCIDIR con el buffer del AWG que reporta el diálogo Import Custom
# ("Buffer size is N samples"). Si el fichero trae más muestras que el buffer,
# WaveForms tiene que ajustarlas y no está documentado si remuestrea o trunca;
# truncar rompería el número entero de ciclos y con él la continuidad del bucle.
# El AD3 permite hasta 32768 según configuración de dispositivo; 16384 es lo
# habitual y da 16384 Hz de reproducción, sobradísimo para 305 Hz.
N_SAMPLES = 16384
F_BETA = 22.0             # Hz (proveedor de fase)
F_HFO = 305.0             # Hz (portadora modulada en amplitud)

# Reparto de amplitud entre componentes (antes de normalizar a +/-1).
# El beta se lleva la mayor parte porque es lo que dispara el detector:
# con Amplitude = 1 V en el AWG, la envolvente beta queda en ~700 mV, muy por
# encima del umbral por defecto de 200 mV.
A_BETA = 0.70
A_HFO = 0.30

NOISE_SIGMA = 0.01        # ruido blanco pequeño, para que no sea irrealmente limpio
PEAK_TARGET = 0.98        # margen para no llegar a fondo de escala del DAC


def generate_pac_signal(
    n_samples: int = N_SAMPLES,
    duration: float = BUFFER_SECONDS,
    f_beta: float = F_BETA,
    f_hfo: float = F_HFO,
    coupling_k: float = 0.9,
    phi_pref_deg: float = 0.0,
    a_beta: float = A_BETA,
    a_hfo: float = A_HFO,
    noise_sigma: float = NOISE_SIGMA,
    seed: int = 42,
):
    """
    Devuelve (samples, info) con el buffer normalizado a +/-PEAK_TARGET.

    `info['beta_amplitude']` es la amplitud del componente beta DESPUÉS de
    normalizar, expresada como fracción del ajuste Amplitude del AWG. Es el dato
    que permite predecir la envolvente que verá el detector.

    El bucle es continuo: el último sample empalma con el primero porque no se
    incluye el instante t = duration (endpoint=False).
    """
    rng = np.random.default_rng(seed)
    t = np.linspace(0.0, duration, n_samples, endpoint=False)

    phi_pref = np.deg2rad(phi_pref_deg)

    beta = np.sin(2 * np.pi * f_beta * t)

    # Modulador normalizado a pico 1 para que a_hfo sea la amplitud MÁXIMA del
    # HFO independientemente de k (así k cambia la profundidad de modulación,
    # no la potencia total del HFO).
    modulator = 1.0 + coupling_k * np.sin(2 * np.pi * f_beta * t - phi_pref)
    modulator /= (1.0 + coupling_k)

    hfo = modulator * np.sin(2 * np.pi * f_hfo * t)

    signal = a_beta * beta + a_hfo * hfo
    if noise_sigma > 0:
        signal = signal + noise_sigma * rng.standard_normal(n_samples)

    # Normalizar a pico exacto: así el ajuste Amplitude de WaveForms es
    # directamente la tensión de pico, se marque o no la casilla Normalize.
    peak = np.max(np.abs(signal))
    gain = PEAK_TARGET / peak

    info = {
        'beta_amplitude': a_beta * gain,
        'hfo_amplitude_max': a_hfo * gain,
        'hfo_amplitude_min': a_hfo * gain * (1.0 - coupling_k) / (1.0 + coupling_k),
        'peak': PEAK_TARGET,
    }
    return signal * gain, info


def write_waveforms_csv(path: Path, samples: np.ndarray) -> None:
    """
    Escribe una columna de valores en [-1, 1], sin cabecera.

    Es el formato que acepta el importador de formas de onda personalizadas de
    WaveForms (Wavegen -> Type: Custom -> Import). El número de muestras debe
    coincidir con el buffer del AWG que el propio diálogo indica arriba a la
    izquierda del gráfico ("Buffer size is N samples"), para que el mapeo sea
    1:1 y WaveForms no tenga que remuestrear ni truncar.
    """
    path.write_text(
        "\n".join(f"{v:.6f}" for v in samples) + "\n",
        encoding="ascii",
    )


def simulate_arduino_chain(samples: np.ndarray, duration: float) -> np.ndarray:
    """
    Simula lo que el backend acaba recibiendo, para poder verificar la señal
    con el mismo código de análisis que corre en producción:

      1. El AWG reproduce el buffer a n_samples/duration Hz.
      2. El ADC del DUE muestrea a 2024 Hz.
      3. El firmware promedia 2 muestras consecutivas (FIR anti-alias) y
         decima 2:1 -> stream de 1012 Hz.
    """
    fs_awg = len(samples) / duration
    fs_adc = config.DEFAULT_SAMPLE_RATE

    # Remuestreo a la rejilla del ADC (interpolación lineal; el AWG va muy
    # sobremuestreado respecto a 2024 Hz, así que el error es despreciable).
    n_adc = int(round(duration * fs_adc))
    t_adc = np.arange(n_adc) / fs_adc
    t_awg = np.arange(len(samples)) / fs_awg
    adc = np.interp(t_adc, t_awg, samples, period=duration)

    # Promedio de 2 + decimación 2:1, igual que el firmware
    usable = (len(adc) // config.SERIAL_DECIMATION) * config.SERIAL_DECIMATION
    return adc[:usable].reshape(-1, config.SERIAL_DECIMATION).mean(axis=1)


def analyze(samples: np.ndarray, duration: float, repeats: int = 20) -> dict:
    """
    Pasa la señal por la cadena simulada y la analiza con el MISMO código que
    corre en producción (compute_pac_matrix), más el ángulo del vector medio.

    Devuelve las métricas necesarias para comparar variantes entre sí.
    """
    # El PAC necesita >= 2 s; repetimos el buffer como lo hará el AWG en bucle.
    looped = np.tile(samples, repeats)
    # x1000: el backend guarda el buffer PAC en mV, no en voltios normalizados.
    stream = simulate_arduino_chain(looped, duration * repeats) * 1000.0

    result = compute_pac_matrix(stream, fs=config.STREAM_SAMPLE_RATE)
    matrix = np.array(result['mvl_matrix'])

    # MVL en la celda objetivo (la más cercana al par realmente generado).
    phase_centers = np.array(result['phase_centers'])
    amp_centers = np.array(result['amp_centers'])
    i_phase = int(np.argmin(np.abs(phase_centers - F_BETA)))
    i_amp = int(np.argmin(np.abs(amp_centers - F_HFO)))

    return {
        'matrix': matrix,
        'noise_floor': result['noise_floor'],
        'target_mvl': float(matrix[i_amp, i_phase]),
        'target_cell': (float(phase_centers[i_phase]), float(amp_centers[i_amp])),
        'peak_mvl': result['max_mvl'],
        'peak_cell': (result['max_phase_freq'], result['max_amp_freq']),
        'preferred_phase_deg': _preferred_phase_deg(stream),
    }


def _preferred_phase_deg(stream: np.ndarray) -> float:
    """
    Fase beta preferida del acoplamiento: angle(mean(A_HFO * exp(j*phi_beta))).

    Es la misma cantidad que el firmware publica como `mvl_phase`, así que sirve
    para predecir qué debe leerse en el panel Beta-HFO.
    """
    from scipy.signal import butter, filtfilt, hilbert

    fs = config.STREAM_SAMPLE_RATE
    nyq = 0.5 * fs

    b, a = butter(4, [(F_BETA - 5) / nyq, (F_BETA + 5) / nyq], btype='band')
    beta_phase = np.angle(hilbert(filtfilt(b, a, stream)))

    b, a = butter(4, [(F_HFO - 50) / nyq, (F_HFO + 50) / nyq], btype='band')
    hfo_env = np.abs(hilbert(filtfilt(b, a, stream)))

    return float(np.rad2deg(np.angle(np.mean(hfo_env * np.exp(1j * beta_phase)))))


# ===== CATÁLOGO DE FICHEROS A GENERAR =====
VARIANTS = [
    {
        "filename": "pac_strong_22x305.csv",
        "coupling_k": 0.9,
        "phi_pref_deg": 0.0,
        "expect_coupling": True,
        "description": "Acoplamiento fuerte (k=0.9), HFO máximo en el pico positivo del beta",
    },
    {
        "filename": "pac_medium_22x305.csv",
        "coupling_k": 0.4,
        "phi_pref_deg": 0.0,
        "expect_coupling": True,
        "description": "Acoplamiento medio (k=0.4): el MVL debe quedar entre el fuerte y el control",
    },
    {
        "filename": "pac_none_22x305.csv",
        "coupling_k": 0.0,
        "phi_pref_deg": 0.0,
        "expect_coupling": False,
        "description": "CONTROL NEGATIVO: mismo beta y mismo HFO, pero sin modulación",
    },
    {
        "filename": "pac_strong_phase90_22x305.csv",
        "coupling_k": 0.9,
        "phi_pref_deg": 90.0,
        "expect_coupling": True,
        "description": "Acoplamiento fuerte desplazado 90 grados: verifica el readout de fase preferida",
    },
    {
        "filename": "beta_only_22hz.csv",
        "coupling_k": 0.0,
        "phi_pref_deg": 0.0,
        "a_hfo": 0.0,
        "expect_coupling": False,
        "description": "Sólo beta 22 Hz: para calibrar umbral, fase y disparo de pulsos sin HFO",
    },
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=TOOLS_DIR / "pac_signals",
                        help="directorio de salida")
    parser.add_argument("--samples", type=int, default=N_SAMPLES,
                        help=f"muestras por fichero; debe coincidir con el buffer "
                             f"del AWG que indica el diálogo Import Custom "
                             f"(por defecto {N_SAMPLES})")
    parser.add_argument("--no-verify", action="store_true",
                        help="no ejecutar la verificación con compute_pac_matrix")
    args = parser.parse_args()

    n_samples = args.samples
    if n_samples % 2 != 0:
        print("[ERROR] --samples debe ser par (decimación 2:1 del firmware)")
        return 1

    out_dir = args.out
    out_dir.mkdir(parents=True, exist_ok=True)

    fs_awg = n_samples / BUFFER_SECONDS
    nyquist_awg = fs_awg / 2
    top_component = F_HFO + F_BETA  # banda lateral superior
    if nyquist_awg <= top_component * 4:
        print(f"[AVISO] {n_samples} muestras dan Nyquist {nyquist_awg:.0f} Hz, poco "
              f"margen sobre la componente más alta ({top_component:.0f} Hz).")

    print("=== Generador de señales PAC para Analog Discovery 3 ===")
    print(f"Muestras por fichero : {n_samples}  (= buffer del AWG, mapeo 1:1)")
    print(f"Duración del buffer  : {BUFFER_SECONDS} s  -> WaveForms Frequency = "
          f"{1.0 / BUFFER_SECONDS:.0f} Hz")
    print(f"Tasa de reproducción : {fs_awg:.0f} Hz  -> 'Sample rate' del diálogo "
          f"Import = {fs_awg / 1000:.3f} kHz")
    print(f"f_beta / f_HFO       : {F_BETA:.0f} Hz / {F_HFO:.0f} Hz "
          f"(ratio {F_HFO / F_BETA:.2f}, no armónico)")
    print(f"Ciclos por buffer    : beta {F_BETA * BUFFER_SECONDS:.0f}, "
          f"HFO {F_HFO * BUFFER_SECONDS:.0f} (enteros -> bucle continuo)")
    print(f"Salida               : {out_dir}\n")

    metrics = {}
    for variant in VARIANTS:
        kwargs = {k: v for k, v in variant.items()
                  if k not in ("filename", "description", "expect_coupling")}
        samples, info = generate_pac_signal(n_samples=n_samples, **kwargs)

        path = out_dir / variant["filename"]
        write_waveforms_csv(path, samples)

        print(f"[{path.name}]  {variant['description']}")
        print(f"    pico = {np.max(np.abs(samples)):.3f}   "
              f"RMS = {np.sqrt(np.mean(samples ** 2)):.3f}")
        print(f"    amplitud beta = {info['beta_amplitude']:.3f} x Amplitude del AWG"
              f"  ->  {info['beta_amplitude'] * 1000:.0f} mV con Amplitude = 1 V")
        if info['hfo_amplitude_max'] > 0:
            print(f"    amplitud HFO  = {info['hfo_amplitude_min'] * 1000:.0f} "
                  f"a {info['hfo_amplitude_max'] * 1000:.0f} mV con Amplitude = 1 V")

        if not args.no_verify:
            m = analyze(samples, BUFFER_SECONDS)
            metrics[variant["filename"]] = m
            print(f"    MVL norm. en celda objetivo {m['target_cell'][0]:.1f} x "
                  f"{m['target_cell'][1]:.0f} Hz = {m['target_mvl']:.4f}"
                  f"   (suelo de ruido {m['noise_floor']:.4f})")
            print(f"    máximo de la matriz    = {m['peak_mvl']:.4f} en "
                  f"({m['peak_cell'][0]:.1f} Hz x {m['peak_cell'][1]:.0f} Hz)")
            print(f"    fase beta preferida    = {m['preferred_phase_deg']:+.1f}°")
        print()

    if args.no_verify:
        print("Verificación omitida (--no-verify).")
        return 0

    return _check_expectations(metrics)


def _check_expectations(metrics: dict) -> int:
    """
    Comprobaciones CRUZADAS entre variantes.

    El MVL de compute_pac_matrix no está normalizado, así que su valor absoluto
    no dice gran cosa por sí solo: depende de la amplitud del HFO. Lo que sí es
    concluyente es comparar la MISMA celda entre variantes, que es exactamente
    el protocolo que se seguirá en el banco.
    """
    print("=== Comprobaciones cruzadas ===")
    strong = metrics["pac_strong_22x305.csv"]
    medium = metrics["pac_medium_22x305.csv"]
    none = metrics["pac_none_22x305.csv"]
    phase90 = metrics["pac_strong_phase90_22x305.csv"]
    beta_only = metrics["beta_only_22hz.csv"]

    checks = []

    # 1. El acoplamiento fuerte debe tener su máximo en la celda objetivo.
    hit = (abs(strong['peak_cell'][0] - F_BETA) <= 2.5
           and abs(strong['peak_cell'][1] - F_HFO) <= 35.0)
    checks.append(("el máximo de pac_strong cae en el par generado", hit))

    # 2. Gradiente de acoplamiento: fuerte > medio > control, en la misma celda.
    checks.append((
        f"MVL fuerte ({strong['target_mvl']:.4f}) > medio ({medium['target_mvl']:.4f})",
        strong['target_mvl'] > medium['target_mvl'],
    ))
    checks.append((
        f"MVL medio ({medium['target_mvl']:.4f}) > control ({none['target_mvl']:.4f})",
        medium['target_mvl'] > none['target_mvl'],
    ))

    # 3. El control debe estar MUY por debajo (factor >= 2) del acoplado.
    ratio = strong['target_mvl'] / none['target_mvl'] if none['target_mvl'] > 0 else float('inf')
    checks.append((
        f"fuerte/control = {ratio:.1f}x (>= 2x)",
        ratio >= 2.0,
    ))

    # 4. Sin HFO no puede haber acoplamiento apreciable.
    checks.append((
        f"beta_only ({beta_only['target_mvl']:.4f}) << fuerte ({strong['target_mvl']:.4f})",
        beta_only['target_mvl'] < strong['target_mvl'] / 5.0,
    ))

    # 5. El desfase de 90° debe reflejarse en la fase preferida, sin cambiar
    #    apreciablemente la magnitud del acoplamiento.
    delta = phase90['preferred_phase_deg'] - strong['preferred_phase_deg']
    delta = (delta + 180) % 360 - 180  # normalizar a [-180, 180]
    # Verificado empíricamente: phi_pref_deg se traduce directamente en la fase
    # preferida que reporta el análisis (0° -> ~0°, 90° -> ~+90°).
    checks.append((
        f"desplazamiento de fase preferida = {delta:+.1f}° (se esperaba ~±90°)",
        abs(abs(delta) - 90.0) <= 25.0,
    ))

    all_ok = True
    for description, passed in checks:
        print(f"  [{'OK   ' if passed else 'FALLO'}] {description}")
        all_ok &= passed

    print()
    print("Valores de referencia para el banco (MVL normalizado en 22 x 305 Hz):")
    expected = {v['filename']: v.get('coupling_k', 0.9) / 2.0
                for v in VARIANTS if v.get('a_hfo', A_HFO) > 0}
    for name, m in metrics.items():
        exp = f"k/2 = {expected[name]:.3f}" if name in expected else "sin HFO"
        print(f"  {m['target_mvl']:.4f}  fase {m['preferred_phase_deg']:+7.1f}°   "
              f"{name:34} teoria: {exp}")
    print()

    if all_ok:
        print("=== Todas las comprobaciones pasaron: las señales son válidas ===")
        return 0
    print("=== Alguna comprobación falló ===")
    return 1


if __name__ == "__main__":
    sys.exit(main())
