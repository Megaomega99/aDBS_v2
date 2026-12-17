/**
 * @file phase_estimators.cpp
 * @brief Implementations of OscillTrack (McNamara 2022), SSPE (Wodeyar 2021),
 *        and exact FIR-reduced ecHT (Schreglmann 2021) for ESP32-S3 Core 1.
 */

#include "phase_estimators.hpp"

#include <cmath>
#include <complex>
#include <cstring>

namespace adbs {

namespace {
static constexpr double kPi      = 3.14159265358979323846;
static constexpr double kTwoPi   = 6.28318530717958647692;
static constexpr double kRad2Deg = 57.2957795130823208768;
static constexpr double kZ95     = 1.959963984540054; // Normal 97.5% quantile
} // namespace

// ============================================================================
// 1. OscillTrack (McNamara, Rothwell & Sharott, 2022)
// ============================================================================
OscillTrackEstimator::OscillTrackEstimator()
{
    configure(30.0, (kTwoPi * 10.0) / 5000.0, (kTwoPi * 0.5) / 5000.0, 5000.0);
}

void OscillTrackEstimator::configure(double center_freq_hz, double gain_g, double dc_gain, double fs_hz)
{
    if (gain_g > 1e-6 && gain_g < 1.0) {
        g_ = gain_g;
    }
    if (dc_gain >= 0.0 && dc_gain < 0.5) {
        g_dc_ = dc_gain;
    }
    setCenterFreq(center_freq_hz, fs_hz);
    reset();
}

void OscillTrackEstimator::setCenterFreq(double center_freq_hz, double fs_hz)
{
    const double w = kTwoPi * center_freq_hz / fs_hz;
    cos_w_ = std::cos(w);
    sin_w_ = std::sin(w);
}

void OscillTrackEstimator::reset()
{
    z_re_   = 0.0;
    z_im_   = 0.0;
    dc_est_ = 0.0;
    primed_ = false;
}

EstimatorResult OscillTrackEstimator::processSample(float input_mv)
{
    const double x = static_cast<double>(input_mv);
    if (!primed_) {
        dc_est_ = x;
        primed_ = true;
    }

    // 1. Complex rotation: z_pred = z[n-1] * exp(j * w0)
    const double zp_re = z_re_ * cos_w_ - z_im_ * sin_w_;
    const double zp_im = z_re_ * sin_w_ + z_im_ * cos_w_;

    // 2. Prediction error against DC-removed observation
    const double err = x - dc_est_ - zp_re;

    // 3. LMS updates: DC weight + complex oscillator state
    dc_est_ += g_dc_ * err;
    z_re_ = zp_re + g_ * err;
    z_im_ = zp_im;

    EstimatorResult res = {};
    res.filtered_mv = static_cast<float>(z_re_);
    res.imag_mv     = static_cast<float>(z_im_);
    res.envelope_mv = static_cast<float>(std::sqrt(z_re_ * z_re_ + z_im_ * z_im_));
    res.phase_rad   = static_cast<float>(std::atan2(z_im_, z_re_));
    res.ci95_deg    = 0.0f;
    res.gate_ok     = true;
    return res;
}

// ============================================================================
// 2. SSPE (Wodeyar et al., 2021) — Steady-state LTI Kalman + closed-form CI
// ============================================================================
SspeEstimator::SspeEstimator()
{
    configure(makeDefaultConfig(30.0, 10.0));
}

SspeConfig SspeEstimator::makeDefaultConfig(double center_freq_hz, double bandwidth_hz)
{
    // Analytical 3-oscillator default bank (slow 1/f drift + secondary rhythm + target beta)
    // at fs = 1000 Hz, solved with exact 6x6 Discrete Algebraic Riccati Equation iteration.
    // For optimal LFP-specific tracking, calibrate via EM in Python (POST /api/sspe/calibrate).
    SspeConfig cfg = {};
    cfg.n_osc       = 3U;
    cfg.target_idx  = 2U;
    cfg.ci_gate_deg = 0.0f; // Disabled by default so standard mV threshold governs until EM calibrated
    cfg.update_fs   = 1000.0;

    // Oscillator 0: slow drift (~1.5 Hz)
    cfg.osc[0].freq_hz = (center_freq_hz > 4.0) ? 1.5 : std::fmax(0.5, center_freq_hz * 0.4);
    cfg.osc[0].a       = 0.995;

    // Oscillator 1: confounding lower band (~8 Hz, or 2*fc if near 8 Hz)
    cfg.osc[1].freq_hz = (std::fabs(center_freq_hz - 8.0) > 4.0) ? 8.0 : ((center_freq_hz < 50.0) ? center_freq_hz * 2.0 : 10.0);
    cfg.osc[1].a       = 0.985;

    // Oscillator 2 (target): matched to center_freq_hz and bandwidth_hz
    const double a_t = std::fmin(0.996, std::fmax(0.85, std::exp(-kPi * bandwidth_hz / cfg.update_fs)));
    cfg.osc[2].freq_hz = center_freq_hz;
    cfg.osc[2].a       = a_t;

    // Exact 6x6 DARE fixed-point iteration (runs off-spinlock in ~0.2 ms once per configure)
    constexpr int D = 6;
    const double q_diag[3] = {2.0, 4.0, 25.0};
    const double sigma_r2  = 25.0;

    double Phi[D][D]{};
    double Q[D][D]{};
    double P[D][D]{};
    for (int j = 0; j < 3; ++j) {
        const double w = kTwoPi * cfg.osc[j].freq_hz / cfg.update_fs;
        const double c = std::cos(w);
        const double s = std::sin(w);
        const double a = cfg.osc[j].a;
        const int i = 2 * j;
        Phi[i][i]         =  a * c;
        Phi[i][i + 1]     = -a * s;
        Phi[i + 1][i]     =  a * s;
        Phi[i + 1][i + 1] =  a * c;
        Q[i][i]           = q_diag[j];
        Q[i + 1][i + 1]   = q_diag[j];
        P[i][i]           = 10.0;
        P[i + 1][i + 1]   = 10.0;
    }

    double K[D]{};
    double P_post[D][D]{};
    for (int iter = 0; iter < 250; ++iter) {
        double tmp[D][D]{};
        double P_pred[D][D]{};
        for (int r = 0; r < D; ++r) {
            for (int c = 0; c < D; ++c) {
                double acc = 0.0;
                for (int k = 0; k < D; ++k) acc += Phi[r][k] * P[k][c];
                tmp[r][c] = acc;
            }
        }
        for (int r = 0; r < D; ++r) {
            for (int c = 0; c < D; ++c) {
                double acc = Q[r][c];
                for (int k = 0; k < D; ++k) acc += tmp[r][k] * Phi[c][k];
                P_pred[r][c] = acc;
            }
        }

        double Pm[D]{};
        for (int r = 0; r < D; ++r) {
            Pm[r] = P_pred[r][0] + P_pred[r][2] + P_pred[r][4];
        }
        const double S = (Pm[0] + Pm[2] + Pm[4]) + sigma_r2;
        const double inv_S = 1.0 / S;
        double max_dk = 0.0;
        for (int r = 0; r < D; ++r) {
            const double kn = Pm[r] * inv_S;
            max_dk = std::fmax(max_dk, std::fabs(kn - K[r]));
            K[r] = kn;
        }
        for (int r = 0; r < D; ++r) {
            for (int c = 0; c < D; ++c) {
                P_post[r][c] = P_pred[r][c] - K[r] * Pm[c];
            }
        }
        for (int r = 0; r < D; ++r) {
            for (int c = 0; c < D; ++c) {
                P[r][c] = 0.5 * (P_post[r][c] + P_post[c][r]);
            }
        }
        if (iter > 20 && max_dk < 1e-10) {
            break;
        }
    }

    for (int j = 0; j < 3; ++j) {
        cfg.osc[j].k_re = K[2 * j];
        cfg.osc[j].k_im = K[2 * j + 1];
    }
    cfg.p00 = P[4][4];
    cfg.p01 = P[4][5];
    cfg.p11 = P[5][5];
    return cfg;
}

bool SspeEstimator::configure(const SspeConfig &cfg)
{
    if (cfg.n_osc == 0U || cfg.n_osc > kSspeMaxOsc || cfg.target_idx >= cfg.n_osc) {
        return false;
    }
    if (!std::isfinite(cfg.p00) || !std::isfinite(cfg.p01) || !std::isfinite(cfg.p11) ||
        cfg.p00 <= 0.0 || cfg.p11 <= 0.0 || (cfg.p00 * cfg.p11 - cfg.p01 * cfg.p01) <= 0.0) {
        return false;
    }
    for (uint8_t j = 0; j < cfg.n_osc; ++j) {
        const auto &o = cfg.osc[j];
        if (!std::isfinite(o.a) || o.a <= 0.0 || o.a >= 1.0 ||
            !std::isfinite(o.freq_hz) || o.freq_hz <= 0.0 || o.freq_hz >= cfg.update_fs * 0.5 ||
            !std::isfinite(o.k_re) || !std::isfinite(o.k_im)) {
            return false;
        }
    }

    cfg_ = cfg;
    for (uint8_t j = 0; j < cfg_.n_osc; ++j) {
        const double w = kTwoPi * cfg_.osc[j].freq_hz / cfg_.update_fs;
        cos_w_[j] = std::cos(w);
        sin_w_[j] = std::sin(w);
    }
    const double w_sub = (kTwoPi * cfg_.osc[cfg_.target_idx].freq_hz) / (cfg_.update_fs * static_cast<double>(kDecim));
    cos_sub_ = std::cos(w_sub);
    sin_sub_ = std::sin(w_sub);
    // 5:1 boxcar average over samples [n-4..n] is centered 2.0 sub-steps earlier (0.40 ms)
    const double w_dec = 0.5 * static_cast<double>(kDecim - 1U) * w_sub;
    cos_dec_ = std::cos(w_dec);
    sin_dec_ = std::sin(w_dec);

    reset();
    return true;
}

void SspeEstimator::reset()
{
    std::memset(x_re_, 0, sizeof(x_re_));
    std::memset(x_im_, 0, sizeof(x_im_));
    disp_re_      = 0.0;
    disp_im_      = 0.0;
    decim_accum_  = 0.0;
    decim_count_  = 0U;
    dc_est_       = 0.0;
    primed_       = false;
    last_ci95_deg_= 180.0f;
}

EstimatorResult SspeEstimator::processSample(float input_mv)
{
    decim_accum_ += static_cast<double>(input_mv);

    if (++decim_count_ >= kDecim) {
        const double y_raw = decim_accum_ / static_cast<double>(kDecim);
        decim_accum_ = 0.0;
        decim_count_ = 0U;

        // Remove static DC offset (e.g., 800 mV ADC bias) slowly (~0.15 Hz)
        if (!primed_) {
            dc_est_ = y_raw;
            primed_ = true;
        } else {
            dc_est_ += 0.001 * (y_raw - dc_est_);
        }
        const double y = y_raw - dc_est_;

        // 1. Prediction step for all J oscillators: x_pred_j = a_j * O(w_j) * x_{t-1,j}
        double pred_re[kSspeMaxOsc];
        double pred_im[kSspeMaxOsc];
        double y_hat = 0.0;

        for (uint8_t j = 0; j < cfg_.n_osc; ++j) {
            const double a = cfg_.osc[j].a;
            pred_re[j] = a * (x_re_[j] * cos_w_[j] - x_im_[j] * sin_w_[j]);
            pred_im[j] = a * (x_re_[j] * sin_w_[j] + x_im_[j] * cos_w_[j]);
            y_hat += pred_re[j];
        }

        // 2. Innovation & coupled steady-state Kalman update: x_t = x_pred + K_inf * (y - M*x_pred)
        const double innov = y - y_hat;
        for (uint8_t j = 0; j < cfg_.n_osc; ++j) {
            x_re_[j] = pred_re[j] + cfg_.osc[j].k_re * innov;
            x_im_[j] = pred_im[j] + cfg_.osc[j].k_im * innov;
        }

        // Compensate deterministic 5:1 boxcar decimation delay (+2.0 sub-steps = +0.40 ms)
        const double tr = x_re_[cfg_.target_idx];
        const double ti = x_im_[cfg_.target_idx];
        disp_re_ = tr * cos_dec_ - ti * sin_dec_;
        disp_im_ = tr * sin_dec_ + ti * cos_dec_;
    } else {
        // Sub-millisecond phase propagation on intermediate 5 kHz ticks (200 us grid)
        const double nr = disp_re_ * cos_sub_ - disp_im_ * sin_sub_;
        const double ni = disp_re_ * sin_sub_ + disp_im_ * cos_sub_;
        disp_re_ = nr;
        disp_im_ = ni;
    }

    const double r2 = disp_re_ * disp_re_ + disp_im_ * disp_im_;
    const double r  = std::sqrt(r2);

    // Closed-form tangential 95% credible interval width from 2x2 P_inf:
    //   u_perp = [-x_im / r, x_re / r]
    //   sigma_phi^2 = (u_perp^T * P_inf * u_perp) / r^2
    //   CI_95% = 2 * 1.96 * sigma_phi (in degrees), clamped to [0, 360]
    float ci95_deg = 360.0f;
    if (r2 > 1e-6) {
        const double inv_r = 1.0 / r;
        const double ux = -disp_im_ * inv_r;
        const double uy =  disp_re_ * inv_r;
        const double var_perp = ux * (cfg_.p00 * ux + cfg_.p01 * uy)
                              + uy * (cfg_.p01 * ux + cfg_.p11 * uy);
        const double sigma_rad = std::sqrt(std::fmax(0.0, var_perp) / r2);
        const double width_deg = 2.0 * kZ95 * sigma_rad * kRad2Deg;
        ci95_deg = static_cast<float>(std::fmin(360.0, width_deg));
    }
    last_ci95_deg_ = ci95_deg;

    EstimatorResult res = {};
    res.filtered_mv = static_cast<float>(disp_re_);
    res.imag_mv     = static_cast<float>(disp_im_);
    res.envelope_mv = static_cast<float>(r);
    res.phase_rad   = static_cast<float>(std::atan2(disp_im_, disp_re_));
    res.ci95_deg    = ci95_deg;
    res.gate_ok     = (cfg_.ci_gate_deg <= 0.0f) || (ci95_deg < cfg_.ci_gate_deg);
    return res;
}

// ============================================================================
// 3. ecHT (Schreglmann et al., 2021) — exact 128-tap complex FIR @ 500 Hz
// ============================================================================
namespace {

/**
 * @brief Evaluate the exact frequency response H(e^{j*omega}) of a 2nd-order
 *        causal Butterworth bandpass filter (matching scipy.signal.butter(2, [fl, fh], 'band'))
 *        via direct analog prototype -> LP-to-BP -> bilinear transform in complex<double>.
 *
 * For a 2nd-order Butterworth LP prototype, poles are:
 *   p0 = exp(j * 3*pi/4), p1 = exp(j * 5*pi/4)
 * Analog prewarped cutoffs:
 *   W1 = 2*fs*tan(pi*fl/fs), W2 = 2*fs*tan(pi*fh/fs), W0 = sqrt(W1*W2), B = W2 - W1
 * Evaluating directly on the bilinear axis s(w) = 2*fs * j * tan(w / 2):
 *   H_LP(s_bp) = 1 / ((s_bp - p0)*(s_bp - p1)),  s_bp = (s^2 + W0^2) / (B * s)
 * This matches scipy.signal.butter(2, [fl, fh], 'band') + freqz(b, a, whole=True)
 * to machine precision (~1e-15) without polynomial expansion rounding errors!
 */
std::complex<double> evalButter2Bandpass(double omega_rad, double fl_hz, double fh_hz, double fs_hz)
{
    // DC (omega=0) and Nyquist (omega=pi) have exact transmission zeros in a bandpass
    if (std::fabs(omega_rad) < 1e-12 || std::fabs(omega_rad - kPi) < 1e-12 || std::fabs(omega_rad - kTwoPi) < 1e-12) {
        return std::complex<double>(0.0, 0.0);
    }
    const double w1 = 2.0 * fs_hz * std::tan(kPi * fl_hz / fs_hz);
    const double w2 = 2.0 * fs_hz * std::tan(kPi * fh_hz / fs_hz);
    const double w0_sq = w1 * w2;
    const double bw_a  = w2 - w1;

    // Bilinear map of z = exp(j*omega): s = j * 2 * fs * tan(omega / 2)
    const double W = 2.0 * fs_hz * std::tan(0.5 * omega_rad);
    const std::complex<double> s(0.0, W);

    // Analog LP-to-BP transformation: s_lp = (s^2 + w0^2) / (B * s) = j * (W^2 - w0^2) / (B * W)
    const std::complex<double> s_lp = (s * s + w0_sq) / (bw_a * s);

    // 2nd-order normalized Butterworth LP transfer function: 1 / (s_lp^2 + sqrt(2)*s_lp + 1)
    static constexpr double kSqrt2 = 1.4142135623730950488;
    const std::complex<double> denom = s_lp * s_lp + kSqrt2 * s_lp + 1.0;
    return 1.0 / denom;
}

} // namespace

EchtEstimator::EchtEstimator()
{
    configure(30.0, 15.0, 0.0f);
}

bool EchtEstimator::configure(double center_freq_hz, double bandwidth_hz, float min_amp_mv)
{
    const double half_bw = 0.5 * bandwidth_hz;
    const double fl = center_freq_hz - half_bw;
    const double fh = center_freq_hz + half_bw;
    if (fl <= 0.5 || fh >= (kEchtFsHz * 0.5 - 1.0) || bandwidth_hz <= 0.5) {
        return false;
    }

    center_freq_hz_ = center_freq_hz;
    bandwidth_hz_   = bandwidth_hz;
    min_amp_mv_     = (min_amp_mv > 0.0f) ? min_amp_mv : 0.0f;

    // Build masked analytic spectrum M[k] = h_analytic[k] * H_butter2(2*pi*k/N) on whole circle
    std::complex<double> M[kWindowLen];
    for (uint32_t k = 0; k < kWindowLen; ++k) {
        double h_ana = 0.0;
        if (k == 0U || k == kWindowLen / 2U) {
            h_ana = 1.0;
        } else if (k < kWindowLen / 2U) {
            h_ana = 2.0;
        }
        if (h_ana == 0.0) {
            M[k] = std::complex<double>(0.0, 0.0);
        } else {
            const double omega = kTwoPi * static_cast<double>(k) / static_cast<double>(kWindowLen);
            M[k] = h_ana * evalButter2Bandpass(omega, fl, fh, kEchtFsHz);
        }
    }

    // Exact inverse DFT to obtain the 128 complex FIR weights for z[-1]:
    //   h_imp[m] = (1/N) * sum_{k=0}^{N-1} M[k] * exp(+j * 2*pi*k*m / N)
    //   w_fir[lag] = h_imp[lag] multiplies x[newest - lag]
    // Note: in z[-1] = sum_{n=0}^{N-1} x[n] * h_imp[(N - 1 - n) mod N],
    // lag = N - 1 - n runs from 0 (newest sample) to N - 1 (oldest sample)!
    const double inv_n = 1.0 / static_cast<double>(kWindowLen);
    for (uint32_t lag = 0; lag < kWindowLen; ++lag) {
        std::complex<double> acc(0.0, 0.0);
        for (uint32_t k = 1; k < kWindowLen / 2U; ++k) {
            const double ang = kTwoPi * static_cast<double>(k * lag) * inv_n;
            acc += M[k] * std::complex<double>(std::cos(ang), std::sin(ang));
        }
        acc *= inv_n;
        w_re_[lag] = static_cast<float>(acc.real());
        w_im_[lag] = static_cast<float>(acc.imag());
    }

    const double w_sub = kTwoPi * center_freq_hz_ / (kEchtFsHz * static_cast<double>(kDecim));
    cos_sub_ = static_cast<float>(std::cos(w_sub));
    sin_sub_ = static_cast<float>(std::sin(w_sub));
    // 10:1 boxcar average over samples [n-9..n] is centered 4.5 sub-steps earlier (0.90 ms)
    const double w_dec = 0.5 * static_cast<double>(kDecim - 1U) * w_sub;
    cos_dec_ = static_cast<float>(std::cos(w_dec));
    sin_dec_ = static_cast<float>(std::sin(w_dec));

    reset();
    return true;
}

void EchtEstimator::reset()
{
    std::memset(ring_, 0, sizeof(ring_));
    ring_idx_    = 0U;
    decim_accum_ = 0.0f;
    decim_count_ = 0U;
    cur_re_      = 0.0f;
    cur_im_      = 0.0f;
    dc_est_      = 0.0f;
    primed_      = false;
}

EstimatorResult EchtEstimator::processSample(float input_mv)
{
    decim_accum_ += input_mv;

    if (++decim_count_ >= kDecim) {
        const float y_raw = decim_accum_ / static_cast<float>(kDecim);
        decim_accum_ = 0.0f;
        decim_count_ = 0U;

        if (!primed_) {
            dc_est_ = y_raw;
            primed_ = true;
        } else {
            dc_est_ += 0.002f * (y_raw - dc_est_);
        }
        const float y = y_raw - dc_est_;

        // Push into doubled flat delay line at 500 Hz
        ring_[ring_idx_]              = y;
        ring_[ring_idx_ + kWindowLen] = y;
        ring_idx_ = (ring_idx_ + 1U == kWindowLen) ? 0U : (ring_idx_ + 1U);

        // Zero-branch 128-tap complex FIR dot product (exact ecHT endpoint z[-1])
        const uint32_t newest = ring_idx_ + kWindowLen - 1U;
        float re = 0.0f;
        float im = 0.0f;
        for (uint32_t lag = 0; lag < kWindowLen; ++lag) {
            const float x = ring_[newest - lag];
            re += w_re_[lag] * x;
            im += w_im_[lag] * x;
        }
        // Compensate deterministic 10:1 boxcar decimation delay (+4.5 sub-steps = +0.90 ms)
        cur_re_ = re * cos_dec_ - im * sin_dec_;
        cur_im_ = re * sin_dec_ + im * cos_dec_;
    } else {
        // Sub-2ms phase rotation on 5 kHz ticks
        const float nr = cur_re_ * cos_sub_ - cur_im_ * sin_sub_;
        const float ni = cur_re_ * sin_sub_ + cur_im_ * cos_sub_;
        cur_re_ = nr;
        cur_im_ = ni;
    }

    const float env = std::sqrt(cur_re_ * cur_re_ + cur_im_ * cur_im_);
    EstimatorResult res = {};
    res.filtered_mv = cur_re_;
    res.imag_mv     = cur_im_;
    res.envelope_mv = env;
    res.phase_rad   = std::atan2(cur_im_, cur_re_);
    res.ci95_deg    = 0.0f;
    res.gate_ok     = (min_amp_mv_ <= 0.0f) || (env >= min_amp_mv_);
    return res;
}

} // namespace adbs
