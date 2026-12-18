/**
 * @file usb_protocol.cpp
 * @brief Core 0 USB-Serial-JTAG binary streaming + ASCII command handler.
 */

#include "usb_protocol.hpp"

#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "driver/usb_serial_jtag.h"
#include "esp_log.h"
#include "esp_timer.h"

namespace adbs {

namespace {

static const char *TAG = "usb_proto";

inline void writeU32Le(uint8_t *dst, uint32_t v)
{
    dst[0] = static_cast<uint8_t>(v & 0xFFU);
    dst[1] = static_cast<uint8_t>((v >> 8) & 0xFFU);
    dst[2] = static_cast<uint8_t>((v >> 16) & 0xFFU);
    dst[3] = static_cast<uint8_t>((v >> 24) & 0xFFU);
}

inline void writeF32Le(uint8_t *dst, float v)
{
    uint32_t bits = 0;
    std::memcpy(&bits, &v, sizeof(bits));
    writeU32Le(dst, bits);
}

bool parseDoubleToken(char **saveptr, double *out)
{
    char *tok = strtok_r(nullptr, ",", saveptr);
    if (!tok || *tok == '\0') {
        return false;
    }
    char *endptr = nullptr;
    const double val = std::strtod(tok, &endptr);
    if (endptr == tok || !std::isfinite(val)) {
        return false;
    }
    *out = val;
    return true;
}

bool parseIntToken(char **saveptr, int *out)
{
    char *tok = strtok_r(nullptr, ",", saveptr);
    if (!tok || *tok == '\0') {
        return false;
    }
    char *endptr = nullptr;
    const long val = std::strtol(tok, &endptr, 10);
    if (endptr == tok) {
        return false;
    }
    *out = static_cast<int>(val);
    return true;
}

} // namespace

UsbProtocol::~UsbProtocol()
{
    deinit();
}

esp_err_t UsbProtocol::init(DspPipeline *dsp, PulseGen *pulse_gen)
{
    if (initialized_) {
        return ESP_ERR_INVALID_STATE;
    }
    if (!dsp || !pulse_gen) {
        return ESP_ERR_INVALID_ARG;
    }

    dsp_       = dsp;
    pulse_gen_ = pulse_gen;

    usb_serial_jtag_driver_config_t usj_cfg = {};
    usj_cfg.tx_buffer_size = 4096U;
    usj_cfg.rx_buffer_size = 1024U;

    esp_err_t err = usb_serial_jtag_driver_install(&usj_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "usb_serial_jtag_driver_install failed (err=0x%x)", err);
        return err;
    }

    tx_stream_ = xStreamBufferCreateStatic(
        sizeof(tx_stream_storage_) - 1U,
        kPacketTotalLen,
        tx_stream_storage_,
        &tx_stream_struct_);
    if (tx_stream_ == nullptr) {
        usb_serial_jtag_driver_uninstall();
        return ESP_ERR_NO_MEM;
    }

    cmd_len_               = 0;
    command_mode_until_us_ = 0;
    packets_sent_          = 0;
    packets_dropped_       = 0;
    commands_processed_    = 0;
    initialized_           = true;

    ESP_LOGI(TAG, "USB-Serial-JTAG data channel ready on Core 0 (36-byte v2 packet @ 1000 Hz, calibrated mV)");
    return ESP_OK;
}

