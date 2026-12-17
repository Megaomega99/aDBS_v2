/**
 * @file dsp_pipeline.hpp
 * @brief Real-time aDBS 2.0v DSP pipeline in calibrated millivolts (mV)
 *        at 5,000.000 Hz (T = 200.0 us) on ESP32-S3 Core 1.
 *
 * Supports four runtime-selectable phase/envelope estimators:
 *   0 = HILBERT127  (double DF-II Transposed RBJ biquad + 127-tap Hilbert FIR)
 *   1 = OSCILLTRACK (McNamara et al. 2022 recursive complex LMS oscillator)
 *   2 = SSPE        (Wodeyar et al. 2021 multi-oscillator LTI Kalman + 95% CI)
 *   3 = ECHT        (Schreglmann et al. 2021 exact 128-tap FIR-equivalent ecHT)
 */

#pragma once

#include <cstdint>
#include "freertos/FreeRTOS.h"
#include "freertos/portmacro.h"

#include "phase_estimators.hpp"

namespace adbs {

// ===== SYSTEM TIMING & DSP CONSTANTS =====
static constexpr double   kDspSampleRateHz          = 5000.0;
static constexpr uint32_t kStreamDecimation         = 5U;     // 5000 Hz / 5 -> 1000.000 Hz
static constexpr double   kStreamSampleRateHz       = kDspSampleRateHz / static_cast<double>(kStreamDecimation);

// Type-III FIR Hilbert transformer: N = 4*31 + 3 = 127 taps (center = 63 -> 12.60 ms @ 5 kHz)
// Non-zero taps strictly at even indices i = 0, 2, ..., 126 (64 MACs); odd indices are 0.0f.
static constexpr uint32_t kHilbertTaps              = 127U;
static constexpr uint32_t kHilbertDelaySamples      = (kHilbertTaps - 1U) / 2U; // 63

// Default filter and detection parameters
static constexpr float    kDefaultCenterFreqHz      = 30.0f;
static constexpr float    kDefaultBandwidthHz       = 10.0f;
static constexpr float    kDefaultMagThresholdMv    = 200.0f;
static constexpr float    kDefaultPhaseThresholdRad = 0.17453f; // ~10 deg
static constexpr float    kDefaultPhaseTargetRad    = 0.0f;
static constexpr uint16_t kDefaultPredictionDelay   = 1U;
static constexpr uint32_t kDefaultCfcWindowN        = 5000U;    // 1.0 s @ 5000 Hz

// Refractory period derived from center_freq: alpha * fs / fc
static constexpr float    kRefractoryPeriodFraction = 0.5f;
static constexpr uint16_t kRefractoryMinSamples     = 5U;
static constexpr uint16_t kRefractoryMaxSamples     = 5000U;

// Validation limits (shared single source of truth with python_interface/config.py)
static constexpr double   kMaxIirCoeffAbs           = 10.0;
static constexpr float    kMaxMagThresholdMv        = 5000.0f;
static constexpr float    kPhaseRadiansLimit        = 3.15f;
static constexpr uint16_t kMaxPredictionDelay       = 2500U;    // 500 ms @ 5000 Hz
static constexpr float    kMinCenterFreqHz          = 1.0f;
static constexpr float    kMaxCenterFreqHz          = 500.0f;
static constexpr uint32_t kMinCfcWindowN            = 250U;     // 0.05 s @ 5000 Hz
static constexpr uint32_t kMaxCfcWindowN            = 25000U;   // 5.0 s @ 5000 Hz

static constexpr uint8_t  kPulseQueueSize           = 16U;

struct BiquadCoeffs {
    double b0 = 0.0;
    double b1 = 0.0;
    double b2 = 0.0;
    double a1 = 0.0;
    double a2 = 0.0;
};

struct BiquadState {
    double s1 = 0.0;
    double s2 = 0.0;

    inline void reset()
    {
        s1 = 0.0;
        s2 = 0.0;
    }

    inline double process(const BiquadCoeffs &c, double x)
    {
        const double y = c.b0 * x + s1;
        s1 = c.b1 * x - c.a1 * y + s2;
        s2 = c.b2 * x - c.a2 * y;
        return y;
    }
};

struct DspStatus {
    BiquadCoeffs beta_coeffs;
    float    mag_threshold_mv;
    float    phase_threshold_rad;
    uint16_t prediction_delay;
    float    hilbert_gain;
    float    phase_target_rad;
    bool     cfc_enabled;
    uint32_t cfc_window_n;
    float    cfc_mvl_mv;
    float    cfc_phase_rad;
    uint8_t  stim_mode;
    float    center_freq_hz;
    uint16_t refractory_samples;
};

struct EstimatorStatus {
    EstimatorType type;
    float  last_ci95_deg;
    float  sspe_ci_gate_deg;
    double oscill_gain_g;
    double oscill_dc_gain;
    double echt_fc_hz;
    double echt_bw_hz;
};

struct DspOutput {
    float    filtered_delayed_mv; ///< Bandpass / narrowband signal aligned with phase (mV)
    float    envelope_mv;         ///< Analytical envelope (mV)
    float    phase_rad;           ///< Instantaneous phase (-pi..pi rad)
    float    ci95_deg;            ///< SSPE 95% credible interval width (deg, 0 for other estimators)
    float    hfo_envelope_mv;     ///< Analytical HFO envelope (mV)
    float    mvl_mv;              ///< Amplitude-weighted MVL (mV)
    float    mvl_phase_rad;       ///< Preferred MVL phase (-pi..pi rad)
    bool     trigger_phase_pulse; ///< Mode 0: true on the tick a queued pulse fires
    bool     envelope_above_thr;  ///< Mode 1: envelope > thr (and estimator gate_ok)
    uint32_t dsp_cycles;          ///< CPU cycles consumed by processSample()
};

class DspPipeline {
public:
    DspPipeline();

