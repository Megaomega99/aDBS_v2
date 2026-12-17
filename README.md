# aDBS 2.0v — ESP32-S3-DevKitC-1-N32R16V

Dual-core real-time adaptive Deep Brain Stimulation (aDBS) platform built on **ESP-IDF v6.1** for **ESP32-S3-DevKitC-1-N32R16V** (`ESP32-S3-WROOM-2-N32R16V`), migrating and upgrading the legacy Arduino DUE (`aDBS_v1`) architecture.

## Hardware Specifications

- **MCU:** ESP32-S3 (Dual-core Xtensa 32-bit LX7 @ **240 MHz**, hardware float32 FPU, PIE 128-bit SIMD)
- **Memory:** **32 MB** Octal SPI Flash (`opi_dtr` @ 80 MHz, 1.8 V) · **16 MB** Octal SPI PSRAM (@ 80 MHz, 1.8 V) · 512 KB internal SRAM
- **Analog Input:** **`GPIO4` (`ADC1_CH3`)**, 12-bit SAR ADC in **Continuous Mode + GDMA** (ADC2 DMA is unused per Espressif Errata `[ADC-183]`), calibrated end-to-end in **mV** via factory eFuse **Curve Fitting** LUT (`ADC_ATTEN_DB_6`: 0–1600 mV linear, ±10 mV; place a 100 nF ceramic bypass capacitor to GND)
- **Stimulation Trigger Output:** **`GPIO6`** (hardware `esp_timer` timed TTL: Mode 0 = 10 ms pulse; Mode 1 = 130 Hz · 3 ms train)
- **Reserved Pins:** **`GPIO 33–37`** (Octal Flash/PSRAM), **`GPIO 47–48`** (1.8 V domain on WROOM-2-N32R16V), strapping pins (`GPIO 0, 3, 45, 46`)

## System Parameters (`aDBS 2.0v`)

| Parameter | Value | Source |
| :--- | :--- | :--- |
| Hardware ADC DMA rate | **50 000 Hz** (`interval = 50`, `APB / 16`) | `adc_acq.hpp` |
| Oversampling (linear boxcar) | **10×** (group delay `90.0 µs`) | `adc_acq.hpp` |
| Effective DSP sample rate | **5000 Hz** (`200.0 µs`/sample, Core 1) | `dsp_pipeline.hpp`, `config.py` |
| Stream decimation & rate | **5:1** anti-alias boxcar → **1000 Hz** (Nyquist **500 Hz**) | `dsp_pipeline.hpp`, `config.py` |
| IIR bandpass biquad | **Double-precision (`float64`)** DF-II Transposed (beta + HFO) | `dsp_pipeline.hpp` |
| Hilbert FIR transformer | **127 taps** (`Type-III`, stride 2 → 64 MACs, delay **63 samples = 12.60 ms**) | `dsp_pipeline.hpp`, `config.py` |
| Refractory period | `0.5 × periodo` (`0.5 × fs / fc`) | `dsp_pipeline.hpp` |
| Amplitude stimulation train | **130 Hz** (`7692 µs`), **3 ms** TTL width on `GPIO6` | `pulse_gen.hpp`, `config.py` |
| Binary telemetry packet (v2) | **36 bytes** (34 bytes payload, IEEE-754 `float32` calibrated **mV**, XOR CRC) | `usb_protocol.hpp`, `config.py` |

## Dual USB-C Port Architecture

- **`UART` port (`/dev/ttyUSB0`, CP2102N):** Firmware flashing (`idf.py -p /dev/ttyUSB0 flash monitor`) and ESP-IDF console / 1 Hz performance logs (`CONFIG_ESP_CONSOLE_UART_DEFAULT=y`, `CONFIG_ESP_CONSOLE_SECONDARY_NONE=y`).
- **`USB` native port (`/dev/ttyACM0`, USB-Serial-JTAG 12 Mbps):** Dedicated exclusively to the **1000 Hz** 36-byte binary telemetry stream and ASCII control commands (`SET_ALL`, `SET_CFC`, `SET_STIM_MODE`, `SET_ESTIMATOR`, `GET_ESTIMATOR`, `SET_OSCILLTRACK`, `SET_SSPE`, `SET_ECHT`, `GET_STATUS`, `GET_INFO`, `GET_PERF`, `RESET`) for `python_interface/web_server.py`.

## Pluggable Real-Time Phase Estimators (`SET_ESTIMATOR`)

All four causal phase/envelope estimators run on **Core 1** and can be switched at runtime without reflashing (from the Web UI selector or `POST /api/estimator`):

| ID | Name | Algorithm / Reference | Group Delay | Key Notes |
| :---: | :--- | :--- | :---: | :--- |
| `0` | `HILBERT127` | Double RBJ biquad + 127-tap Type-III Hilbert FIR (default) | `12.60 ms` | Exact linear-phase quadrature (64 MACs) |
| `1` | `OSCILLTRACK` | Recursive complex LMS oscillator + DC tracker (McNamara et al., *Cell Rep.* 2022) | `0 ms` | Runs natively at 5000 Hz; tune via `SET_OSCILLTRACK` |
| `2` | `SSPE` | Multi-oscillator steady-state Kalman LTI bank + closed-form 95% CI (Wodeyar et al., *eLife* 2021) | `0 ms` | 1–3 coupled 2D oscillators @ 1000 Hz + 5 kHz phase propagation; EM + DARE calibration via `POST /api/sspe/calibrate` → `SET_SSPE` |
| `3` | `ECHT` | Endpoint-Corrected Hilbert Transform (Schreglmann et al., *Nat. Commun.* 2021) | `0 ms` | Exact 128-tap complex FIR reduction @ 500 Hz (identical to `FFT → Butter2 → IFFT[-1]` to ~1e-15) + 5 kHz phase propagation; tune via `SET_ECHT` |

## Build, Flash & Run

```bash
# 1. Build & flash firmware (UART port)
source /home/emmanuel/.espressif/tools/activate_idf_v6.1.sh
cd "/home/emmanuel/Documents/aDBS 2.0v"
idf.py build
idf.py -p /dev/ttyUSB0 flash monitor

# 2. Run backend & web UI (connect to /dev/ttyACM0 in the browser UI)
python3 python_interface/web_server.py

# 3. Run automated verification suite
pytest
```

## References & Related Repositories

- **Legacy Arduino Due Platform (`aDBS v1`):** [Megaomega99/aDBS_v1](https://github.com/Megaomega99/aDBS_v1)
- **Official Espressif Datasheets:**
  - [ESP32-S3 Series Datasheet (v2.2)](https://www.espressif.com/sites/default/files/documentation/esp32-s3_datasheet_en.pdf)
  - [ESP32-S3-WROOM-2 Datasheet (v1.7)](https://www.espressif.com/sites/default/files/documentation/esp32-s3-wroom-2_datasheet_en.pdf)