esp_err_t UsbProtocol::start()
{
    if (!initialized_ || running_) {
        return ESP_ERR_INVALID_STATE;
    }
    running_ = true;
    BaseType_t ok = xTaskCreatePinnedToCore(
        &UsbProtocol::ioTaskEntry,
        "adbs_usb_io",
        kIoTaskStackBytes,
        this,
        6, // Core 0 medium priority; never preempts Core 1 RT DSP
        &io_task_handle_,
        0);
    if (ok != pdPASS || io_task_handle_ == nullptr) {
        running_ = false;
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}

void UsbProtocol::stop()
{
    if (!running_) {
        return;
    }
    running_ = false;
    vTaskDelay(pdMS_TO_TICKS(20));
    io_task_handle_ = nullptr;
}

void UsbProtocol::deinit()
{
    if (running_) {
        stop();
    }
    if (tx_stream_ != nullptr) {
        vStreamBufferDelete(tx_stream_);
        tx_stream_ = nullptr;
    }
    if (initialized_) {
        usb_serial_jtag_driver_uninstall();
        initialized_ = false;
    }
}

bool UsbProtocol::isCommandModeActive() const
{
    const int64_t until_us = command_mode_until_us_;
    return (until_us > 0) && (esp_timer_get_time() < until_us);
}

void UsbProtocol::packTelemetry(const TelemetryPacketV2 &pkt, uint8_t out[kPacketTotalLen])
{
    out[0] = 0xAAU;
    out[1] = 0x55U;
    writeU32Le(&out[2],  pkt.sample_index);
    writeF32Le(&out[6],  pkt.raw_mv);
    writeF32Le(&out[10], pkt.filtered_mv);
    writeF32Le(&out[14], pkt.envelope_mv);
    writeF32Le(&out[18], pkt.phase_rad);
    out[22] = pkt.pulse_flag ? 1U : 0U;
    writeF32Le(&out[23], pkt.hfo_env_mv);
    writeF32Le(&out[27], pkt.mvl_mv);
    writeF32Le(&out[31], pkt.mvl_phase_rad);

    uint8_t crc = 0U;
    for (uint32_t i = 2U; i < kPacketTotalLen - 1U; ++i) {
        crc ^= out[i];
    }
    out[kPacketTotalLen - 1U] = crc;
}

void UsbProtocol::enqueuePacket(const TelemetryPacketV2 &pkt)
{
    if (!initialized_ || !running_ || tx_stream_ == nullptr) {
        return;
    }
    // Pause binary emission during ASCII command replies while Core 1 keeps the
    // 1000 Hz sample_index timebase advancing monotonically.
    if (isCommandModeActive()) {
        return;
    }
    // Avoid filling queue if native USB port is unplugged
    if (!usb_serial_jtag_is_connected()) {
        return;
    }

    uint8_t raw[kPacketTotalLen];
    packTelemetry(pkt, raw);

    // Non-blocking send (0 ticks): Core 1 must NEVER wait on USB/Core 0.
    const size_t written = xStreamBufferSend(tx_stream_, raw, kPacketTotalLen, 0);
    if (written != kPacketTotalLen) {
        packets_dropped_ = packets_dropped_ + 1U;
    }
}

UsbProtocolStats UsbProtocol::getStats() const
{
    UsbProtocolStats st = {};
    st.usb_connected      = initialized_ && usb_serial_jtag_is_connected();
    st.packets_sent       = packets_sent_;
    st.packets_dropped    = packets_dropped_;
    st.commands_processed = commands_processed_;
    return st;
}

void UsbProtocol::updatePerfTelemetry(const PerfTelemetry &perf)
{
    perf_telemetry_ = perf;
}

void UsbProtocol::sendLine(const char *text)
{
    if (!text) {
        return;
    }
    // Leading CRLF terminates any preceding binary packet bytes in the host RX
    // buffer so readline() sees a clean ASCII response line free of 0xAA 0x55.
    const char crlf[2] = {'\r', '\n'};
    usb_serial_jtag_write_bytes(crlf, 2, pdMS_TO_TICKS(50));
    const size_t len = std::strlen(text);
    if (len > 0U) {
        usb_serial_jtag_write_bytes(text, len, pdMS_TO_TICKS(50));
    }
    usb_serial_jtag_write_bytes(crlf, 2, pdMS_TO_TICKS(50));
}

void UsbProtocol::ioTaskEntry(void *arg)
{
    auto *self = static_cast<UsbProtocol *>(arg);
    self->ioTaskLoop();
    vTaskDelete(nullptr);
}

void UsbProtocol::ioTaskLoop()
{
    // Batch up to 8 packets (288 B) per USB write to reduce USB packet overhead
    uint8_t tx_batch[kPacketTotalLen * 8U];

    while (running_) {
        // 1. Always service incoming ASCII commands first
        pollRxCommands();

        // 2. Drain queued binary packets from Core 1
        const size_t n = xStreamBufferReceive(tx_stream_, tx_batch, sizeof(tx_batch), pdMS_TO_TICKS(2));
        if (n > 0U && usb_serial_jtag_is_connected() && !isCommandModeActive()) {
            // Non-blocking write: if host has not opened /dev/ttyACM0 yet,
            // drop cleanly instead of stalling command polling.
            const int sent = usb_serial_jtag_write_bytes(tx_batch, n, 0);
            if (sent == static_cast<int>(n)) {
                packets_sent_ = packets_sent_ + static_cast<uint32_t>(n / kPacketTotalLen);
            } else {
                const uint32_t sent_pkts = (sent > 0) ? (static_cast<uint32_t>(sent) / kPacketTotalLen) : 0U;
                const uint32_t tot_pkts  = static_cast<uint32_t>(n / kPacketTotalLen);
                packets_sent_    = packets_sent_ + sent_pkts;
                packets_dropped_ = packets_dropped_ + (tot_pkts - sent_pkts);
            }
        }
    }
}

void UsbProtocol::pollRxCommands()
{
    uint8_t rx_chunk[64];
    const int64_t cmd_window_us = static_cast<int64_t>(kCommandModeDurationMs) * 1000LL;

    // Drain all available 64-byte USB Full-Speed RX packets in one pass so long
    // commands (>64 B like SET_ALL / SET_CFC) never split across TX batches.
    int nread = 0;
    while ((nread = usb_serial_jtag_read_bytes(rx_chunk, sizeof(rx_chunk), 0)) > 0) {
        const int64_t now_us = esp_timer_get_time();
        for (int i = 0; i < nread; ++i) {
            const char c = static_cast<char>(rx_chunk[i]);
            if (c == '\n' || c == '\r') {
                if (cmd_len_ > 0U) {
                    cmd_buf_[cmd_len_] = '\0';
                    command_mode_until_us_ = esp_timer_get_time() + cmd_window_us;
                    processCommand(cmd_buf_);
                    cmd_len_ = 0;
                }
            } else if (c >= 32 && c <= 126) {
                if (cmd_len_ == 0U) {
                    if (c == 'S' || c == 'G' || c == 'R') {
                        cmd_buf_[cmd_len_++] = c;
                        command_mode_until_us_ = now_us + cmd_window_us;
                    }
                } else {
                    if (cmd_len_ < kCmdBufferSize - 1U) {
                        cmd_buf_[cmd_len_++] = c;
                    } else {
                        cmd_len_ = 0;
                        command_mode_until_us_ = esp_timer_get_time() + cmd_window_us;
                        sendLine("ERROR:BUFFER_OVERFLOW");
                    }
                }
            } else {
                if (cmd_len_ > 0U) {
                    cmd_len_ = 0;
                    command_mode_until_us_ = esp_timer_get_time() + cmd_window_us;
                }
            }
        }
    }
}

void UsbProtocol::processCommand(char *cmd)
{
    while (*cmd == ' ' || *cmd == '\t') {
        ++cmd;
    }
    size_t len = std::strlen(cmd);
    while (len > 0U && (cmd[len - 1U] == ' ' || cmd[len - 1U] == '\t')) {
        cmd[--len] = '\0';
    }

    commands_processed_ = commands_processed_ + 1U;
    char reply[384];

    // RESET
    if (std::strcmp(cmd, "RESET") == 0) {
        dsp_->restoreDefaults();
        pulse_gen_->setMode(0);
        const DspStatus st = dsp_->getStatus();
        std::snprintf(reply, sizeof(reply), "OK:DEFAULT_RESTORED:HILBERT_GAIN=%.4f", st.hilbert_gain);
        sendLine(reply);
        return;
    }

    // GET_INFO (hardware & protocol v2 metadata)
    if (std::strcmp(cmd, "GET_INFO") == 0) {
        std::snprintf(reply, sizeof(reply),
                      "INFO:MCU=ESP32-S3,FW=aDBS_2.0v,FS=%.1f,STREAM_FS=%.1f,DECIM=%lu,HILBERT_TAPS=%lu,PACKET_LEN=%lu,UNITS=mV,ESTIMATORS=HILBERT127|OSCILLTRACK|SSPE|ECHT",
                      kDspSampleRateHz, kStreamSampleRateHz,
                      static_cast<unsigned long>(kStreamDecimation),
                      static_cast<unsigned long>(kHilbertTaps),
                      static_cast<unsigned long>(kPacketTotalLen));
        sendLine(reply);
        return;
    }

    // GET_PERF (latest 1-second Core 1 real-time cycle benchmark snapshot)
    if (std::strcmp(cmd, "GET_PERF") == 0) {
        const PerfTelemetry p = perf_telemetry_;
        const EstimatorStatus est = dsp_->getEstimatorStatus();
        const float cpu_pct = ((p.acq_avg_us + p.dsp_avg_us) / 200.0f) * 100.0f;
        std::snprintf(reply, sizeof(reply),
                      "PERF:WIN=%lu,FS=%.2f,ACQ_AVG=%.2f,ACQ_MAX=%.2f,DSP_AVG=%.2f,DSP_MAX=%.2f,CPU_PCT=%.2f,EST=%s,OVF=%lu",
                      static_cast<unsigned long>(p.window_id),
                      p.eff_fs_hz,
                      p.acq_avg_us, p.acq_max_us,
                      p.dsp_avg_us, p.dsp_max_us,
                      cpu_pct,
                      estimatorName(est.type),
                      static_cast<unsigned long>(p.pool_overflows));
        sendLine(reply);
        return;
    }

    // GET_ESTIMATOR (active phase estimator metadata & tuning parameters)
    if (std::strcmp(cmd, "GET_ESTIMATOR") == 0) {
        const EstimatorStatus est = dsp_->getEstimatorStatus();
        std::snprintf(reply, sizeof(reply),
                      "ESTIMATOR:%u,%s,%.2f,%.2f,%.8g,%.8g,%.2f,%.2f",
                      static_cast<unsigned>(est.type),
                      estimatorName(est.type),
                      est.last_ci95_deg,
                      est.sspe_ci_gate_deg,
                      est.oscill_gain_g,
                      est.oscill_dc_gain,
                      est.echt_fc_hz,
                      est.echt_bw_hz);
        sendLine(reply);
        return;
    }

    // GET_STATUS (17 fields matching v1 positional contract, double coeffs + mV thresholds)
    if (std::strcmp(cmd, "GET_STATUS") == 0) {
        const DspStatus st = dsp_->getStatus();
        std::snprintf(reply, sizeof(reply),
                      "STATUS:%.10g,%.10g,%.10g,%.10g,%.10g,%.4f,%.5f,%u,%.4f,%.4f,%d,%lu,%.4f,%.4f,%u,%.2f,%u",
                      st.beta_coeffs.b0, st.beta_coeffs.b1, st.beta_coeffs.b2,
                      st.beta_coeffs.a1, st.beta_coeffs.a2,
                      st.mag_threshold_mv, st.phase_threshold_rad,
                      static_cast<unsigned>(st.prediction_delay),
                      st.hilbert_gain, st.phase_target_rad,
                      st.cfc_enabled ? 1 : 0,
                      static_cast<unsigned long>(st.cfc_window_n),
                      st.cfc_mvl_mv, st.cfc_phase_rad,
                      static_cast<unsigned>(st.stim_mode),
                      st.center_freq_hz,
                      static_cast<unsigned>(st.refractory_samples));
        sendLine(reply);
        return;
    }

    // SET_FILTER explicitly retired (cannot recompute hilbert_gain & refractory without center_freq)
    if (std::strncmp(cmd, "SET_FILTER:", 11) == 0) {
        sendLine("ERROR:SET_FILTER_RETIRED:USE_SET_ALL");
        return;
    }

    // SET_ALL:b0,b1,b2,a1,a2,mag_mv,phase_rad,delay,center_freq[,phase_target]
    if (std::strncmp(cmd, "SET_ALL:", 8) == 0) {
        char *saveptr = nullptr;
        char *params = cmd + 8;
        char *first = strtok_r(params, ",", &saveptr);
        if (!first) { sendLine("ERROR:INVALID_ALL_PARAMS:0"); return; }

        char *endp = nullptr;
        BiquadCoeffs beta = {};
        beta.b0 = std::strtod(first, &endp);
        if (endp == first || !std::isfinite(beta.b0)) { sendLine("ERROR:INVALID_ALL_PARAMS:0"); return; }
        if (!parseDoubleToken(&saveptr, &beta.b1)) { sendLine("ERROR:INVALID_ALL_PARAMS:1"); return; }
        if (!parseDoubleToken(&saveptr, &beta.b2)) { sendLine("ERROR:INVALID_ALL_PARAMS:2"); return; }
        if (!parseDoubleToken(&saveptr, &beta.a1)) { sendLine("ERROR:INVALID_ALL_PARAMS:3"); return; }
        if (!parseDoubleToken(&saveptr, &beta.a2)) { sendLine("ERROR:INVALID_ALL_PARAMS:4"); return; }

        double mag_mv = 0.0, phase_rad = 0.0, center_freq = 0.0, phase_target = 0.0;
        int delay = 0;
        if (!parseDoubleToken(&saveptr, &mag_mv))      { sendLine("ERROR:INVALID_ALL_PARAMS:5"); return; }
        if (!parseDoubleToken(&saveptr, &phase_rad))   { sendLine("ERROR:INVALID_ALL_PARAMS:6"); return; }
        if (!parseIntToken(&saveptr, &delay))          { sendLine("ERROR:INVALID_ALL_PARAMS:7"); return; }
        if (!parseDoubleToken(&saveptr, &center_freq)) { sendLine("ERROR:INVALID_ALL_PARAMS:8"); return; }

        // Optional 10th field: phase_target (default 0.0)
        char *opt_tok = strtok_r(nullptr, ",", &saveptr);
        if (opt_tok && *opt_tok != '\0') {
            char *opt_end = nullptr;
            phase_target = std::strtod(opt_tok, &opt_end);
            if (opt_end == opt_tok || !std::isfinite(phase_target)) {
                sendLine("ERROR:PHASE_TARGET_OUT_OF_RANGE");
                return;
            }
        }

        const char *err = dsp_->applySetAll(beta,
                                            static_cast<float>(mag_mv),
                                            static_cast<float>(phase_rad),
                                            delay,
                                            static_cast<float>(center_freq),
                                            static_cast<float>(phase_target));
        if (err != nullptr) {
            sendLine(err);
            return;
        }
        const DspStatus st = dsp_->getStatus();
        std::snprintf(reply, sizeof(reply), "OK:ALL_SET:HILBERT_GAIN=%.4f:REFRACTORY=%u",
                      st.hilbert_gain, static_cast<unsigned>(st.refractory_samples));
        sendLine(reply);
        return;
    }

    // SET_CFC:enabled,window_N,hfo_b0,hfo_b1,hfo_b2,hfo_a1,hfo_a2,hfo_center_freq
    if (std::strncmp(cmd, "SET_CFC:", 8) == 0) {
        char *saveptr = nullptr;
        char *first = strtok_r(cmd + 8, ",", &saveptr);
        if (!first) { sendLine("ERROR:INVALID_CFC_PARAMS:0"); return; }

        char *endp = nullptr;
        const int enabled_int = static_cast<int>(std::strtol(first, &endp, 10));
        if (endp == first) { sendLine("ERROR:INVALID_CFC_PARAMS:0"); return; }
        if (enabled_int != 0 && enabled_int != 1) {
            sendLine("ERROR:CFC_ENABLED_MUST_BE_0_OR_1");
            return;
        }

        int window_n = 0;
        BiquadCoeffs hfo = {};
        double hfo_center = 0.0;
        if (!parseIntToken(&saveptr, &window_n))      { sendLine("ERROR:INVALID_CFC_PARAMS:1"); return; }
        if (!parseDoubleToken(&saveptr, &hfo.b0))     { sendLine("ERROR:INVALID_CFC_PARAMS:2"); return; }
        if (!parseDoubleToken(&saveptr, &hfo.b1))     { sendLine("ERROR:INVALID_CFC_PARAMS:3"); return; }
        if (!parseDoubleToken(&saveptr, &hfo.b2))     { sendLine("ERROR:INVALID_CFC_PARAMS:4"); return; }
        if (!parseDoubleToken(&saveptr, &hfo.a1))     { sendLine("ERROR:INVALID_CFC_PARAMS:5"); return; }
        if (!parseDoubleToken(&saveptr, &hfo.a2))     { sendLine("ERROR:INVALID_CFC_PARAMS:6"); return; }
        if (!parseDoubleToken(&saveptr, &hfo_center)) { sendLine("ERROR:INVALID_CFC_PARAMS:7"); return; }

        const char *err = dsp_->applySetCfc(enabled_int == 1, window_n, hfo, static_cast<float>(hfo_center));
        if (err != nullptr) {
            sendLine(err);
            return;
        }
        const float hfo_gain = dsp_->calculateHilbertGain(static_cast<float>(hfo_center));
        std::snprintf(reply, sizeof(reply), "OK:CFC_SET:HFO_HILBERT_GAIN=%.4f", hfo_gain);
        sendLine(reply);
        return;
    }

    // SET_STIM_MODE:<0|1>
    if (std::strncmp(cmd, "SET_STIM_MODE:", 14) == 0) {
        char *endp = nullptr;
        const int mode = static_cast<int>(std::strtol(cmd + 14, &endp, 10));
        if (endp == cmd + 14) {
            sendLine("ERROR:STIM_MODE_MUST_BE_0_OR_1");
            return;
        }
        const char *err = dsp_->applySetStimMode(mode);
        if (err != nullptr) {
            sendLine(err);
            return;
        }
        pulse_gen_->setMode(static_cast<uint8_t>(mode));
        std::snprintf(reply, sizeof(reply), "OK:STIM_MODE_SET:%d", mode);
        sendLine(reply);
        return;
    }

    // SET_ESTIMATOR:<0|1|2|3>
    if (std::strncmp(cmd, "SET_ESTIMATOR:", 14) == 0) {
        char *endp = nullptr;
        const int type_id = static_cast<int>(std::strtol(cmd + 14, &endp, 10));
        if (endp == cmd + 14) {
            sendLine("ERROR:INVALID_ESTIMATOR_TYPE");
            return;
        }
        const char *err = dsp_->applySetEstimator(type_id);
        if (err != nullptr) {
            sendLine(err);
            return;
        }
        const EstimatorStatus est = dsp_->getEstimatorStatus();
        std::snprintf(reply, sizeof(reply), "OK:ESTIMATOR_SET:%u:%s",
                      static_cast<unsigned>(est.type), estimatorName(est.type));
        sendLine(reply);
        return;
    }

    // SET_OSCILLTRACK:<gain_g>,<dc_gain>
    if (std::strncmp(cmd, "SET_OSCILLTRACK:", 16) == 0) {
        char *saveptr = nullptr;
        char *first = strtok_r(cmd + 16, ",", &saveptr);
        if (!first) { sendLine("ERROR:INVALID_OSCILLTRACK_PARAMS"); return; }
        char *endp = nullptr;
        const double gain_g = std::strtod(first, &endp);
        if (endp == first || !std::isfinite(gain_g)) { sendLine("ERROR:INVALID_OSCILLTRACK_PARAMS"); return; }
        double dc_gain = 0.0;
        if (!parseDoubleToken(&saveptr, &dc_gain)) { sendLine("ERROR:INVALID_OSCILLTRACK_PARAMS"); return; }

        const char *err = dsp_->applySetOscillTrack(gain_g, dc_gain);
        if (err != nullptr) {
            sendLine(err);
            return;
        }
        std::snprintf(reply, sizeof(reply), "OK:OSCILLTRACK_SET:G=%.6g:G_DC=%.6g", gain_g, dc_gain);
        sendLine(reply);
        return;
    }

    // SET_SSPE:<n_osc>,<target_idx>,<ci_gate_deg>,<a0,f0,kr0,ki0>,...,<p00>,<p01>,<p11>
    if (std::strncmp(cmd, "SET_SSPE:", 9) == 0) {
        char *saveptr = nullptr;
        char *first = strtok_r(cmd + 9, ",", &saveptr);
        if (!first) { sendLine("ERROR:INVALID_SSPE_PARAMS"); return; }
        char *endp = nullptr;
        const int n_osc = static_cast<int>(std::strtol(first, &endp, 10));
        if (endp == first || n_osc < 1 || n_osc > static_cast<int>(kSspeMaxOsc)) {
            sendLine("ERROR:INVALID_SSPE_N_OSC");
            return;
        }
        int target_idx = 0;
        double ci_gate = 0.0;
        if (!parseIntToken(&saveptr, &target_idx))  { sendLine("ERROR:INVALID_SSPE_PARAMS"); return; }
        if (!parseDoubleToken(&saveptr, &ci_gate))  { sendLine("ERROR:INVALID_SSPE_PARAMS"); return; }
        if (target_idx < 0 || target_idx >= n_osc)  { sendLine("ERROR:INVALID_SSPE_TARGET"); return; }

        SspeConfig cfg = {};
        cfg.n_osc       = static_cast<uint8_t>(n_osc);
        cfg.target_idx  = static_cast<uint8_t>(target_idx);
        cfg.ci_gate_deg = static_cast<float>(ci_gate);
        cfg.update_fs   = 1000.0;

        for (int i = 0; i < n_osc; ++i) {
            if (!parseDoubleToken(&saveptr, &cfg.osc[i].a) ||
                !parseDoubleToken(&saveptr, &cfg.osc[i].freq_hz) ||
                !parseDoubleToken(&saveptr, &cfg.osc[i].k_re) ||
                !parseDoubleToken(&saveptr, &cfg.osc[i].k_im)) {
                sendLine("ERROR:INVALID_SSPE_OSC_PARAMS");
                return;
            }
        }
        if (!parseDoubleToken(&saveptr, &cfg.p00) ||
            !parseDoubleToken(&saveptr, &cfg.p01) ||
            !parseDoubleToken(&saveptr, &cfg.p11)) {
            sendLine("ERROR:INVALID_SSPE_COV_PARAMS");
            return;
        }

        const char *err = dsp_->applySetSspe(cfg);
        if (err != nullptr) {
            sendLine(err);
            return;
        }
        std::snprintf(reply, sizeof(reply), "OK:SSPE_SET:N=%u:TARGET=%u:CI_GATE=%.2f",
                      static_cast<unsigned>(cfg.n_osc),
                      static_cast<unsigned>(cfg.target_idx),
                      cfg.ci_gate_deg);
        sendLine(reply);
        return;
    }

    // SET_ECHT:<fc_hz>,<bw_hz>[,<min_amp_mv>]
    if (std::strncmp(cmd, "SET_ECHT:", 9) == 0) {
        char *saveptr = nullptr;
        char *first = strtok_r(cmd + 9, ",", &saveptr);
        if (!first) { sendLine("ERROR:INVALID_ECHT_PARAMS"); return; }
        char *endp = nullptr;
        const double fc_hz = std::strtod(first, &endp);
        if (endp == first || !std::isfinite(fc_hz)) { sendLine("ERROR:INVALID_ECHT_PARAMS"); return; }
        double bw_hz = 0.0;
        if (!parseDoubleToken(&saveptr, &bw_hz)) { sendLine("ERROR:INVALID_ECHT_PARAMS"); return; }

        double min_amp_mv = 0.0;
        char *opt_tok = strtok_r(nullptr, ",", &saveptr);
        if (opt_tok && *opt_tok != '\0') {
            char *opt_end = nullptr;
            min_amp_mv = std::strtod(opt_tok, &opt_end);
            if (opt_end == opt_tok || !std::isfinite(min_amp_mv)) {
                sendLine("ERROR:INVALID_ECHT_MIN_AMP");
                return;
            }
        }

        const char *err = dsp_->applySetEcht(fc_hz, bw_hz, static_cast<float>(min_amp_mv));
        if (err != nullptr) {
            sendLine(err);
            return;
        }
        std::snprintf(reply, sizeof(reply), "OK:ECHT_SET:FC=%.2f:BW=%.2f:MIN_AMP=%.2f",
                      fc_hz, bw_hz, min_amp_mv);
        sendLine(reply);
        return;
    }

    std::snprintf(reply, sizeof(reply), "ERROR:UNKNOWN_COMMAND:%s", cmd);
    sendLine(reply);
}

} // namespace adbs
