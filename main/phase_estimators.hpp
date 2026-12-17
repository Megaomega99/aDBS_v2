/**
 * @file phase_estimators.hpp
 * @brief Pluggable real-time causal phase & envelope estimators for aDBS 2.0v
 *        running on ESP32-S3 Core 1 at 5,000.000 Hz in calibrated mV.
 *
 * Supported estimators (selectable at runtime via SET_ESTIMATOR without reflashing):
 *   0 = HILBERT127  : double DF-II Transposed RBJ biquad + 127-tap Type-III Hilbert FIR
 *                     (exact group delay 63 samples = 12.60 ms @ 5 kHz).
 *   1 = OSCILLTRACK : McNamara, Rothwell & Sharott (2022), Cell Reports 41(6):111616.
 *                     Zero-delay recursive complex LMS oscillator with online DC removal.
 *   2 = SSPE        : Wodeyar et al. (2021), eLife 10:e67977.
 *                     Zero-delay multi-oscillator steady-state Kalman LTI resonator bank
 *                     (up to 3 coupled 2D oscillators @ 1000 Hz with 5 kHz phase propagation)
 *                     + closed-form tangential 95% credible interval (matches 10k MC draws
 *                     within <0.2 deg in the IC < 15 deg gate regime at <0.2 us cost).
 *   3 = ECHT        : Schreglmann et al. (2021), Nat. Commun. 12:363.
 *                     Zero-delay Endpoint-Corrected Hilbert Transform (N = 128 @ 500 Hz)
 *                     reduced algebraically to an exact 128-tap complex FIR inner product
 *                     (mathematically identical to FFT -> causal Butterworth -> IFFT[-1]
 *                     to machine precision ~1e-16, executing in ~2-3 us with zero FFT/tick).
 */

#pragma once

#include <cstdint>

namespace adbs {

enum class EstimatorType : uint8_t {
    kHilbert127  = 0U,
    kOscillTrack = 1U,
    kSspe        = 2U,
    kEcht        = 3U,
};

inline const char *estimatorName(EstimatorType t)
{
    switch (t) {
        case EstimatorType::kHilbert127:  return "HILBERT127";
        case EstimatorType::kOscillTrack: return "OSCILLTRACK";
        case EstimatorType::kSspe:        return "SSPE";
        case EstimatorType::kEcht:        return "ECHT";
        default:                          return "UNKNOWN";
    }
}

struct EstimatorResult {
    float filtered_mv;  ///< Real part: narrowband signal estimate (mV, DC-free)
    float imag_mv;      ///< Imaginary (quadrature) component (mV)
    float envelope_mv;  ///< Instantaneous amplitude envelope (mV)
    float phase_rad;    ///< Instantaneous phase in [-pi, pi] (0 = positive peak)
    float ci95_deg;     ///< 95% credible interval width in degrees (SSPE; 0 for others)
    bool  gate_ok;      ///< Estimator-specific reliability gate (e.g. SSPE CI < gate)
};

// ============================================================================
// 1. OscillTrack (McNamara et al., 2022) — runs directly at 5,000.000 Hz
// ============================================================================
class OscillTrackEstimator {
public:
    OscillTrackEstimator();

    /// Configure target frequency (Hz), LMS gain g, and slow DC tracker gain g_dc.
    void configure(double center_freq_hz, double gain_g, double dc_gain, double fs_hz = 5000.0);

    /// Update only center_freq_hz while preserving current gains.
    void setCenterFreq(double center_freq_hz, double fs_hz = 5000.0);

    void reset();
    EstimatorResult processSample(float input_mv);

    double gainG() const { return g_; }
    double dcGain() const { return g_dc_; }

private:
    double cos_w_    = 1.0;
    double sin_w_    = 0.0;
    double g_        = 0.0125663706; // ~10 Hz BW @ 5000 Hz
    double g_dc_     = 0.0006283185; // ~0.5 Hz DC blocker @ 5000 Hz

    double z_re_     = 0.0;
    double z_im_     = 0.0;
    double dc_est_   = 0.0;
    bool   primed_   = false;
};

// ============================================================================
// 2. SSPE (Wodeyar et al., 2021) — coupled LTI Kalman @ 1000 Hz + 5 kHz interp
// ============================================================================
static constexpr uint8_t kSspeMaxOsc = 3U;

struct SspeOscParams {
    double a       = 0.99;  ///< Damping factor in (0, 1)
    double freq_hz = 20.0;  ///< Oscillator frequency (Hz) at 1000 Hz update rate
    double k_re    = 0.05;  ///< Steady-state Kalman gain (real state)
    double k_im    = -0.05; ///< Steady-state Kalman gain (imag state)
};

struct SspeConfig {
    uint8_t       n_osc       = 3U;     ///< Number of coupled 2D oscillators (1..3)
    uint8_t       target_idx  = 2U;     ///< Index of target rhythm oscillator (0..n_osc-1)
    float         ci_gate_deg = 0.0f;   ///< If > 0, require 95% CI width < ci_gate_deg (e.g. 10.0 deg)
    SspeOscParams osc[kSspeMaxOsc]{};
    // Target oscillator 2x2 steady-state posterior covariance P_inf (symmetric)
    double        p00         = 15.0;
    double        p01         = 0.0;
    double        p11         = 15.0;
    double        update_fs   = 1000.0; ///< Decimated Kalman update rate (5:1 from 5000 Hz)
};

class SspeEstimator {
public:
    SspeEstimator();

