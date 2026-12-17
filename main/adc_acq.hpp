/**
 * @file adc_acq.hpp
 * @brief Real-time ADC1 Continuous (GDMA) acquisition module with eFuse
 *        Curve Fitting LUT calibration and hardware-timed linear oversampling.
 *
 * Target: ESP32-S3-DevKitC-1-N32R16V (ESP-IDF v6.1)
 * Hardware constraints (per ESP32-S3 Datasheet v2.2 & SoC Errata [ADC-183]):
 * - Exclusively uses ADC1 (ADC2 DMA is unsupported on ESP32-S3 rev v0.0-v0.2).
 * - Digital controller clock = APB (80 MHz) / 16 = 5 MHz.
 * - Trigger frequency = 2,500,000 / interval (interval in [30, 4095]).
 * - With raw_sample_freq_hz = 50,000 Hz (interval = 50 exact) and
 *   oversample_factor = 10, effective output rate = 5,000.000 Hz (T = 200.0 us)
 *   with 0.0000% clock divider error and linear boxcar group delay = 90.0 us.
 */

#pragma once

#include <cstdint>
#include "esp_err.h"
#include "esp_adc/adc_continuous.h"
#include "esp_adc/adc_cali.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace adbs {

/// Calibration LUT size for 12-bit SAR ADC (codes 0..4095)
static constexpr uint32_t kAdcCodeCount = 4096U;

/**
 * @brief Configuration for the native ESP32-S3 ADC1 DMA acquisition source.
 */
struct AdcAcqConfig {
    adc_channel_t channel          = ADC_CHANNEL_3;   ///< GPIO4 on ESP32-S3-WROOM-2
    adc_atten_t   atten            = ADC_ATTEN_DB_6;  ///< 0-1600 mV effective (+/-10 mV calibrated)
    uint32_t      raw_sample_hz    = 50000U;          ///< Hardware DMA trigger rate (interval = 50)
    uint32_t      oversample_ratio = 10U;             ///< Linear boxcar factor M -> 5000.000 Hz
    uint32_t      pool_frames      = 32U;             ///< Internal DMA ringbuffer depth in frames
    int           rt_task_core     = 1;               ///< Pin real-time consumer to Core 1
    UBaseType_t   rt_task_priority = configMAX_PRIORITIES - 2; ///< High RT priority
    uint32_t      rt_task_stack_b  = 4096U;           ///< Stack size in bytes
};

/**
 * @brief One effective calibrated sample delivered to the DSP pipeline at fs_eff.
 *
 * Designed as a hardware-agnostic payload so an external SPI ADC driver can
 * later feed the exact same DSP consumer interface without modifying DSP code.
 */
struct AcqSample {
    float    mv_oversampled;  ///< Calibrated linear average of M samples (mV)
    float    mv_single;       ///< First calibrated sample of the frame (M=1x reference, mV)
    uint16_t raw_oversampled; ///< Rounded mean raw 12-bit ADC code (0..4095)
    uint16_t raw_single;      ///< First raw 12-bit ADC code of the frame (0..4095)
    uint32_t sample_index;    ///< Monotonic effective sample counter (at 5000 Hz)
    int64_t  isr_time_us;     ///< Timestamp from DMA EOF ISR (esp_timer_get_time)
    uint32_t acq_cycles;      ///< CPU cycles spent parsing + LUT + averaging this frame
};

/**
 * @brief Diagnostic counters maintained atomically by AdcAcq.
 */
struct AdcAcqDiagnostics {
    uint32_t dma_isr_count;       ///< Total DMA EOF interrupts received
    uint32_t pool_overflow_count; ///< Number of DMA ringbuffer overflows (must remain 0)
    uint32_t invalid_sample_count;///< Samples with unexpected unit/channel or >4095
    uint32_t frames_processed;    ///< Total effective samples delivered to consumer
    bool     cali_efuse_active;   ///< True if eFuse Curve Fitting calibration succeeded
    float    lut_min_mv;          ///< LUT[0] in mV (sanity verification)
    float    lut_max_mv;          ///< LUT[4095] in mV (sanity verification)
};

/// Callback invoked from the high-priority Core 1 RT task on every effective sample.
using SampleConsumerFn = void (*)(const AcqSample &sample, void *user_ctx);

/**
 * @brief Native ESP32-S3 ADC1 Continuous Mode + GDMA acquisition engine.
 *
 * Must reside in internal SRAM (static or MALLOC_CAP_INTERNAL) when
 * CONFIG_ADC_CONTINUOUS_ISR_IRAM_SAFE is enabled.
 */
class AdcAcq {
public:
    AdcAcq() = default;
    ~AdcAcq();

    AdcAcq(const AdcAcq &) = delete;
    AdcAcq &operator=(const AdcAcq &) = delete;

    /**
     * @brief Initialize ADC1 continuous driver, build the 4096-entry eFuse
     *        Curve Fitting calibration LUT, and register IRAM-safe callbacks.
     */
    esp_err_t init(const AdcAcqConfig &cfg, SampleConsumerFn consumer, void *user_ctx);

    /**
     * @brief Spawn the Core 1 RT consumer task and start hardware GDMA capture.
     */
    esp_err_t start();

    /**
     * @brief Stop hardware GDMA capture and terminate the Core 1 RT task.
     */
    esp_err_t stop();

    /**
     * @brief Release all driver handles and calibration resources.
     */
    void deinit();

    /**
     * @brief Return a snapshot of current diagnostic counters and LUT bounds.
     */
    AdcAcqDiagnostics getDiagnostics() const;

    const AdcAcqConfig &config() const { return cfg_; }

private:
    static bool IRAM_ATTR onConvDoneIsr(adc_continuous_handle_t handle,
                                        const adc_continuous_evt_data_t *edata,
                                        void *user_data);
    static bool IRAM_ATTR onPoolOvfIsr(adc_continuous_handle_t handle,
                                       const adc_continuous_evt_data_t *edata,
                                       void *user_data);

    static void rtTaskEntry(void *arg);
    void rtTaskLoop();
    esp_err_t buildCalibrationLut();

    AdcAcqConfig cfg_{};
    SampleConsumerFn consumer_ = nullptr;
    void *user_ctx_ = nullptr;

    adc_continuous_handle_t adc_handle_ = nullptr;
    adc_cali_handle_t cali_handle_ = nullptr;
    TaskHandle_t rt_task_handle_ = nullptr;

    bool initialized_ = false;
    volatile bool running_ = false;
    bool cali_efuse_active_ = false;

    // 16 KB calibration LUT in internal SRAM (code 0..4095 -> calibrated mV)
    float cali_lut_mv_[kAdcCodeCount]{};

    // ISR-shared counters (located in internal SRAM alongside the instance)
    volatile uint32_t dma_isr_count_ = 0;
    volatile uint32_t pool_ovf_count_ = 0;
    volatile int64_t  last_isr_time_us_ = 0;

    // Task-owned counters
    volatile uint32_t invalid_sample_count_ = 0;
    volatile uint32_t frames_processed_ = 0;

    // Frame sizing derived from oversample_ratio
    uint32_t frame_bytes_ = 0;
};

} // namespace adbs
