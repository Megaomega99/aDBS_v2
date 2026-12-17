/**
 * @file main.cpp
 * @brief aDBS 2.0v — Full Dual-Core Real-Time Firmware on
 *        ESP32-S3-DevKitC-1-N32R16V (ESP-IDF v6.1).
 *
 * Core assignment:
 * - Core 1 (RT priority): ADC1 Continuous GDMA @ 50 kHz / 10x linear boxcar
 *   -> 5,000.000 Hz (T = 200.0 us) -> eFuse Curve Fitting LUT (mV) ->
 *   double-precision DF-II Transposed IIR biquads (beta + optional HFO) ->
 *   127-tap Hilbert FIR (float32, 12.60 ms delay) -> analytical envelope/phase
 *   + MVL -> hardware-timed GPIO6 stimulation trigger -> 5:1 anti-alias
 *   decimation to 1,000.000 Hz telemetry packet enqueue.
 * - Core 0 (comms & logs):
 *   - Native USB-Serial-JTAG (/dev/ttyACM0): 36-byte binary telemetry stream
 *     @ 1,000 Hz + ASCII control commands (SET_ALL, SET_CFC, SET_STIM_MODE,
 *     GET_STATUS, GET_INFO, RESET).
 *   - UART0 (/dev/ttyUSB0): Dedicated ESP-IDF console & 1 Hz real-time health
 *     and profiling telemetry (never touches the binary USB channel).
 */

#include <cinttypes>
#include <cmath>
#include <cstdio>
#include <limits>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_chip_info.h"
#include "esp_flash.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_psram.h"
#include "esp_timer.h"

#include "adc_acq.hpp"
#include "dsp_pipeline.hpp"
#include "pulse_gen.hpp"
#include "usb_protocol.hpp"

namespace {

static const char *TAG = "aDBS_v2";

static constexpr uint32_t kRawSampleHz     = 50000U;
static constexpr uint32_t kOversampleRatio = 10U;
static constexpr uint32_t kEffectiveFsHz   = kRawSampleHz / kOversampleRatio; // 5000 Hz
static constexpr uint32_t kReportWindowN   = kEffectiveFsHz;                  // 1.000 s
static constexpr float    kCpuMhz          = 240.0f;

struct PerfSnapshot {
    uint32_t window_id;
    uint32_t n_samples;
    int64_t  window_dur_us;
    float    acq_avg_us;
    float    acq_max_us;
    float    dsp_avg_us;
    float    dsp_max_us;
    float    raw_mean_mv;
    float    env_mean_mv;
    float    env_max_mv;
    uint32_t triggers_in_window;
};

struct RuntimeContext {
    // 5:1 anti-alias decimation state on rigid 1000 Hz grid
    uint32_t viz_counter      = 0;
    float    viz_raw_mv_accum = 0.0f;
    uint32_t viz_sample_index = 0;

    // 1-second UART profiling accumulators (Core 1)
    uint32_t count            = 0;
    int64_t  window_start_us  = 0;
    uint64_t acq_cycles_sum   = 0;
    uint32_t acq_cycles_max   = 0;
    uint64_t dsp_cycles_sum   = 0;
    uint32_t dsp_cycles_max   = 0;
    double   raw_mv_sum       = 0.0;
    double   env_mv_sum       = 0.0;
    float    env_mv_max       = 0.0f;
    uint32_t triggers         = 0;
    uint32_t window_id        = 0;

    // Snapshot handoff Core 1 -> Core 0
    PerfSnapshot      latest{};
    volatile uint32_t seq = 0;

