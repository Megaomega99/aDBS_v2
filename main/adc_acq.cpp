/**
 * @file adc_acq.cpp
 * @brief Implementation of ESP32-S3 ADC1 Continuous (GDMA) acquisition engine
 *        with eFuse Curve Fitting LUT and linear boxcar oversampling.
 */

#include "adc_acq.hpp"

#include <cstring>
#include "esp_adc/adc_cali_scheme.h"
#include "esp_cpu.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "soc/soc_caps.h"

namespace adbs {

namespace {
static const char *TAG = "adc_acq";
static constexpr uint32_t kMaxFrameBytes = 256U; // Up to 64 raw conversions/frame
} // namespace

AdcAcq::~AdcAcq()
{
    deinit();
}

esp_err_t AdcAcq::buildCalibrationLut()
{
    adc_cali_curve_fitting_config_t cali_cfg = {};
    cali_cfg.unit_id  = ADC_UNIT_1;
    cali_cfg.chan     = cfg_.channel;
    cali_cfg.atten    = cfg_.atten;
    cali_cfg.bitwidth = ADC_BITWIDTH_12;

    esp_err_t err = adc_cali_create_scheme_curve_fitting(&cali_cfg, &cali_handle_);
    if (err == ESP_OK) {
        cali_efuse_active_ = true;
        for (uint32_t code = 0; code < kAdcCodeCount; ++code) {
            int mv = 0;
            esp_err_t conv_err = adc_cali_raw_to_voltage(cali_handle_, static_cast<int>(code), &mv);
            if (conv_err != ESP_OK) {
                ESP_LOGE(TAG, "Calibration LUT conversion failed at code=%" PRIu32 " (err=0x%x)", code, conv_err);
                return conv_err;
            }
            cali_lut_mv_[code] = static_cast<float>(mv);
        }
        ESP_LOGI(TAG, "Curve Fitting eFuse LUT ready: LUT[0]=%.1f mV, LUT[2048]=%.1f mV, LUT[4095]=%.1f mV",
                 cali_lut_mv_[0], cali_lut_mv_[2048], cali_lut_mv_[4095]);
        return ESP_OK;
    }

    // Fallback linear mapping if eFuse bits are absent (should not occur on genuine Espressif modules)
    cali_efuse_active_ = false;
    cali_handle_ = nullptr;
    float full_scale_mv = 1600.0f;
    switch (cfg_.atten) {
        case ADC_ATTEN_DB_0:   full_scale_mv = 850.0f;  break;
        case ADC_ATTEN_DB_2_5: full_scale_mv = 1100.0f; break;
        case ADC_ATTEN_DB_6:   full_scale_mv = 1600.0f; break;
        case ADC_ATTEN_DB_12:  full_scale_mv = 2900.0f; break;
        default:               full_scale_mv = 1600.0f; break;
    }
    ESP_LOGW(TAG, "eFuse Curve Fitting unavailable (err=0x%x); using uncalibrated linear fallback (0..%.0f mV)",
             err, full_scale_mv);
    const float scale = full_scale_mv / 4095.0f;
    for (uint32_t code = 0; code < kAdcCodeCount; ++code) {
        cali_lut_mv_[code] = static_cast<float>(code) * scale;
    }
    return ESP_OK;
}

esp_err_t AdcAcq::init(const AdcAcqConfig &cfg, SampleConsumerFn consumer, void *user_ctx)
{
    if (initialized_) {
        return ESP_ERR_INVALID_STATE;
    }
    if (!consumer || cfg.oversample_ratio == 0U || cfg.pool_frames < 4U) {
        return ESP_ERR_INVALID_ARG;
    }
    if (cfg.raw_sample_hz < SOC_ADC_SAMPLE_FREQ_THRES_LOW ||
        cfg.raw_sample_hz > SOC_ADC_SAMPLE_FREQ_THRES_HIGH) {
        ESP_LOGE(TAG, "raw_sample_hz=%" PRIu32 " out of ESP32-S3 range [%d, %d]",
                 cfg.raw_sample_hz, SOC_ADC_SAMPLE_FREQ_THRES_LOW, SOC_ADC_SAMPLE_FREQ_THRES_HIGH);
        return ESP_ERR_INVALID_ARG;
    }

    const uint32_t frame_bytes = cfg.oversample_ratio * SOC_ADC_DIGI_DATA_BYTES_PER_CONV;
    if (frame_bytes == 0U || frame_bytes > kMaxFrameBytes) {
        ESP_LOGE(TAG, "frame_bytes=%" PRIu32 " exceeds static RT buffer limit %" PRIu32,
                 frame_bytes, kMaxFrameBytes);
        return ESP_ERR_INVALID_ARG;
    }

    cfg_ = cfg;
    consumer_ = consumer;
    user_ctx_ = user_ctx;
    frame_bytes_ = frame_bytes;

    // Reset diagnostics
    dma_isr_count_ = 0;
    pool_ovf_count_ = 0;
    last_isr_time_us_ = 0;
    invalid_sample_count_ = 0;
    frames_processed_ = 0;

    // 1. Build 4096-entry eFuse calibration LUT in internal SRAM
    esp_err_t err = buildCalibrationLut();
    if (err != ESP_OK) {
        return err;
    }

    // 2. Allocate ADC continuous GDMA driver handle
    // max_store_buf_size is an exact multiple of conv_frame_size so byte-ringbuffer
    // wrap-around stays frame-aligned. flush_pool = 0 exposes overruns explicitly.
    adc_continuous_handle_cfg_t hdl_cfg = {};
    hdl_cfg.max_store_buf_size = frame_bytes_ * cfg_.pool_frames;
    hdl_cfg.conv_frame_size    = frame_bytes_;
    hdl_cfg.flags.flush_pool   = 0;

    err = adc_continuous_new_handle(&hdl_cfg, &adc_handle_);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "adc_continuous_new_handle failed (err=0x%x)", err);
        deinit();
        return err;
    }

    // 3. Configure single-channel ADC1 pattern (ADC2 DMA prohibited by Errata [ADC-183])
    adc_digi_pattern_config_t pattern = {};
    pattern.atten     = static_cast<uint8_t>(cfg_.atten);
    pattern.channel   = static_cast<uint8_t>(cfg_.channel);
    pattern.unit      = static_cast<uint8_t>(ADC_UNIT_1);
    pattern.bit_width = SOC_ADC_DIGI_MAX_BITWIDTH; // 12 bits on ESP32-S3

    adc_continuous_config_t dig_cfg = {};
    dig_cfg.pattern_num    = 1;
    dig_cfg.adc_pattern    = &pattern;
    dig_cfg.sample_freq_hz = cfg_.raw_sample_hz;
    dig_cfg.conv_mode      = ADC_CONV_SINGLE_UNIT_1;

    err = adc_continuous_config(adc_handle_, &dig_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "adc_continuous_config failed (err=0x%x)", err);
        deinit();
        return err;
    }

    // 4. Register IRAM-safe DMA event callbacks
    adc_continuous_evt_cbs_t cbs = {};
    cbs.on_conv_done = &AdcAcq::onConvDoneIsr;
    cbs.on_pool_ovf  = &AdcAcq::onPoolOvfIsr;

    err = adc_continuous_register_event_callbacks(adc_handle_, &cbs, this);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "adc_continuous_register_event_callbacks failed (err=0x%x)", err);
        deinit();
        return err;
    }

    int io_num = -1;
    adc_continuous_channel_to_io(ADC_UNIT_1, cfg_.channel, &io_num);
    ESP_LOGI(TAG,
             "ADC1 DMA configured: GPIO%d (ADC1_CH%d) | raw=%" PRIu32 " Hz | M=%" PRIu32
             "x -> fs_eff=%.3f Hz | frame=%" PRIu32 " B | pool=%" PRIu32 " B",
             io_num, static_cast<int>(cfg_.channel), cfg_.raw_sample_hz, cfg_.oversample_ratio,
             static_cast<double>(cfg_.raw_sample_hz) / static_cast<double>(cfg_.oversample_ratio),
             frame_bytes_, hdl_cfg.max_store_buf_size);

    initialized_ = true;
    return ESP_OK;
}

