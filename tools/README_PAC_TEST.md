# Protocolo de validación PAC con Analog Discovery 3

Señales sintéticas con acoplamiento fase-amplitud conocido para verificar de
punta a punta la cadena: AWG → ADC del DUE → filtros/Hilbert → MVL → interfaz.

Generar (o regenerar) los ficheros:

```bash
cd aDBS/tools
python3 generate_pac_test_signal.py
```

## 0. Seguridad eléctrica — leer antes de conectar

El AWG del AD3 entrega **±5 V bipolar** y arranca con **offset 0 V**. La entrada
A0 del Arduino DUE admite **sólo 0–3.3 V**; tensión negativa la daña.

1. Pon una **resistencia de 1 kΩ en serie** entre W1 y A0. Limita la corriente de
   falta a ~1–2 mA, que los diodos de protección del SAM3X absorben sin problema.
   A 305 Hz no introduce error apreciable.
2. Configura **Offset = 1.65 V** y **Amplitude = 1 V** *antes* de pulsar Run.
3. Verifica primero con el **osciloscopio del propio AD3** (Scope Ch1 en paralelo)
   que la señal está entre ~0.9 V y ~2.7 V. Sólo entonces conecta A0.
4. Masa del AD3 (GND, cable negro) al GND del Arduino. **Imprescindible.**

Con Amplitude = 1 V el margen es amplio (0.93–2.63 V). Si quieres más rango
dinámico puedes subir a **Amplitude = 1.5 V** (0.57–3.12 V), pero ya no queda
holgura para errores de offset.

## 1. Importar en WaveForms

Los ficheros traen **16384 muestras**, para que el mapeo al buffer del AWG sea
1:1. Comprueba el rótulo que aparece sobre el gráfico del diálogo de importación:
**"Buffer size is N samples"**. Si tu N no es 16384, regenera con ese valor:

```bash
python3 generate_pac_test_signal.py --samples <N>
```

No dejes que WaveForms tenga que ajustar el tamaño: no está documentado si
remuestrea o trunca, y truncar rompería el número entero de ciclos (y con él la
continuidad del bucle).

**Wavegen → Channel 1 → Type: `Custom` → Import → Browse**

En el diálogo *Import Custom*:

| Campo | Valor | Por qué |
|---|---|---|
| Column | `Column 1` | el fichero tiene una sola columna |
| First | `0` | empezar desde la primera muestra |
| Count | `16384` | se rellena solo con la longitud del fichero |
| **Sample rate** | **`16.384 kHz`** | **el campo clave**: le dice a WaveForms a qué frecuencia se muestreó el fichero |
| Frequency | debe pasar a **`1 Hz`** | se calcula solo: 16384 muestras ÷ 16.384 kHz = 1 s |
| Offset / Amplitude | déjalos como salgan | describen lo detectado en el fichero; sólo sirven para normalizar a ±100 % |

**El único valor que tienes que tocar es `Sample rate`.** Por defecto viene a
1 kHz, lo que hace que WaveForms crea que tu fichero dura 16.384 s y ponga
Frequency en ~61 mHz. Corrigiendo Sample rate, Frequency salta solo a 1 Hz.

Verifica que `Frequency` lee **1 Hz** antes de dar OK. Es el invariante.

Los `Offset`/`Amplitude` de *este* diálogo no son la salida real: normalizan los
datos a ±100 %. El nivel de salida lo fijan los mandos del panel Wavegen, ya
fuera del diálogo:

| Panel Wavegen | Valor |
|---|---|
| Frequency | **1 Hz** |
| Amplitude | **1 V** |
| Offset | **1.65 V** |

## 2. Configuración de la interfaz aDBS

**Pestaña Filtro IIR:**
- Frec. Central = **22 Hz**, Ancho de Banda = **10 Hz** → Calcular Coeficientes

**Pestaña Detección & Stream:**
- Umbral Magnitud = **200 mV** (la envolvente beta será ~673 mV)
- Umbral Fase = 10°, Fase Objetivo = 0°, Retraso = 1
- → **Enviar a Arduino**

**Pestaña Beta–HFO:**
- Centro HFO = **300 Hz**, Ancho Banda HFO = **200 Hz** (banda 200–400 Hz)
- Ventana MVL = **1.0 s** → **Aplicar CFC** (con el toggle activado)

