/**
 * @file pulse_gen.hpp
 * @brief Hardware-timed stimulation trigger generator on GPIO6 for aDBS 2.0v.
 *
 * Modes:
 * - Mode 0 (Phase+Amplitude): emits one 10.000 ms TTL pulse when triggered by
 *   the DSP peak-and-phase detector, timed with a one-shot esp_timer.
 * - Mode 1 (Amplitude Stimulation): emits a rigid 130 Hz (7692 us period)
 *   3.000 ms TTL pulse train while envelope_mv > magnitude_threshold_mv,
 *   driven by microsecond esp_timer scheduling (zero polling jitter).
 */

#pragma once

#include <cstdint>
#include "driver/gpio.h"
#include "esp_err.h"
#include "esp_timer.h"

namespace adbs {

static constexpr gpio_num_t kStimOutputGpio         = GPIO_NUM_6;
static constexpr uint32_t   kPhasePulseDurationUs   = 10000U; // 10.000 ms (Mode 0)
static constexpr uint32_t   kAmpStimFreqHz          = 130U;   // 130 Hz clinical train (Mode 1)
static constexpr uint32_t   kAmpStimPeriodUs        = 7692U;  // 1e6 / 130 = 7692.3 us
static constexpr uint32_t   kAmpStimPulseDurationUs = 3000U;  // 3.000 ms trigger TTL (Mode 1)

class PulseGen {
public:
    PulseGen() = default;
    ~PulseGen();

    PulseGen(const PulseGen &) = delete;
    PulseGen &operator=(const PulseGen &) = delete;

    esp_err_t init(gpio_num_t output_pin = kStimOutputGpio);
    void deinit();

    /// Switch stimulation mode (0 = Phase+Amplitude, 1 = Amplitude 130 Hz) and force LOW.
    void setMode(uint8_t mode);
    uint8_t mode() const { return mode_; }

    /// Mode 0: trigger a single 10 ms pulse immediately (called from Core 1 DSP).
    void triggerPhasePulse();

    /// Mode 1: update amplitude gating state on every 200 us DSP tick (Core 1).
    void updateAmplitudeGate(bool envelope_above_threshold);

    /// Force output LOW and clear all active timers/state.
    void reset();

    /// True whenever the physical output pin is currently HIGH (both modes).
    bool isPinHigh() const { return pin_high_; }

private:
    static void phaseOffTimerCb(void *arg);
    static void ampOffTimerCb(void *arg);

    void setPin(bool high);

    gpio_num_t output_pin_ = kStimOutputGpio;
    bool initialized_ = false;
    volatile uint8_t mode_ = 0;
    volatile bool pin_high_ = false;

    // Mode 0 one-shot timer for exact 10 ms pulse width
    esp_timer_handle_t phase_off_timer_ = nullptr;

    // Mode 1 rigid 130 Hz grid state + exact 3 ms off-timer
    esp_timer_handle_t amp_off_timer_ = nullptr;
    int64_t amp_next_rise_us_ = 0;
};

} // namespace adbs