esp_err_t AdcAcq::start()
{
    if (!initialized_ || running_) {
        return ESP_ERR_INVALID_STATE;
    }

    running_ = true;

    BaseType_t ok = xTaskCreatePinnedToCore(
        &AdcAcq::rtTaskEntry,
        "adbs_adc_rt",
        cfg_.rt_task_stack_b,
        this,
        cfg_.rt_task_priority,
        &rt_task_handle_,
        cfg_.rt_task_core);
    if (ok != pdPASS || rt_task_handle_ == nullptr) {
        running_ = false;
        ESP_LOGE(TAG, "Failed to create Core %d RT task", cfg_.rt_task_core);
        return ESP_ERR_NO_MEM;
    }

    esp_err_t err = adc_continuous_start(adc_handle_);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "adc_continuous_start failed (err=0x%x)", err);
        running_ = false;
        xTaskNotifyGive(rt_task_handle_);
        rt_task_handle_ = nullptr;
        return err;
    }

    return ESP_OK;
}

esp_err_t AdcAcq::stop()
{
    if (!running_) {
        return ESP_OK;
    }
    running_ = false;
    esp_err_t err = adc_continuous_stop(adc_handle_);
    if (rt_task_handle_ != nullptr) {
        xTaskNotifyGive(rt_task_handle_);
        // Allow task to exit cleanly
        vTaskDelay(pdMS_TO_TICKS(20));
        rt_task_handle_ = nullptr;
    }
    return err;
}

void AdcAcq::deinit()
{
    if (running_) {
        stop();
    }
    if (adc_handle_ != nullptr) {
        adc_continuous_deinit(adc_handle_);
        adc_handle_ = nullptr;
    }
    if (cali_handle_ != nullptr) {
        adc_cali_delete_scheme_curve_fitting(cali_handle_);
        cali_handle_ = nullptr;
    }
    initialized_ = false;
}

