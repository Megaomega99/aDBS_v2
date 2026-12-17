/**
 * @file pulse_gen.cpp
 * @brief Hardware-timed stimulation trigger generator implementation.
 */

#include "pulse_gen.hpp"
#include "esp_log.h"

namespace adbs {

namespace {
static const char *TAG = "pulse_gen";
} // namespace

PulseGen::~PulseGen()
{
    deinit();
}

esp_err_t PulseGen::init(gpio_num_t output_pin)
{
    if (initialized_) {
        return ESP_ERR_INVALID_STATE;
    }

    output_pin_ = output_pin;

    gpio_config_t io_cfg = {};
    io_cfg.pin_bit_mask = (1ULL << static_cast<uint32_t>(output_pin_));
    io_cfg.mode         = GPIO_MODE_OUTPUT;
    io_cfg.pull_up_en   = GPIO_PULLUP_DISABLE;
    io_cfg.pull_down_en = GPIO_PULLDOWN_DISABLE;
    io_cfg.intr_type    = GPIO_INTR_DISABLE;

    esp_err_t err = gpio_config(&io_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "gpio_config failed on GPIO%d (err=0x%x)", static_cast<int>(output_pin_), err);
        return err;
    }
    setPin(false);

    esp_timer_create_args_t phase_args = {};
    phase_args.callback = &PulseGen::phaseOffTimerCb;
    phase_args.arg = this;
    phase_args.dispatch_method = ESP_TIMER_TASK;
    phase_args.name = "stim_phase_off";
    err = esp_timer_create(&phase_args, &phase_off_timer_);
    if (err != ESP_OK) {
        return err;
    }

    esp_timer_create_args_t amp_args = {};
    amp_args.callback = &PulseGen::ampOffTimerCb;
    amp_args.arg = this;
    amp_args.dispatch_method = ESP_TIMER_TASK;
    amp_args.name = "stim_amp_off";
    err = esp_timer_create(&amp_args, &amp_off_timer_);
    if (err != ESP_OK) {
        esp_timer_delete(phase_off_timer_);
        phase_off_timer_ = nullptr;
        return err;
    }

    initialized_ = true;
    ESP_LOGI(TAG, "Stimulation TTL output configured on GPIO%d (Mode 0: %lu us | Mode 1: %lu Hz, %lu us)",
             static_cast<int>(output_pin_),
             static_cast<unsigned long>(kPhasePulseDurationUs),
             static_cast<unsigned long>(kAmpStimFreqHz),
             static_cast<unsigned long>(kAmpStimPulseDurationUs));
    return ESP_OK;
}

void PulseGen::deinit()
{
    if (!initialized_) {
        return;
    }
    reset();
    if (phase_off_timer_ != nullptr) {
        esp_timer_delete(phase_off_timer_);
        phase_off_timer_ = nullptr;
    }
    if (amp_off_timer_ != nullptr) {
        esp_timer_delete(amp_off_timer_);
        amp_off_timer_ = nullptr;
    }
    initialized_ = false;
}

void PulseGen::setPin(bool high)
{
    gpio_set_level(output_pin_, high ? 1 : 0);
    pin_high_ = high;
}

void PulseGen::reset()
{
    if (phase_off_timer_ != nullptr) {
        esp_timer_stop(phase_off_timer_);
    }
    if (amp_off_timer_ != nullptr) {
        esp_timer_stop(amp_off_timer_);
    }
    setPin(false);
    amp_next_rise_us_ = esp_timer_get_time();
}

void PulseGen::setMode(uint8_t mode)
{
    mode_ = (mode == 1U) ? 1U : 0U;
    reset();
}

void PulseGen::triggerPhasePulse()
{
    if (!initialized_ || mode_ != 0U) {
        return;
    }
    esp_timer_stop(phase_off_timer_);
    setPin(true);
    esp_timer_start_once(phase_off_timer_, kPhasePulseDurationUs);
}

void PulseGen::updateAmplitudeGate(bool envelope_above_threshold)
{
    if (!initialized_ || mode_ != 1U) {
        return;
    }

    const int64_t now_us = esp_timer_get_time();
    if (!envelope_above_threshold) {
        if (pin_high_) {
            esp_timer_stop(amp_off_timer_);
            setPin(false);
        }
        // Arm immediate rise on next threshold crossing
        amp_next_rise_us_ = now_us;
        return;
    }

    if (!pin_high_ && now_us >= amp_next_rise_us_) {
        setPin(true);
        esp_timer_stop(amp_off_timer_);
        esp_timer_start_once(amp_off_timer_, kAmpStimPulseDurationUs);

        // Advance rigid 130 Hz grid; resync if stalled > 2 periods
        if (now_us - amp_next_rise_us_ > static_cast<int64_t>(2U * kAmpStimPeriodUs)) {
            amp_next_rise_us_ = now_us + kAmpStimPeriodUs;
        } else {
            amp_next_rise_us_ += kAmpStimPeriodUs;
        }
    }
}

void PulseGen::phaseOffTimerCb(void *arg)
{
    auto *self = static_cast<PulseGen *>(arg);
    if (self->mode_ == 0U) {
        self->setPin(false);
    }
}

void PulseGen::ampOffTimerCb(void *arg)
{
    auto *self = static_cast<PulseGen *>(arg);
    if (self->mode_ == 1U) {
        self->setPin(false);
    }
}

} // namespace adbs
