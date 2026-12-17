/**
 * @file dsp_pipeline.cpp
 * @brief Real-time aDBS 2.0v DSP pipeline with 4 runtime-selectable estimators
 *        (Hilbert-127, OscillTrack, SSPE, ecHT) on ESP32-S3 Core 1 @ 5,000 Hz.
 */

#include "dsp_pipeline.hpp"

#include <cmath>
#include <cstring>
#include "esp_cpu.h"

namespace adbs {

namespace {
static constexpr double kPi   = 3.14159265358979323846;
static constexpr float  kPiF  = 3.14159265358979323846f;
static constexpr float  k2PiF = 6.28318530717958647692f;
} // namespace

DspPipeline::DspPipeline()
{
    buildHilbertKernel();
    restoreDefaults();
}

void DspPipeline::buildHilbertKernel()
{
    // Exact Type-III ideal Hilbert transformer with Hamming window:
    //   h[i] = (2 / (pi * k)) * w_hamming[i]  for odd k = i - center, else 0.0f
    // Because N = 127 = 4*31 + 3, center = 63 (odd), so k is odd iff i is EVEN.
    const int center = static_cast<int>(kHilbertDelaySamples);
    const double denom = static_cast<double>(kHilbertTaps - 1U);

    for (uint32_t i = 0; i < kHilbertTaps; ++i) {
        const int k = static_cast<int>(i) - center;
        if (k != 0 && (k & 1) != 0) {
            const double w = 0.54 - 0.46 * std::cos(2.0 * kPi * static_cast<double>(i) / denom);
            hilbert_coeffs_[i] = static_cast<float>((2.0 / (kPi * static_cast<double>(k))) * w);
        } else {
            hilbert_coeffs_[i] = 0.0f;
        }
    }
}

BiquadCoeffs DspPipeline::designBandpassBiquad(double center_freq_hz, double bandwidth_hz, double fs_hz)
{
    const double w0 = 2.0 * kPi * center_freq_hz / fs_hz;
    const double q  = center_freq_hz / bandwidth_hz;
    const double alpha = std::sin(w0) / (2.0 * q);
    const double a0 = 1.0 + alpha;

    BiquadCoeffs c = {};
    c.b0 =  alpha / a0;
    c.b1 =  0.0;
    c.b2 = -alpha / a0;
    c.a1 = (-2.0 * std::cos(w0)) / a0;
    c.a2 = (1.0 - alpha) / a0;
    return c;
}

bool DspPipeline::validateBiquadCoeffs(const BiquadCoeffs &c)
{
    const double vals[5] = {c.b0, c.b1, c.b2, c.a1, c.a2};
    for (double v : vals) {
        if (!std::isfinite(v) || std::fabs(v) > kMaxIirCoeffAbs) {
            return false;
        }
    }
    // Jury stability criterion for 1 + a1*z^-1 + a2*z^-2 (poles strictly inside |z| < 1)
    if (std::fabs(c.a2) >= 1.0 || std::fabs(c.a1) >= (1.0 + c.a2)) {
        return false;
    }
    return true;
}

uint16_t DspPipeline::computeRefractorySamples(float center_freq_hz)
{
    if (center_freq_hz < 0.5f) {
        return kRefractoryMaxSamples;
    }
    const float raw = kRefractoryPeriodFraction * (static_cast<float>(kDspSampleRateHz) / center_freq_hz);
    long n = std::lround(raw);
    if (n < static_cast<long>(kRefractoryMinSamples)) {
        n = static_cast<long>(kRefractoryMinSamples);
    }
    if (n > static_cast<long>(kRefractoryMaxSamples)) {
        n = static_cast<long>(kRefractoryMaxSamples);
    }
    return static_cast<uint16_t>(n);
}

float DspPipeline::calculateHilbertGain(float freq_hz) const
{
    const double omega = 2.0 * kPi * static_cast<double>(freq_hz) / kDspSampleRateHz;
    double re = 0.0;
    double im = 0.0;
    for (uint32_t n = 0; n < kHilbertTaps; n += 2U) {
        const double h = static_cast<double>(hilbert_coeffs_[n]);
        const double ang = omega * static_cast<double>(n);
        re += h * std::cos(ang);
        im += h * std::sin(ang);
    }
    return static_cast<float>(std::sqrt(re * re + im * im));
}

void DspPipeline::resetStatesUnlocked()
{
    beta_state_.reset();
    hfo_state_.reset();
    std::memset(beta_hilbert_buf_, 0, sizeof(beta_hilbert_buf_));
    std::memset(hfo_hilbert_buf_, 0, sizeof(hfo_hilbert_buf_));
    beta_hilbert_idx_ = 0;
    hfo_hilbert_idx_  = 0;

    oscill_track_.reset();
    sspe_.reset();
    echt_.reset();
    last_ci95_deg_ = 0.0f;

    cfc_cos_sum_      = 0.0;
    cfc_sin_sum_      = 0.0;
    cfc_sample_count_ = 0;

    was_above_thr_        = false;
    refractory_countdown_ = 0;
    pulse_q_head_         = 0;
    pulse_q_tail_         = 0;
    pulse_q_count_        = 0;
}

void DspPipeline::resetStates()
{
    portENTER_CRITICAL(&lock_);
    resetStatesUnlocked();
    portEXIT_CRITICAL(&lock_);
}

void DspPipeline::restoreDefaults()
{
    const BiquadCoeffs def_beta = designBandpassBiquad(kDefaultCenterFreqHz, kDefaultBandwidthHz, kDspSampleRateHz);
    const float def_gain = calculateHilbertGain(kDefaultCenterFreqHz);
    const uint16_t def_refr = computeRefractorySamples(kDefaultCenterFreqHz);

    // Precompute heavier estimator objects off the spinlock
    OscillTrackEstimator def_osc;
    def_osc.configure(kDefaultCenterFreqHz, (2.0 * kPi * kDefaultBandwidthHz) / kDspSampleRateHz,
                      (2.0 * kPi * 0.5) / kDspSampleRateHz, kDspSampleRateHz);
    SspeEstimator def_sspe;
    def_sspe.configure(SspeEstimator::makeDefaultConfig(kDefaultCenterFreqHz, kDefaultBandwidthHz));
    EchtEstimator def_echt;
    def_echt.configure(kDefaultCenterFreqHz, kDefaultCenterFreqHz * 0.5, 0.0f);

    portENTER_CRITICAL(&lock_);
    estimator_type_      = EstimatorType::kHilbert127;
    beta_coeffs_         = def_beta;
    center_freq_hz_      = kDefaultCenterFreqHz;
    hilbert_gain_        = def_gain;
    mag_threshold_mv_    = kDefaultMagThresholdMv;
    phase_threshold_rad_ = kDefaultPhaseThresholdRad;
    phase_target_rad_    = kDefaultPhaseTargetRad;
    prediction_delay_    = kDefaultPredictionDelay;
    refractory_samples_  = def_refr;
    stim_mode_           = 0U;

    oscill_track_        = def_osc;
    sspe_                = def_sspe;
    echt_                = def_echt;
    sspe_custom_fitted_  = false;

    cfc_enabled_         = false;
    cfc_window_n_        = kDefaultCfcWindowN;
    hfo_coeffs_          = BiquadCoeffs{};
    hfo_hilbert_gain_    = 1.0f;
    cfc_hfo_env_mv_      = 0.0f;
    cfc_mvl_mv_          = 0.0f;
    cfc_phase_rad_       = 0.0f;

    resetStatesUnlocked();
    portEXIT_CRITICAL(&lock_);
}

const char *DspPipeline::applySetAll(const BiquadCoeffs &beta,
                                     float mag_threshold_mv,
                                     float phase_threshold_rad,
                                     int prediction_delay,
                                     float center_freq_hz,
                                     float phase_target_rad)
{
    if (!validateBiquadCoeffs(beta)) {
        return "ERROR:COEFF_OUT_OF_RANGE";
    }
    if (!std::isfinite(mag_threshold_mv) || mag_threshold_mv < 0.0f || mag_threshold_mv > kMaxMagThresholdMv) {
        return "ERROR:MAG_THRESHOLD_OUT_OF_RANGE";
    }
    if (!std::isfinite(phase_threshold_rad) || phase_threshold_rad < 0.0f || phase_threshold_rad > kPhaseRadiansLimit) {
        return "ERROR:PHASE_THRESHOLD_OUT_OF_RANGE";
    }
    if (prediction_delay < 0 || prediction_delay > static_cast<int>(kMaxPredictionDelay)) {
        return "ERROR:DELAY_OUT_OF_RANGE";
    }
    if (!std::isfinite(center_freq_hz) || center_freq_hz < kMinCenterFreqHz || center_freq_hz > kMaxCenterFreqHz) {
        return "ERROR:CENTER_FREQ_OUT_OF_RANGE";
    }
    if (!std::isfinite(phase_target_rad) || phase_target_rad < -kPhaseRadiansLimit || phase_target_rad > kPhaseRadiansLimit) {
        return "ERROR:PHASE_TARGET_OUT_OF_RANGE";
    }

    const float new_gain = calculateHilbertGain(center_freq_hz);
    const uint16_t new_refr = computeRefractorySamples(center_freq_hz);

    // Precompute updated ecHT (and default SSPE) outside the spinlock so Core 1 never stalls
    EchtEstimator new_echt;
    const double echt_bw = std::fmax(2.0, static_cast<double>(center_freq_hz) * 0.5);
    const bool echt_ok = new_echt.configure(center_freq_hz, echt_bw, 0.0f);

    SspeEstimator new_sspe;
    const bool sspe_ok = new_sspe.configure(SspeEstimator::makeDefaultConfig(center_freq_hz, kDefaultBandwidthHz));

    portENTER_CRITICAL(&lock_);
    beta_coeffs_         = beta;
    mag_threshold_mv_    = mag_threshold_mv;
    phase_threshold_rad_ = phase_threshold_rad;
    prediction_delay_    = static_cast<uint16_t>(prediction_delay);
    center_freq_hz_      = center_freq_hz;
    phase_target_rad_    = phase_target_rad;
    hilbert_gain_        = new_gain;
    refractory_samples_  = new_refr;

    oscill_track_.setCenterFreq(center_freq_hz, kDspSampleRateHz);
    if (echt_ok) {
        echt_ = new_echt;
    }
    if (!sspe_custom_fitted_ && sspe_ok) {
        sspe_ = new_sspe;
    }

    resetStatesUnlocked();
    portEXIT_CRITICAL(&lock_);

    return nullptr;
}

const char *DspPipeline::applySetCfc(bool enabled,
                                     int window_n,
                                     const BiquadCoeffs &hfo,
                                     float hfo_center_freq_hz)
{
    if (window_n < static_cast<int>(kMinCfcWindowN) || window_n > static_cast<int>(kMaxCfcWindowN)) {
        return "ERROR:CFC_WINDOW_OUT_OF_RANGE";
    }
    if (enabled && !validateBiquadCoeffs(hfo)) {
        return "ERROR:HFO_COEFF_OUT_OF_RANGE";
    }
    if (!std::isfinite(hfo_center_freq_hz) || hfo_center_freq_hz < kMinCenterFreqHz || hfo_center_freq_hz > kMaxCenterFreqHz) {
        return "ERROR:HFO_CENTER_FREQ_OUT_OF_RANGE";
    }

    const float new_hfo_gain = calculateHilbertGain(hfo_center_freq_hz);

    portENTER_CRITICAL(&lock_);
    cfc_enabled_      = enabled;
    cfc_window_n_     = static_cast<uint32_t>(window_n);
    hfo_coeffs_       = hfo;
    hfo_hilbert_gain_ = new_hfo_gain;
    if (!cfc_enabled_) {
        cfc_hfo_env_mv_ = 0.0f;
        cfc_mvl_mv_     = 0.0f;
        cfc_phase_rad_  = 0.0f;
    }
    resetStatesUnlocked();
    portEXIT_CRITICAL(&lock_);

    return nullptr;
}

const char *DspPipeline::applySetStimMode(int mode)
{
    if (mode != 0 && mode != 1) {
        return "ERROR:STIM_MODE_MUST_BE_0_OR_1";
    }
    portENTER_CRITICAL(&lock_);
    stim_mode_            = static_cast<uint8_t>(mode);
    pulse_q_head_         = 0;
    pulse_q_tail_         = 0;
    pulse_q_count_        = 0;
    refractory_countdown_ = 0;
    portEXIT_CRITICAL(&lock_);
    return nullptr;
}

const char *DspPipeline::applySetEstimator(int type_id)
{
    if (type_id < 0 || type_id > 3) {
        return "ERROR:ESTIMATOR_OUT_OF_RANGE";
    }
    portENTER_CRITICAL(&lock_);
    estimator_type_ = static_cast<EstimatorType>(type_id);
    resetStatesUnlocked();
    portEXIT_CRITICAL(&lock_);
    return nullptr;
}

const char *DspPipeline::applySetOscillTrack(double gain_g, double dc_gain)
{
    if (!std::isfinite(gain_g) || gain_g <= 1e-6 || gain_g >= 1.0) {
        return "ERROR:OSCILLTRACK_GAIN_OUT_OF_RANGE";
    }
    if (!std::isfinite(dc_gain) || dc_gain < 0.0 || dc_gain >= 0.5) {
        return "ERROR:OSCILLTRACK_DC_GAIN_OUT_OF_RANGE";
    }
    portENTER_CRITICAL(&lock_);
    oscill_track_.configure(center_freq_hz_, gain_g, dc_gain, kDspSampleRateHz);
    portEXIT_CRITICAL(&lock_);
    return nullptr;
}

const char *DspPipeline::applySetSspe(const SspeConfig &cfg)
{
    SspeEstimator candidate;
    if (!candidate.configure(cfg)) {
        return "ERROR:SSPE_PARAMS_OUT_OF_RANGE";
    }
    portENTER_CRITICAL(&lock_);
    sspe_               = candidate;
    sspe_custom_fitted_ = true;
    portEXIT_CRITICAL(&lock_);
    return nullptr;
}

const char *DspPipeline::applySetEcht(double center_freq_hz, double bandwidth_hz, float min_amp_mv)
{
    EchtEstimator candidate;
    if (!candidate.configure(center_freq_hz, bandwidth_hz, min_amp_mv)) {
        return "ERROR:ECHT_PARAMS_OUT_OF_RANGE";
    }
    portENTER_CRITICAL(&lock_);
    echt_ = candidate;
    portEXIT_CRITICAL(&lock_);
    return nullptr;
}

DspStatus DspPipeline::getStatus() const
{
    DspStatus st = {};
    portENTER_CRITICAL(&lock_);
    st.beta_coeffs         = beta_coeffs_;
    st.mag_threshold_mv    = mag_threshold_mv_;
    st.phase_threshold_rad = phase_threshold_rad_;
    st.prediction_delay    = prediction_delay_;
    st.hilbert_gain        = hilbert_gain_;
    st.phase_target_rad    = phase_target_rad_;
    st.cfc_enabled         = cfc_enabled_;
    st.cfc_window_n        = cfc_window_n_;
    st.cfc_mvl_mv          = cfc_mvl_mv_;
    st.cfc_phase_rad       = cfc_phase_rad_;
    st.stim_mode           = stim_mode_;
    st.center_freq_hz      = center_freq_hz_;
    st.refractory_samples  = refractory_samples_;
    portEXIT_CRITICAL(&lock_);
    return st;
}

EstimatorStatus DspPipeline::getEstimatorStatus() const
{
    EstimatorStatus est = {};
    portENTER_CRITICAL(&lock_);
    est.type             = estimator_type_;
    est.last_ci95_deg    = last_ci95_deg_;
    est.sspe_ci_gate_deg = sspe_.config().ci_gate_deg;
    est.oscill_gain_g    = oscill_track_.gainG();
    est.oscill_dc_gain   = oscill_track_.dcGain();
    est.echt_fc_hz       = echt_.centerFreqHz();
    est.echt_bw_hz       = echt_.bandwidthHz();
    portEXIT_CRITICAL(&lock_);
    return est;
}

DspOutput DspPipeline::processSample(float input_mv)
{
    const uint32_t c0 = esp_cpu_get_cycle_count();
    DspOutput out = {};

    portENTER_CRITICAL(&lock_);

    const double x_in = static_cast<double>(input_mv);
    float real_mv     = 0.0f;
    float imag_mv     = 0.0f;
    float envelope_mv = 0.0f;
    float phase_rad   = 0.0f;
    float ci95_deg    = 0.0f;
    bool  gate_ok     = true;

    switch (estimator_type_) {
        case EstimatorType::kHilbert127: {
            // 1. Beta bandpass IIR biquad (double DF-II Transposed; DC rejected naturally)
            const float y_beta = static_cast<float>(beta_state_.process(beta_coeffs_, x_in));

            // 2. Push into doubled flat delay line for zero-branch Hilbert FIR convolution
            beta_hilbert_buf_[beta_hilbert_idx_]                = y_beta;
            beta_hilbert_buf_[beta_hilbert_idx_ + kHilbertTaps] = y_beta;
            beta_hilbert_idx_ = (beta_hilbert_idx_ + 1U == kHilbertTaps) ? 0U : (beta_hilbert_idx_ + 1U);

            const uint32_t beta_newest = beta_hilbert_idx_ + kHilbertTaps - 1U;
            float hilbert_im_raw = 0.0f;
            for (uint32_t i = 0; i < kHilbertTaps; i += 2U) {
                hilbert_im_raw += hilbert_coeffs_[i] * beta_hilbert_buf_[beta_newest - i];
            }

            real_mv     = beta_hilbert_buf_[beta_newest - kHilbertDelaySamples];
            imag_mv     = (hilbert_gain_ > 0.001f) ? (hilbert_im_raw / hilbert_gain_) : hilbert_im_raw;
            envelope_mv = std::sqrt(real_mv * real_mv + imag_mv * imag_mv);
            phase_rad   = std::atan2(imag_mv, real_mv);
            break;
        }

        case EstimatorType::kOscillTrack: {
            const EstimatorResult r = oscill_track_.processSample(input_mv);
            real_mv     = r.filtered_mv;
            imag_mv     = r.imag_mv;
            envelope_mv = r.envelope_mv;
            phase_rad   = r.phase_rad;
            gate_ok     = r.gate_ok;
            break;
        }

        case EstimatorType::kSspe: {
            const EstimatorResult r = sspe_.processSample(input_mv);
            real_mv     = r.filtered_mv;
            imag_mv     = r.imag_mv;
            envelope_mv = r.envelope_mv;
            phase_rad   = r.phase_rad;
            ci95_deg    = r.ci95_deg;
            gate_ok     = r.gate_ok;
            break;
        }

        case EstimatorType::kEcht: {
            const EstimatorResult r = echt_.processSample(input_mv);
            real_mv     = r.filtered_mv;
            imag_mv     = r.imag_mv;
            envelope_mv = r.envelope_mv;
            phase_rad   = r.phase_rad;
            gate_ok     = r.gate_ok;
            break;
        }
    }

    last_ci95_deg_ = ci95_deg;

    // Optional CFC / MVL pipeline (works identically regardless of active low-freq phase estimator)
    if (cfc_enabled_) {
        const float y_hfo = static_cast<float>(hfo_state_.process(hfo_coeffs_, x_in));

        hfo_hilbert_buf_[hfo_hilbert_idx_]                = y_hfo;
        hfo_hilbert_buf_[hfo_hilbert_idx_ + kHilbertTaps] = y_hfo;
        hfo_hilbert_idx_ = (hfo_hilbert_idx_ + 1U == kHilbertTaps) ? 0U : (hfo_hilbert_idx_ + 1U);

        const uint32_t hfo_newest = hfo_hilbert_idx_ + kHilbertTaps - 1U;
        float hfo_im_raw = 0.0f;
        for (uint32_t i = 0; i < kHilbertTaps; i += 2U) {
            hfo_im_raw += hilbert_coeffs_[i] * hfo_hilbert_buf_[hfo_newest - i];
        }

        const float hfo_re = hfo_hilbert_buf_[hfo_newest - kHilbertDelaySamples];
        const float hfo_im = (hfo_hilbert_gain_ > 0.001f) ? (hfo_im_raw / hfo_hilbert_gain_) : hfo_im_raw;
        cfc_hfo_env_mv_ = std::sqrt(hfo_re * hfo_re + hfo_im * hfo_im);

        if (envelope_mv > 0.001f) {
            const double inv_env = 1.0 / static_cast<double>(envelope_mv);
            const double a_hfo   = static_cast<double>(cfc_hfo_env_mv_);
            cfc_cos_sum_ += a_hfo * static_cast<double>(real_mv) * inv_env;
            cfc_sin_sum_ += a_hfo * static_cast<double>(imag_mv) * inv_env;
        }
        ++cfc_sample_count_;

        if (cfc_sample_count_ >= cfc_window_n_) {
            const double inv_n = 1.0 / static_cast<double>(cfc_window_n_);
            const double cs = cfc_cos_sum_ * inv_n;
            const double ss = cfc_sin_sum_ * inv_n;
            cfc_mvl_mv_       = static_cast<float>(std::sqrt(cs * cs + ss * ss));
            cfc_phase_rad_    = static_cast<float>(std::atan2(ss, cs));
            cfc_cos_sum_      = 0.0;
            cfc_sin_sum_      = 0.0;
            cfc_sample_count_ = 0;
        }
    }

    // Peak/phase detection & prediction delay queue (Mode 0) or envelope gate (Mode 1)
    const bool env_above = (envelope_mv > mag_threshold_mv_) && gate_ok;
    bool trigger_now = false;

    if (stim_mode_ == 0U) {
        float phase_err = phase_rad - phase_target_rad_;
        while (phase_err >  kPiF) phase_err -= k2PiF;
        while (phase_err < -kPiF) phase_err += k2PiF;

        const bool is_peak = env_above && (std::fabs(phase_err) < phase_threshold_rad_);

        for (uint8_t i = 0; i < pulse_q_count_; ++i) {
            const uint8_t qidx = static_cast<uint8_t>((pulse_q_tail_ + i) % kPulseQueueSize);
            if (pulse_queue_[qidx] > 0U) {
                --pulse_queue_[qidx];
            }
        }
        if (pulse_q_count_ > 0U && pulse_queue_[pulse_q_tail_] == 0U) {
            trigger_now = true;
            pulse_q_tail_ = static_cast<uint8_t>((pulse_q_tail_ + 1U) % kPulseQueueSize);
            --pulse_q_count_;
        }
        if (refractory_countdown_ > 0U) {
            --refractory_countdown_;
        }

        if (is_peak && !was_above_thr_ && refractory_countdown_ == 0U) {
            if (prediction_delay_ == 0U) {
                trigger_now = true;
            } else if (pulse_q_count_ < kPulseQueueSize) {
                pulse_queue_[pulse_q_head_] = prediction_delay_;
                pulse_q_head_ = static_cast<uint8_t>((pulse_q_head_ + 1U) % kPulseQueueSize);
                ++pulse_q_count_;
            }
            refractory_countdown_ = refractory_samples_;
        }
        was_above_thr_ = is_peak;
    } else {
        was_above_thr_ = env_above;
    }

    out.filtered_delayed_mv = real_mv;
    out.envelope_mv         = envelope_mv;
    out.phase_rad           = phase_rad;
    out.ci95_deg            = ci95_deg;
    out.hfo_envelope_mv     = cfc_hfo_env_mv_;
    out.mvl_mv              = cfc_mvl_mv_;
    out.mvl_phase_rad       = cfc_phase_rad_;
    out.trigger_phase_pulse = trigger_now;
    out.envelope_above_thr  = env_above;

    portEXIT_CRITICAL(&lock_);

    out.dsp_cycles = esp_cpu_get_cycle_count() - c0;
    return out;
}

} // namespace adbs