AdcAcqDiagnostics AdcAcq::getDiagnostics() const
{
    AdcAcqDiagnostics d = {};
    d.dma_isr_count        = dma_isr_count_;
    d.pool_overflow_count  = pool_ovf_count_;
    d.invalid_sample_count = invalid_sample_count_;
    d.frames_processed     = frames_processed_;
    d.cali_efuse_active    = cali_efuse_active_;
    d.lut_min_mv           = cali_lut_mv_[0];
    d.lut_max_mv           = cali_lut_mv_[kAdcCodeCount - 1U];
    return d;
}

bool IRAM_ATTR AdcAcq::onConvDoneIsr(adc_continuous_handle_t /*handle*/,
                                     const adc_continuous_evt_data_t * /*edata*/,
                                     void *user_data)
{
    auto *self = static_cast<AdcAcq *>(user_data);
    self->dma_isr_count_ = self->dma_isr_count_ + 1U;
    self->last_isr_time_us_ = esp_timer_get_time();

    BaseType_t higher_prio_woken = pdFALSE;
    if (self->rt_task_handle_ != nullptr) {
        vTaskNotifyGiveFromISR(self->rt_task_handle_, &higher_prio_woken);
    }
    return (higher_prio_woken == pdTRUE);
}

bool IRAM_ATTR AdcAcq::onPoolOvfIsr(adc_continuous_handle_t /*handle*/,
                                    const adc_continuous_evt_data_t * /*edata*/,
                                    void *user_data)
{
    auto *self = static_cast<AdcAcq *>(user_data);
    self->pool_ovf_count_ = self->pool_ovf_count_ + 1U;
    return false;
}

void AdcAcq::rtTaskEntry(void *arg)
{
    auto *self = static_cast<AdcAcq *>(arg);
    self->rtTaskLoop();
    vTaskDelete(nullptr);
}

void AdcAcq::rtTaskLoop()
{
    // Frame buffer placed on Core 1 RT task stack (internal SRAM)
    alignas(4) uint8_t frame_buf[kMaxFrameBytes];
    uint32_t frame_fill = 0;

    const uint32_t expected_ch = static_cast<uint32_t>(cfg_.channel);
    const uint32_t M = cfg_.oversample_ratio;
    const float inv_M = 1.0f / static_cast<float>(M);
    uint32_t sample_idx = 0;

    while (running_) {
        // Sleep until DMA EOF ISR signals a completed frame (no busy polling)
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(100));
        if (!running_) {
            break;
        }

        // Drain all available frames without blocking so latency never accumulates
        while (running_) {
            uint32_t out_len = 0;
            const uint32_t needed = frame_bytes_ - frame_fill;
            esp_err_t ret = adc_continuous_read(adc_handle_, frame_buf + frame_fill, needed, &out_len, 0);

            if (ret == ESP_ERR_TIMEOUT || out_len == 0U) {
                break;
            }
            if (ret != ESP_OK && ret != ESP_ERR_INVALID_STATE) {
                break;
            }

            frame_fill += out_len;
            if (frame_fill < frame_bytes_) {
                // Ringbuffer wrap-around split; fetch remaining bytes on next iteration
                continue;
            }
            frame_fill = 0;

            // Time the LUT calibration + linear boxcar averaging in exact CPU cycles
            const uint32_t c0 = esp_cpu_get_cycle_count();

            const auto *conv = reinterpret_cast<const adc_digi_output_data_t *>(frame_buf);
            float mv_sum = 0.0f;
            uint32_t raw_sum = 0;
            uint32_t valid_count = 0;
            uint16_t raw_first = 0;
            float mv_first = 0.0f;
            bool have_first = false;

            for (uint32_t i = 0; i < M; ++i) {
                const uint32_t unit = conv[i].type2.unit;
                const uint32_t ch   = conv[i].type2.channel;
                const uint32_t raw  = conv[i].type2.data;

                if (unit == 0U && ch == expected_ch && raw < kAdcCodeCount) {
                    const float mv = cali_lut_mv_[raw];
                    if (!have_first) {
                        raw_first = static_cast<uint16_t>(raw);
                        mv_first  = mv;
                        have_first = true;
                    }
                    mv_sum  += mv;
                    raw_sum += raw;
                    ++valid_count;
                } else {
                    invalid_sample_count_ = invalid_sample_count_ + 1U;
                }
            }

            const uint32_t c1 = esp_cpu_get_cycle_count();

            if (valid_count > 0U) {
                AcqSample s = {};
                if (valid_count == M) {
                    s.mv_oversampled  = mv_sum * inv_M;
                    s.raw_oversampled = static_cast<uint16_t>((raw_sum + (M / 2U)) / M);
                } else {
                    s.mv_oversampled  = mv_sum / static_cast<float>(valid_count);
                    s.raw_oversampled = static_cast<uint16_t>((raw_sum + (valid_count / 2U)) / valid_count);
                }
                s.mv_single    = mv_first;
                s.raw_single   = raw_first;
                s.sample_index = sample_idx++;
                s.isr_time_us  = last_isr_time_us_;
                s.acq_cycles   = c1 - c0;

                frames_processed_ = frames_processed_ + 1U;
                consumer_(s, user_ctx_);
            }
        }
    }
}

} // namespace adbs