## 3. Las señales

Todas: beta **22 Hz** + HFO **305 Hz**, 1 s, 16384 muestras.

La relación 305/22 = 13.86 **no es armónica**, así que un pico de PAC no puede
explicarse por armónicos del beta — el artefacto clásico de estos análisis.

| Fichero | Qué es | Qué esperar |
|---|---|---|
| `beta_only_22hz.csv` | Sólo beta, sin HFO | Detección y pulsos OK. MVL ≈ 0 |
| `pac_none_22x305.csv` | **Control negativo**: beta + HFO sin modular | MVL bajo, comodulograma plano |
| `pac_medium_22x305.csv` | Acoplamiento medio (k = 0.4) | MVL intermedio |
| `pac_strong_22x305.csv` | Acoplamiento fuerte (k = 0.9) | MVL alto, pico en 21.5 × 305 Hz, fase ≈ 0° |
| `pac_strong_phase90_22x305.csv` | Igual pero desplazado 90° | Mismo MVL, fase preferida ≈ ±90° |

## 4. Orden de la prueba

Hazlo en este orden — cada paso valida una capa antes de pasar a la siguiente.

**Paso 1 — `beta_only_22hz.csv`: la cadena básica**
- La gráfica *Señal Original* debe mostrar una senoide limpia de 22 Hz centrada en 1.65 V
- *Señal Filtrada* con amplitud similar (22 Hz está en la banda de paso)
- *Envolvente* estable en ~673 mV, muy por encima del umbral
- *Fase* barriendo −180…+180 linealmente
- **PSD Welch: un único pico en 22 Hz**
- Rombos rojos de pulso, uno por ciclo de beta
- Si la envolvente oscila mucho en vez de ser plana, la ganancia del Hilbert no
  se está aplicando bien

**Paso 2 — modo Amplitud**
- Activa *Estimulación por Amplitud*: los pulsos deben pasar a un tren continuo
  mientras la envolvente supere el umbral. Esto es el fix que hay que confirmar
- Sube el umbral por encima de 673 mV: el tren debe **parar**. Bájalo: debe volver

**Paso 3 — `pac_none_22x305.csv`: control negativo (no te lo saltes)**
- PSD: **dos** picos, 22 Hz y 305 Hz
- *Amplitud HFO por Fase Beta*: histograma **plano**
- *MVL — Plano Complejo*: nube dispersa, vector medio **corto**
- Pulsa **Calcular PAC**: comodulograma sin pico destacado
- **Apunta el valor de MVL.** Es tu línea base; sin él, cualquier número del
  paso 4 no significa nada

**Paso 4 — `pac_strong_22x305.csv`: acoplamiento**
- PSD: 22 Hz, 305 Hz y bandas laterales en **283 y 327 Hz** (305 ± 22).
  Esas bandas laterales *son* la firma espectral del acoplamiento
- *Amplitud HFO por Fase Beta*: histograma con **joroba clara** cerca de 0°
- *MVL — Plano Complejo*: vector medio **largo**, elipse alineada
- **Calcular PAC** → pico en **21.5 Hz × 305 Hz**
- MVL debe ser **≥ 2× el del paso 3**. Ese contraste es el resultado

**Paso 5 — `pac_medium_22x305.csv`: gradación**
- MVL entre el control y el fuerte. Confirma que la métrica escala con la
  profundidad de modulación y no es un detector binario

**Paso 6 — `pac_strong_phase90_22x305.csv`: fase preferida**
- MVL similar al paso 4, pero la *Fase preferida* desplazada ~90°
- El histograma debe correrse el mismo ángulo

## 5. Valores de referencia

Del simulador (misma cadena: 16384 Hz → ADC 2024 Hz → promedio 2 + decimado 2:1
→ 1012 Hz → `compute_pac_matrix`), celda 21.5 × 300 Hz, **MVL normalizado**:

| Fichero | MVL norm. | Teoría (k/2) | Fase preferida |
|---|---|---|---|
| `pac_strong_22x305.csv` | **0.4393** | 0.450 | −0.4° |
| `pac_medium_22x305.csv` | **0.1948** | 0.200 | −0.7° |
| `pac_none_22x305.csv` | **0.0040** | 0.000 | (sin sentido) |
| `pac_strong_phase90_22x305.csv` | **0.4361** | 0.450 | +90.3° |
| `beta_only_22hz.csv` | **0.0286** | sin HFO | (sin sentido) |