    void resetWindow(int64_t now_us)
    {
        count           = 0;
        window_start_us = now_us;
        acq_cycles_sum  = 0;
        acq_cycles_max  = 0;
        dsp_cycles_sum  = 0;
        dsp_cycles_max  = 0;
        raw_mv_sum      = 0.0;
        env_mv_sum      = 0.0;
        env_mv_max      = 0.0f;
        triggers        = 0;
    }
};

// Static internal-SRAM instances (required for IRAM-safe DMA ISR callbacks)
static adbs::AdcAcq       s_adc_acq;
static adbs::DspPipeline  s_dsp;
static adbs::PulseGen     s_pulse_gen;
static adbs::UsbProtocol  s_usb_proto;
static RuntimeContext     s_rt;

/**
 * @brief Core 1 real-time DSP + trigger + 5:1 decimation callback (5,000.000 Hz).
 */
static void onEffectiveSample(const adbs::AcqSample &s, void *ctx)
{
    auto *rt = static_cast<RuntimeContext *>(ctx);
    const int64_t now_us = esp_timer_get_time();

    if (rt->window_start_us == 0) {
        rt->window_start_us = now_us - (1000000LL / kEffectiveFsHz);
    }

    // 1. Execute full real-time DSP pipeline in calibrated mV
    const adbs::DspOutput out = s_dsp.processSample(s.mv_oversampled);

    // 2. Drive hardware-timed stimulation TTL output (GPIO6)
    if (s_pulse_gen.mode() == 0U) {
        if (out.trigger_phase_pulse) {
            s_pulse_gen.triggerPhasePulse();
            ++rt->triggers;
        }
    } else {
        s_pulse_gen.updateAmplitudeGate(out.envelope_above_thr);
    }

    // 3. 5:1 linear boxcar anti-alias decimation -> 1,000.000 Hz USB stream
    // Sample index ALWAYS advances on the rigid 1,000 Hz grid even during commandMode.
    rt->viz_raw_mv_accum += s.mv_oversampled;
    if (++rt->viz_counter >= adbs::kStreamDecimation) {
        const float raw_decimated_mv = rt->viz_raw_mv_accum / static_cast<float>(adbs::kStreamDecimation);
        rt->viz_raw_mv_accum = 0.0f;
        rt->viz_counter      = 0U;

        const uint32_t pkt_idx = rt->viz_sample_index++;

        adbs::TelemetryPacketV2 pkt = {};
        pkt.sample_index  = pkt_idx;
        pkt.raw_mv        = raw_decimated_mv;
        pkt.filtered_mv   = out.filtered_delayed_mv;
        pkt.envelope_mv   = out.envelope_mv;
        pkt.phase_rad     = out.phase_rad;
        pkt.pulse_flag    = s_pulse_gen.isPinHigh() ? 1U : 0U;
        pkt.hfo_env_mv    = out.hfo_envelope_mv;
        pkt.mvl_mv        = out.mvl_mv;
        pkt.mvl_phase_rad = out.mvl_phase_rad;

        s_usb_proto.enqueuePacket(pkt);
    }

    // 4. Accumulate 1-second profiling stats (published to Core 0 UART log)
    ++rt->count;
    rt->acq_cycles_sum += s.acq_cycles;
    if (s.acq_cycles > rt->acq_cycles_max) rt->acq_cycles_max = s.acq_cycles;
    rt->dsp_cycles_sum += out.dsp_cycles;
    if (out.dsp_cycles > rt->dsp_cycles_max) rt->dsp_cycles_max = out.dsp_cycles;
    rt->raw_mv_sum += static_cast<double>(s.mv_oversampled);
    rt->env_mv_sum += static_cast<double>(out.envelope_mv);
    if (out.envelope_mv > rt->env_mv_max) rt->env_mv_max = out.envelope_mv;

    if (rt->count >= kReportWindowN) {
        PerfSnapshot snap = {};
        snap.window_id          = ++rt->window_id;
        snap.n_samples          = rt->count;
        snap.window_dur_us      = now_us - rt->window_start_us;
        snap.acq_avg_us         = (static_cast<float>(rt->acq_cycles_sum) / static_cast<float>(rt->count)) / kCpuMhz;
        snap.acq_max_us         = static_cast<float>(rt->acq_cycles_max) / kCpuMhz;
        snap.dsp_avg_us         = (static_cast<float>(rt->dsp_cycles_sum) / static_cast<float>(rt->count)) / kCpuMhz;
        snap.dsp_max_us         = static_cast<float>(rt->dsp_cycles_max) / kCpuMhz;
        snap.raw_mean_mv        = static_cast<float>(rt->raw_mv_sum / static_cast<double>(rt->count));
        snap.env_mean_mv        = static_cast<float>(rt->env_mv_sum / static_cast<double>(rt->count));
        snap.env_max_mv         = rt->env_mv_max;
        snap.triggers_in_window = rt->triggers;

        rt->latest = snap;
        __sync_synchronize();
        rt->seq = rt->seq + 1U;

        rt->resetWindow(now_us);
    }
}

static void logBanner()
{
    esp_chip_info_t chip_info;
    esp_chip_info(&chip_info);
    uint32_t flash_bytes = 0;
    esp_flash_get_size(nullptr, &flash_bytes);

    ESP_LOGI(TAG, "============================================================");
    ESP_LOGI(TAG, "aDBS 2.0v — ESP32-S3-DevKitC-1-N32R16V (Dual-Core RT)");
    ESP_LOGI(TAG, "CPU: %d cores @ 240 MHz (rev v%d.%d) | Flash: %" PRIu32 " MB | PSRAM: %u MB | Free SRAM: %u KB",
             chip_info.cores, chip_info.revision / 100, chip_info.revision % 100,
             flash_bytes / (1024U * 1024U),
             static_cast<unsigned>((esp_psram_is_initialized() ? esp_psram_get_size() : 0) / (1024U * 1024U)),
             static_cast<unsigned>(heap_caps_get_free_size(MALLOC_CAP_INTERNAL) / 1024U));
    ESP_LOGI(TAG, "Core 1: ADC1_CH3(GPIO4) DMA 50 kHz/10x -> 5000 Hz | Biquad f64 + Hilbert %lu taps f32 | TTL GPIO6",
             static_cast<unsigned long>(adbs::kHilbertTaps));
    ESP_LOGI(TAG, "Core 0: UART0 (/dev/ttyUSB0) logs | Native USB (/dev/ttyACM0) 36 B @ 1000 Hz + ASCII cmds");
    ESP_LOGI(TAG, "============================================================");
}

} // namespace