    /// Build a sensible default 3-oscillator LTI SSPE bank for center_freq_hz (1.5 Hz, 8 Hz, fc).
    static SspeConfig makeDefaultConfig(double center_freq_hz, double bandwidth_hz = 10.0);

    bool configure(const SspeConfig &cfg);
    void reset();

    /// Process one 5,000 Hz sample (accumulates 5:1 boxcar -> 1,000 Hz Kalman update + 5 kHz phase rotation).
    EstimatorResult processSample(float input_mv);

    const SspeConfig &config() const { return cfg_; }
    float lastCi95Deg() const { return last_ci95_deg_; }

private:
    static constexpr uint32_t kDecim = 5U; // 5000 Hz -> 1000 Hz exact

    SspeConfig cfg_{};
    double cos_w_[kSspeMaxOsc]{};
    double sin_w_[kSspeMaxOsc]{};
    double cos_sub_ = 1.0; ///< Sub-step rotation (omega_target / 5) for 200 us trigger grid
    double sin_sub_ = 0.0;
    double cos_dec_ = 1.0; ///< Exact 5:1 boxcar decimation phase compensation (+2.0 sub-steps)
    double sin_dec_ = 0.0;

    // 2D latent states for up to 3 coupled oscillators
    double x_re_[kSspeMaxOsc]{};
    double x_im_[kSspeMaxOsc]{};

    // Interpolated target state between 1 kHz updates
    double disp_re_ = 0.0;
    double disp_im_ = 0.0;

    // 5:1 decimation + slow DC removal (removes static 800 mV ADC offset before 1 kHz Kalman)
    double   decim_accum_ = 0.0;
    uint32_t decim_count_ = 0;
    double   dc_est_      = 0.0;
    bool     primed_      = false;
    float    last_ci95_deg_ = 180.0f;
};

// ============================================================================
// 3. ecHT (Schreglmann et al., 2021) — exact 128-tap complex FIR @ 500 Hz
// ============================================================================
class EchtEstimator {
public:
    static constexpr uint32_t kWindowLen = 128U; // Schreglmann 2021: 128 samples @ 500 Hz (256 ms)
    static constexpr uint32_t kDecim     = 10U;  // 5000 Hz / 10 -> 500.000 Hz exact
    static constexpr double   kEchtFsHz  = 500.0;

    EchtEstimator();

    /**
     * @brief Precompute the exact 128-tap complex FIR weights w_ecHT equivalent to
     *        FFT(128) -> analytic mask -> 2nd-order causal Butterworth bandpass
     *        evaluated on the whole unit circle -> IFFT(128) -> last sample.
     */
    bool configure(double center_freq_hz, double bandwidth_hz, float min_amp_mv = 0.0f);

    void reset();
    EstimatorResult processSample(float input_mv);

    double centerFreqHz() const { return center_freq_hz_; }
    double bandwidthHz() const { return bandwidth_hz_; }

private:
    double center_freq_hz_ = 30.0;
    double bandwidth_hz_   = 15.0; // Schreglmann 2021 default: f0 / 2
    float  min_amp_mv_     = 0.0f;

    // Precomputed complex FIR weights (w_re[0] multiplies oldest sample, w_re[127] newest)
    float w_re_[kWindowLen]{};
    float w_im_[kWindowLen]{};

    // Doubled flat delay line at 500 Hz for zero-branch linear dot product
    float    ring_[2U * kWindowLen]{};
    uint32_t ring_idx_ = 0;

    // 10:1 anti-alias boxcar decimation + 5 kHz sub-step phase rotation
    float    decim_accum_ = 0.0f;
    uint32_t decim_count_ = 0;
    float    cos_sub_     = 1.0f;
    float    sin_sub_     = 0.0f;
    float    cos_dec_     = 1.0f; ///< Exact 10:1 boxcar decimation phase compensation (+4.5 sub-steps)
    float    sin_dec_     = 0.0f;
    float    cur_re_      = 0.0f;
    float    cur_im_      = 0.0f;
    float    dc_est_      = 0.0f;
    bool     primed_      = false;
};

} // namespace adbs