Contraste fuerte/control: **111×**. Suelo de ruido: **0.025**.

El MVL normalizado (`MVL / amplitud HFO media`) es adimensional y vale **k/2**
para una envolvente modulada con profundidad k. Por eso la columna "Teoría"
puede compararse directamente: el error es del 2–3 %.

**Estos sí deberían reproducirse en el banco**, a diferencia del MVL crudo en mV
que depende de la ganancia del montaje. Si obtienes 0.44 en `pac_strong` y 0.004
en `pac_none`, el sistema mide correctamente la profundidad de modulación.

Tres avisos:

- **El MVL crudo (mV) NO va a coincidir.** Depende de la amplitud real tras el
  AWG y de la ganancia del ADC. Para eso está el normalizado.
- **El MVL del streaming y el del comodulograma son estimadores distintos.**
  El firmware usa una banda HFO de 200 Hz de ancho; el comodulograma, 80 Hz.
  El firmware captura más energía de banda, así que su MVL crudo será mayor.
  Los normalizados sí son comparables entre sí.
- **En bandas sin señal el máximo puede irse a cualquier sitio.** Con el buffer
  en bucle, hasta el ruido es periódico (se repite idéntico cada segundo) y
  puede correlacionar espuriamente con la fase beta. Por eso el protocolo compara
  siempre **la misma celda** entre variantes, no el argmax.

## 5b. Dos criterios de banda que el proyecto no cumplía

Validar con esta señal destapó dos errores metodológicos en los valores por
defecto del comodulograma, ambos corregidos (Aru et al. 2015):

**1. `amp_bandwidth` era demasiado estrecho (40 Hz).**
La modulación crea bandas laterales en `f_HFO ± f_beta` = 283 y 327 Hz. Con una
banda de amplitud de 40 Hz centrada en 304.5 (cubre 285–325) **ambas quedaban
fuera**, y un acoplamiento real de k/2 = 0.45 se medía como **0.14**: un factor 3
de subestimación. El criterio es `amp_bandwidth ≥ 2 × phase_freq_max`.
Nuevo valor: **80 Hz**.

**2. Las bandas de amplitud y fase se solapaban.**
Con `amp_freq_min = 50` y 80 Hz de ancho, la banda más baja cubre **10–90 Hz**,
que incluye la banda de fase beta (13–30 Hz). La señal se acopla consigo misma y
aparece un pico espurio **incluso sin ningún acoplamiento**. El criterio es
`amp_freq_min − amp_bandwidth/2 > phase_freq_max`.
Nuevo valor: **amp_freq_min = 100 Hz** (banda más baja 60–140 Hz).

Configuración por defecto resultante: fase **13–30 Hz** en 9 bandas de 4 Hz,
amplitud **100–400 Hz** en 10 bandas de 80 Hz. `/api/compute-pac` ahora rechaza
con 422 cualquier combinación que viole estos criterios.

## 6. Si algo no cuadra

| Síntoma | Causa probable |
|---|---|
| PSD con picos que no pediste | El fichero no tiene el mismo número de muestras que el buffer del AWG |
| Señal recortada por arriba/abajo | Amplitude + Offset se sale de 0–3.3 V |
| Envolvente muy oscilante | `hilbert_gain` mal aplicada, o fc del filtro ≠ 22 Hz |
| Panel "MVL evolución temporal" vacío o comprimido a la derecha | Versión anterior: se insertaba un punto por paquete (1012 Hz) y el tope de Plotly guardaba sólo 4 s |
| MVL en cientos en vez de 0–1 | Versión anterior: el firmware manda cuentas ADC y no se convertían a mV |
| MVL alto también en el control | Aliasing, o acoplamiento espurio por recorte de la señal |
| Todo plano, sin señal | Falta la masa común AD3 ↔ Arduino |
| Glitch periódico en la señal | `Sample rate` mal puesto en el import → `Frequency` ≠ 1 Hz |
| Beta a una frecuencia rara (no 22 Hz) | Lo mismo: `Frequency` del panel Wavegen debe ser exactamente 1 Hz |