extern "C" void app_main(void)
{
    logBanner();

    // 1. Hardware-timed stimulation TTL output (GPIO6)
    ESP_ERROR_CHECK(s_pulse_gen.init(adbs::kStimOutputGpio));

    // 2. Native USB-Serial-JTAG protocol task pinned to Core 0
    ESP_ERROR_CHECK(s_usb_proto.init(&s_dsp, &s_pulse_gen));
    ESP_ERROR_CHECK(s_usb_proto.start());

    // 3. ADC1 Continuous GDMA acquisition + Core 1 RT DSP loop
    adbs::AdcAcqConfig acq_cfg = {};
    acq_cfg.channel          = ADC_CHANNEL_3;    // GPIO4
    acq_cfg.atten            = ADC_ATTEN_DB_6;   // 0-1600 mV linear (+/-10 mV calibrated)
    acq_cfg.raw_sample_hz    = kRawSampleHz;     // 50,000 Hz (interval = 50 exact)
    acq_cfg.oversample_ratio = kOversampleRatio; // 10x -> 5,000.000 Hz
    acq_cfg.pool_frames      = 32U;
    acq_cfg.rt_task_core     = 1;
    acq_cfg.rt_task_priority = configMAX_PRIORITIES - 2;
    acq_cfg.rt_task_stack_b  = 6144U;            // Generous stack for Core 1 RT DSP

    ESP_ERROR_CHECK(s_adc_acq.init(acq_cfg, &onEffectiveSample, &s_rt));
    ESP_ERROR_CHECK(s_adc_acq.start());

    const adbs::DspStatus init_st = s_dsp.getStatus();
    ESP_LOGI(TAG, "DSP defaults: fc=%.1f Hz | hilbert_gain=%.4f | thr=%.1f mV | refr=%u | mode=%u",
             init_st.center_freq_hz, init_st.hilbert_gain, init_st.mag_threshold_mv,
             static_cast<unsigned>(init_st.refractory_samples), static_cast<unsigned>(init_st.stim_mode));

    // Core 0 diagnostic reporter on UART0 (/dev/ttyUSB0) — never touches USB data channel
    uint32_t last_seq = 0;
    while (true) {
        const uint32_t cur_seq = s_rt.seq;
        if (cur_seq != last_seq) {
            __sync_synchronize();
            const PerfSnapshot snap = s_rt.latest;
            last_seq = cur_seq;

            const adbs::AdcAcqDiagnostics adc_d = s_adc_acq.getDiagnostics();
            const adbs::UsbProtocolStats  usb_s = s_usb_proto.getStats();
            const adbs::DspStatus         st    = s_dsp.getStatus();
            const adbs::EstimatorStatus   est   = s_dsp.getEstimatorStatus();
            const double eff_fs = (snap.window_dur_us > 0)
                ? (static_cast<double>(snap.n_samples) * 1e6 / static_cast<double>(snap.window_dur_us))
                : 0.0;
            const float total_avg_us = snap.acq_avg_us + snap.dsp_avg_us;
            const float cpu_pct = (total_avg_us / 200.0f) * 100.0f;

            // Publish latest 1-second perf snapshot for USB GET_PERF queries
            adbs::PerfTelemetry perf = {};
            perf.window_id      = snap.window_id;
            perf.eff_fs_hz      = static_cast<float>(eff_fs);
            perf.acq_avg_us     = snap.acq_avg_us;
            perf.acq_max_us     = snap.acq_max_us;
            perf.dsp_avg_us     = snap.dsp_avg_us;
            perf.dsp_max_us     = snap.dsp_max_us;
            perf.pool_overflows = adc_d.pool_overflow_count;
            s_usb_proto.updatePerfTelemetry(perf);

            ESP_LOGI(TAG,
                     "[W%" PRIu32 "] est=%s | fs=%.2f Hz | acq=%.2f/%.2f us | dsp=%.2f/%.2f us (%.1f%% of 200us) | "
                     "raw=%.1f mV env=%.1f/%.1f mV ci95=%.1fdeg | trig=%" PRIu32 " cfc=%d | "
                     "usb=%s tx=%" PRIu32 " drop=%" PRIu32 " cmd=%" PRIu32 " | ovf=%" PRIu32,
                     snap.window_id, adbs::estimatorName(est.type), eff_fs,
                     snap.acq_avg_us, snap.acq_max_us,
                     snap.dsp_avg_us, snap.dsp_max_us, cpu_pct,
                     snap.raw_mean_mv, snap.env_mean_mv, snap.env_max_mv, est.last_ci95_deg,
                     snap.triggers_in_window, st.cfc_enabled ? 1 : 0,
                     usb_s.usb_connected ? "ON" : "OFF",
                     usb_s.packets_sent, usb_s.packets_dropped, usb_s.commands_processed,
                     adc_d.pool_overflow_count);
        }
        vTaskDelay(pdMS_TO_TICKS(50));
    }
}