    static BiquadCoeffs designBandpassBiquad(double center_freq_hz, double bandwidth_hz, double fs_hz = kDspSampleRateHz);
    static bool validateBiquadCoeffs(const BiquadCoeffs &c);
    static uint16_t computeRefractorySamples(float center_freq_hz);

    void restoreDefaults();
    void resetStates();

    DspOutput processSample(float input_mv);

    const char *applySetAll(const BiquadCoeffs &beta,
                            float mag_threshold_mv,
                            float phase_threshold_rad,
                            int prediction_delay,
                            float center_freq_hz,
                            float phase_target_rad);

    const char *applySetCfc(bool enabled,
                            int window_n,
                            const BiquadCoeffs &hfo,
                            float hfo_center_freq_hz);

    const char *applySetStimMode(int mode);

    /// Runtime estimator selection and algorithm-specific parameter setters (Core 0 -> Core 1 safe).
    const char *applySetEstimator(int type_id);
    const char *applySetOscillTrack(double gain_g, double dc_gain);
    const char *applySetSspe(const SspeConfig &cfg);
    const char *applySetEcht(double center_freq_hz, double bandwidth_hz, float min_amp_mv);

    DspStatus getStatus() const;
    EstimatorStatus getEstimatorStatus() const;

    float calculateHilbertGain(float freq_hz) const;

private:
    void buildHilbertKernel();
    void resetStatesUnlocked();

    mutable portMUX_TYPE lock_ = portMUX_INITIALIZER_UNLOCKED;

    // Active phase estimator selector
    EstimatorType estimator_type_ = EstimatorType::kHilbert127;

    // Estimator 0: Hilbert-127 (double biquad + 127-tap FIR)
    float hilbert_coeffs_[kHilbertTaps]{};
    float beta_hilbert_buf_[2U * kHilbertTaps]{};
    uint32_t beta_hilbert_idx_ = 0;
    float hfo_hilbert_buf_[2U * kHilbertTaps]{};
    uint32_t hfo_hilbert_idx_ = 0;

    BiquadCoeffs beta_coeffs_{};
    BiquadState  beta_state_{};
    BiquadCoeffs hfo_coeffs_{};
    BiquadState  hfo_state_{};

    // Estimators 1..3 (zero-delay causal alternatives)
    OscillTrackEstimator oscill_track_{};
    SspeEstimator        sspe_{};
    EchtEstimator        echt_{};
    bool                 sspe_custom_fitted_ = false;
    float                last_ci95_deg_      = 0.0f;

    // Detection & stimulation config
    float    center_freq_hz_      = kDefaultCenterFreqHz;
    float    hilbert_gain_        = 1.0f;
    float    mag_threshold_mv_    = kDefaultMagThresholdMv;
    float    phase_threshold_rad_ = kDefaultPhaseThresholdRad;
    float    phase_target_rad_    = kDefaultPhaseTargetRad;
    uint16_t prediction_delay_    = kDefaultPredictionDelay;
    uint16_t refractory_samples_  = 83U;
    uint8_t  stim_mode_           = 0U;

    // CFC / MVL state
    bool     cfc_enabled_         = false;
    uint32_t cfc_window_n_        = kDefaultCfcWindowN;
    float    hfo_hilbert_gain_    = 1.0f;
    double   cfc_cos_sum_         = 0.0;
    double   cfc_sin_sum_         = 0.0;
    uint32_t cfc_sample_count_    = 0;
    float    cfc_hfo_env_mv_      = 0.0f;
    float    cfc_mvl_mv_          = 0.0f;
    float    cfc_phase_rad_       = 0.0f;

    // Peak edge detector, refractory counter & prediction delay queue
    bool     was_above_thr_       = false;
    uint16_t refractory_countdown_= 0;
    uint16_t pulse_queue_[kPulseQueueSize]{};
    uint8_t  pulse_q_head_        = 0;
    uint8_t  pulse_q_tail_        = 0;
    uint8_t  pulse_q_count_       = 0;
};

} // namespace adbs
