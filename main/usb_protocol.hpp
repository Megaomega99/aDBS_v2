/**
 * @file usb_protocol.hpp
 * @brief Dedicated Core 0 USB-Serial-JTAG (/dev/ttyACM0) binary telemetry +
 *        ASCII command protocol for aDBS 2.0v.
 *
 * Binary Packet v2 (36 bytes total, 34 bytes payload, little-endian):
 *   [0xAA][0x55]                 2 B  sync
 *   [sample_index : uint32]      4 B  1000.000 Hz decimated timebase
 *   [raw_mv       : float32]     4 B  5:1 anti-alias averaged calibrated mV
 *   [filtered_mv  : float32]     4 B  Hilbert-delayed bandpass mV
 *   [envelope_mv  : float32]     4 B  analytical beta envelope mV
 *   [phase_rad    : float32]     4 B  instantaneous beta phase (-pi..pi rad)
 *   [pulse_flag   : uint8]       1 B  physical GPIO6 stimulation state (0/1)
 *   [hfo_env_mv   : float32]     4 B  analytical HFO envelope mV
 *   [mvl_mv       : float32]     4 B  amplitude-weighted MVL mV
 *   [mvl_phase    : float32]     4 B  preferred MVL phase (-pi..pi rad)
 *   [checksum     : uint8]       1 B  XOR of bytes 2..34 (33 bytes)
 *
 * ASCII Command Channel (newline-terminated, double-precision biquad coeffs, mV thresholds):
 *   SET_ALL:b0,b1,b2,a1,a2,mag_mv,phase_rad,delay,center_freq[,phase_target]
 *   SET_CFC:enabled,window_N,hfo_b0,hfo_b1,hfo_b2,hfo_a1,hfo_a2,hfo_center_freq
 *   SET_STIM_MODE:<0|1>
 *   SET_ESTIMATOR:<0|1|2|3>      (0=HILBERT127, 1=OSCILLTRACK, 2=SSPE, 3=ECHT)
 *   GET_ESTIMATOR
 *   SET_OSCILLTRACK:<gain_g>,<dc_gain>
 *   SET_SSPE:<n_osc>,<target_idx>,<ci_gate_deg>,<a0,f0,kr0,ki0>,...,<p00>,<p01>,<p11>
 *   SET_ECHT:<fc_hz>,<bw_hz>[,<min_amp_mv>]
 *   GET_STATUS
 *   GET_INFO
 *   GET_PERF
 *   RESET
 *   SET_FILTER:...  -> explicitly rejected (ERROR:SET_FILTER_RETIRED:USE_SET_ALL)
 */

#pragma once

#include <cstdint>
#include "esp_err.h"
#include "freertos/FreeRTOS.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"

#include "dsp_pipeline.hpp"
#include "pulse_gen.hpp"

namespace adbs {

static constexpr uint32_t kPacketTotalLen          = 36U;
static constexpr uint32_t kPacketPayloadLen        = 34U;
static constexpr uint32_t kCommandModeDurationMs   = 200U;
static constexpr uint32_t kCmdBufferSize           = 384U;
static constexpr uint32_t kTxQueuePackets          = 64U; // 64 ms cushion @ 1000 Hz
// adbs_usb_io stack (bytes). SET_ALL/RESET build EchtEstimator + SspeEstimator
// temporaries on this stack: worst-case chain measured with -fstack-usage is
// ~6.2 KB (processCommand 816 + applySetAll 2640 + EchtEstimator::configure
// 2192 + loop/entry ~0.5 KB). 4 KB overflowed the canary and rebooted the chip.
static constexpr uint32_t kIoTaskStackBytes        = 10240U;

struct TelemetryPacketV2 {
    uint32_t sample_index;
    float    raw_mv;
    float    filtered_mv;
    float    envelope_mv;
    float    phase_rad;
    uint8_t  pulse_flag;
    float    hfo_env_mv;
    float    mvl_mv;
    float    mvl_phase_rad;
};

struct UsbProtocolStats {
    bool     usb_connected;
    uint32_t packets_sent;
    uint32_t packets_dropped;
    uint32_t commands_processed;
};

struct PerfTelemetry {
    uint32_t window_id      = 0;
    float    eff_fs_hz      = 0.0f;
    float    acq_avg_us     = 0.0f;
    float    acq_max_us     = 0.0f;
    float    dsp_avg_us     = 0.0f;
    float    dsp_max_us     = 0.0f;
    uint32_t pool_overflows = 0;
};

class UsbProtocol {
public:
    UsbProtocol() = default;
    ~UsbProtocol();

    UsbProtocol(const UsbProtocol &) = delete;
    UsbProtocol &operator=(const UsbProtocol &) = delete;

    /// Must be called from Core 0 so the USB-Serial-JTAG ISR attaches to Core 0.
    esp_err_t init(DspPipeline *dsp, PulseGen *pulse_gen);
    esp_err_t start();
    void stop();
    void deinit();

    /// Non-blocking enqueue called from Core 1 at 1000 Hz (never blocks RT task).
    void enqueuePacket(const TelemetryPacketV2 &pkt);

    /// True while binary streaming is paused to allow clean ASCII command replies.
    bool isCommandModeActive() const;

    /// Update latest 1-second Core 1 performance snapshot (called from Core 0).
    void updatePerfTelemetry(const PerfTelemetry &perf);

    UsbProtocolStats getStats() const;

private:
    static void ioTaskEntry(void *arg);
    void ioTaskLoop();
    void pollRxCommands();
    void processCommand(char *cmd);
    void sendLine(const char *text);

    static void packTelemetry(const TelemetryPacketV2 &pkt, uint8_t out[kPacketTotalLen]);

    DspPipeline *dsp_       = nullptr;
    PulseGen    *pulse_gen_ = nullptr;

    StreamBufferHandle_t tx_stream_ = nullptr;
    StaticStreamBuffer_t tx_stream_struct_{};
    uint8_t tx_stream_storage_[kPacketTotalLen * kTxQueuePackets + 1U]{};

    TaskHandle_t io_task_handle_ = nullptr;
    bool initialized_ = false;
    volatile bool running_ = false;

    // ASCII command parser state (Core 0 only)
    char     cmd_buf_[kCmdBufferSize]{};
    uint32_t cmd_len_ = 0;
    volatile int64_t command_mode_until_us_ = 0;

    // Diagnostics
    volatile uint32_t packets_sent_       = 0;
    volatile uint32_t packets_dropped_    = 0;
    volatile uint32_t commands_processed_ = 0;
    PerfTelemetry     perf_telemetry_{};
};

} // namespace adbs
