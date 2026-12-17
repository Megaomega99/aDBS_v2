// ===== GLOBAL CONFIGURATION =====
const API_BASE = window.location.origin;
let ws = null;
let wsData = null;
let currentFilterData = null;
let isStreamingActive = false;
let isRecording = false;
let recordingStatusInterval = null;
let autoBetaTrackingEnabled = false;

// Magnitude conversion helpers (millivolts — aDBS 2.0v operates natively in calibrated mV)
const ADC_FULL_SCALE = 4096.0;
const ADC_REFERENCE_VOLTAGE = 1.6; // Default ESP32-S3 ADC_ATTEN_DB_6 linear span (0-1600 mV)
const MV_PER_COUNT = (ADC_REFERENCE_VOLTAGE / ADC_FULL_SCALE) * 1000.0;
const COUNTS_PER_MV = ADC_FULL_SCALE / (ADC_REFERENCE_VOLTAGE * 1000.0);

// Magnitude threshold ranges in mV (must match MAG_THRESHOLD_*_MV in config.py)
const MAG_THRESHOLD_MIN = 0.5;
const MAG_THRESHOLD_MAX = 5000.0;

const mvToCounts = (mv) => mv * COUNTS_PER_MV;
const clamp = (value, min, max) => Math.min(Math.max(value, min), max);

// Nominal stream rate (5000 Hz DSP, 5:1 anti-alias decimation -> 1000.0 Hz).
const STREAM_SAMPLE_RATE = 1000.0;

const API_KEY_STORAGE_KEY = 'adbs_api_key';

function getApiKey() {
    return window.localStorage.getItem(API_KEY_STORAGE_KEY) || '';
}

// The API key ALWAYS travels in the X-API-Key header, never in a cookie.
//
// It used to be mirrored into an `adbs_api_key` cookie so the WebSockets could
// authenticate. That had two problems:
//   1. The HTTP middleware only reads the header, so navigation-based downloads
//      (window.location.href) returned 401 whenever the API key was active.
//   2. An authentication cookie without CSRF protection puts DELETE
//      /api/recordings/{f} within reach of any page in the browser.
//
// Now: downloads go through fetch+blob (they carry the header) and WebSockets
// through a subprotocol, which is controllable from JS and is not sent
// automatically.
function clearLegacyApiKeyCookie() {
    document.cookie = 'adbs_api_key=; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Strict';
}

// Subprotocols for the WebSocket handshake: ['adbs', 'adbs-key.<key>'].
// Returns undefined when no key is configured.
function wsProtocols() {
    const apiKey = getApiKey();
    return apiKey ? ['adbs', `adbs-key.${encodeURIComponent(apiKey)}`] : undefined;
}

const nativeFetch = window.fetch.bind(window);
window.fetch = (input, init = {}) => {
    const apiKey = getApiKey();
    if (!apiKey) {
        return nativeFetch(input, init);
    }

    const url = typeof input === 'string' ? input : input.url;
    if (!url.includes('/api/')) {
        return nativeFetch(input, init);
    }

    const headers = new Headers(init.headers || {});
    headers.set('X-API-Key', apiKey);
    return nativeFetch(input, {
        ...init,
        headers
    });
};

// Real-time data buffers (sliding window at 1012 Hz)
let maxPoints = 606;    // Points kept in the buffer (dynamic, follows the time scale)
let windowTime = 0.5;   // seconds - visible time scale (user adjustable)
let isPaused = false;    // Display pause (data keeps arriving)

// Y scale control for the raw and filtered signal
let yScaleMode = 'auto';  // 'auto' or 'manual'
let yScaleMin = 0;
let yScaleMax = 3.3;

function getStreamDtick(seconds) {
    if (seconds <= 1)  return 0.1;
    if (seconds <= 2)  return 0.25;
    if (seconds <= 5)  return 0.5;
    if (seconds <= 10) return 1.0;
    return 5.0;
}
// ===== RING BUFFER (preallocated Float64Array, no .shift()) =====
// Circular pattern with head/size. The .toArray()/.tail() methods return views
// or contiguous copies suitable for Plotly (which accepts TypedArrays).
class RingBuffer {
    constructor(capacity, ArrayCtor = Float64Array) {
        this.capacity = capacity;
        this.data = new ArrayCtor(capacity);
        this.head = 0;
        this.size = 0;
    }
    push(v) {
        this.data[this.head] = v;
        this.head = (this.head + 1) % this.capacity;
        if (this.size < this.capacity) this.size++;
    }
    get length() { return this.size; }
    last() {
        if (this.size === 0) return 0;
        const idx = (this.head - 1 + this.capacity) % this.capacity;
        return this.data[idx];
    }
    clear() { this.head = 0; this.size = 0; }
    // Snapshot oldest→newest. No copy while the buffer has not wrapped.
    toArray() {
        if (this.size < this.capacity) {
            return this.data.subarray(0, this.size);
        }
        const out = new this.data.constructor(this.capacity);
        const tailStart = this.head;
        const tailLen = this.capacity - tailStart;
        out.set(this.data.subarray(tailStart), 0);
        out.set(this.data.subarray(0, tailStart), tailLen);
        return out;
    }
    // Last n elements oldest→newest (to cap the points sent to Plotly)
    tail(n) {
        const take = Math.min(n, this.size);
        if (take === 0) return new this.data.constructor(0);
        const startLogical = this.size - take;
        const startIdx = (this.head - this.size + startLogical + this.capacity * 2) % this.capacity;
        if (startIdx + take <= this.capacity) {
            return this.data.subarray(startIdx, startIdx + take);
        }
        const out = new this.data.constructor(take);
        const firstPart = this.capacity - startIdx;
        out.set(this.data.subarray(startIdx), 0);
        out.set(this.data.subarray(0, take - firstPart), firstPart);
        return out;
    }
}

// Fixed capacity covering the maximum window (10 s @ 1012 Hz) + margin.
const STREAM_BUFFER_CAPACITY = 12000;

// Preallocated buffers for the main stream. The pulse arrays stay as native
// Arrays: the pulse rate is orders of magnitude lower and the occasional
// trimming is not a bottleneck.
let dataBuffers = {
    time:        new RingBuffer(STREAM_BUFFER_CAPACITY),
    voltage:     new RingBuffer(STREAM_BUFFER_CAPACITY),
    filtered:    new RingBuffer(STREAM_BUFFER_CAPACITY),
    magnitude:   new RingBuffer(STREAM_BUFFER_CAPACITY),
    phase:       new RingBuffer(STREAM_BUFFER_CAPACITY),
    pulseTime:     [],
    pulseVoltage:  [],
    pulseFiltered: []
};

// Flag used to detect rising edges of the Arduino pulses
let wasInPulse = false;

// ===== DOM ELEMENTS =====
const elements = {
    // Serial connection
    portSelect: document.getElementById('port-select'),
    refreshPortsBtn: document.getElementById('refresh-ports'),
    connectBtn: document.getElementById('connect-btn'),
    connectionStatus: document.getElementById('connection-status'),

    // Filter parameters
    centerFreq: document.getElementById('center-freq'),
    centerFreqInput: document.getElementById('center-freq-input'),
    bandwidth: document.getElementById('bandwidth'),
    bandwidthInput: document.getElementById('bandwidth-input'),
    qFactor: document.getElementById('q-factor'),
    loadDefaultsBtn: document.getElementById('load-defaults'),

    // Detection parameters
    magnitudeThreshold: document.getElementById('magnitude-threshold'),
    magnitudeThresholdInput: document.getElementById('magnitude-threshold-input'),
    magnitudeThresholdVoltage: document.getElementById('magnitude-threshold-voltage'),
    magnitudeThresholdCounts: document.getElementById('magnitude-threshold-counts'),
    magnitudeThresholdInfo: document.getElementById('magnitude-threshold-info'),
    phaseThreshold: document.getElementById('phase-threshold'),
    phaseThresholdInput: document.getElementById('phase-threshold-input'),
    phaseTarget: document.getElementById('phase-target'),
    phaseTargetInput: document.getElementById('phase-target-input'),
    predictionDelay: document.getElementById('prediction-delay'),
    predictionDelayInput: document.getElementById('prediction-delay-input'),

    // Action buttons
    calculateBtn: document.getElementById('calculate-btn'),
    sendBtn: document.getElementById('send-btn'),
    resetArduinoBtn: document.getElementById('reset-arduino-btn'),

    // Display elements
    coeffB0: document.getElementById('coeff-b0'),
    coeffB1: document.getElementById('coeff-b1'),
    coeffB2: document.getElementById('coeff-b2'),
    coeffA1: document.getElementById('coeff-a1'),
    coeffA2: document.getElementById('coeff-a2'),

    delayIIR: document.getElementById('delay-iir'),
    delayHilbert: document.getElementById('delay-hilbert'),
    delayPeriod: document.getElementById('delay-period'),
    delayHalfPeriod: document.getElementById('delay-half-period'),
    delayTotal: document.getElementById('delay-total'),
    delayMs: document.getElementById('delay-ms'),
    delayRecommended: document.getElementById('delay-recommended'),

    console: document.getElementById('console'),
    clearConsoleBtn: document.getElementById('clear-console'),
    magnitudePlot: document.getElementById('magnitude-plot'),
    phasePlot: document.getElementById('phase-plot'),

    // Real-time visualization (4 separate plots)
    voltagePlot: document.getElementById('voltage-plot'),
    filteredPlot: document.getElementById('filtered-plot'),
    magnitudeStreamPlot: document.getElementById('magnitude-stream-plot'),
    phaseStreamPlot: document.getElementById('phase-stream-plot'),
    fftPlot: document.getElementById('fft-plot'),
    toggleStreamBtn: document.getElementById('toggle-stream'),

    // Recording controls
    recordingName: document.getElementById('recording-name'),
    startRecordingBtn: document.getElementById('start-recording-btn'),
    stopRecordingBtn: document.getElementById('stop-recording-btn'),
    recordingStatus: document.getElementById('recording-status'),
    recordingInfo: document.getElementById('recording-info'),
    recordingFilename: document.getElementById('recording-filename'),
    recordingSamples: document.getElementById('recording-samples'),
    recordingDuration: document.getElementById('recording-duration'),
    viewRecordingsBtn: document.getElementById('view-recordings-btn'),
    recordingsModal: document.getElementById('recordings-modal'),
    closeModalBtn: document.getElementById('close-modal'),
    recordingsList: document.getElementById('recordings-list'),

    // Auto Beta Tracking
    autoBetaToggle: document.getElementById('auto-beta-toggle'),
    autoBetaStatus: document.getElementById('auto-beta-status'),
    delayFollowsToggle: document.getElementById('delay-follows-toggle'),

    // Stimulation Mode (0 = Phase+Amplitude, 1 = Amplitude 130 Hz)
    stimModeToggle: document.getElementById('stim-mode-toggle')
};

// ===== INITIALIZATION =====
document.addEventListener('DOMContentLoaded', () => {
    clearLegacyApiKeyCookie();
    initializeWebSocket();
    setupEventListeners();
    updateRangeValues();
    refreshPorts();
    initializePlot();
    // Deferred: proto.js initializes the Stream and Beta-HFO plots the first time each tab is opened
    setupCFCControls();
    setupEstimatorControls();
    logMessage('Web interface started', 'info');

    // Time scale control for the stream plots
    document.getElementById('time-scale-select').addEventListener('change', (e) => {
        windowTime = parseFloat(e.target.value);
        maxPoints = Math.ceil(windowTime * STREAM_SAMPLE_RATE) + 100;
        const dtick = getStreamDtick(windowTime);

        // Compute the current X range from the available data
        let xRange;
        if (dataBuffers.time.length > 0) {
            const maxTime = dataBuffers.time.last();
            const minTime = Math.max(0, maxTime - windowTime);
            xRange = [minTime, maxTime];
        } else {
            xRange = [0, windowTime];
        }

        ['voltage-plot', 'filtered-plot', 'magnitude-stream-plot', 'phase-stream-plot']
            .forEach(id => Plotly.relayout(id, { 'xaxis.dtick': dtick, 'xaxis.range': xRange }));

        const label = `${windowTime} s`;
        document.getElementById('magnitude-window-label').textContent = label;
        document.getElementById('phase-window-label').textContent = label;
    });

    // Y scale control for the raw and filtered signal
    document.getElementById('y-scale-mode').addEventListener('change', (e) => {
        yScaleMode = e.target.value;
        const manualControls = document.getElementById('y-scale-manual-controls');
        manualControls.style.display = yScaleMode === 'manual' ? 'flex' : 'none';
        applyYScale();
    });

    document.getElementById('y-scale-min').addEventListener('change', (e) => {
        yScaleMin = parseFloat(e.target.value);
        applyYScale();
    });
    document.getElementById('y-scale-max').addEventListener('change', (e) => {
        yScaleMax = parseFloat(e.target.value);
        applyYScale();
    });

    // Pause button
    document.getElementById('pause-btn').addEventListener('click', () => {
        isPaused = !isPaused;
        const btn = document.getElementById('pause-btn');
        if (isPaused) {
            btn.classList.add('btn-active');
            btn.querySelector('.btn-text').textContent = 'Resume';
            btn.querySelector('.pause-icon').style.display = 'none';
            btn.querySelector('.play-icon').style.display = 'inline';
        } else {
            btn.classList.remove('btn-active');
            btn.querySelector('.btn-text').textContent = 'Pause';
            btn.querySelector('.pause-icon').style.display = 'inline';
            btn.querySelector('.play-icon').style.display = 'none';
            // Force an immediate update when resuming
            renderDirty = true;
        }
    });
});

// ===== WEBSOCKET =====
function initializeWebSocket() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws`;

    ws = new WebSocket(wsUrl, wsProtocols());

    ws.onopen = () => {
        logMessage('WebSocket connected', 'info');
    };

    ws.onmessage = (event) => {
        const data = JSON.parse(event.data);
        handleWebSocketMessage(data);
    };

    ws.onerror = (error) => {
        console.error('WebSocket error:', error);
    };

    ws.onclose = () => {
        logMessage('WebSocket disconnected. Reconnecting...', 'warning');
        setTimeout(initializeWebSocket, 3000);
    };
}

function handleWebSocketMessage(data) {
    if (data.type === 'log') {
        logMessage(data.message, data.level);
    } else if (data.type === 'recording_status') {
        updateRecordingStatusFromServer(data);
    } else if (data.type === 'auto_beta_update') {
        elements.centerFreq.value = data.new_freq;
        elements.centerFreqInput.value = data.new_freq.toFixed(1);
        elements.bandwidth.value = data.bandwidth;
        elements.bandwidthInput.value = data.bandwidth.toFixed(1);
        // The delay is written to the control ONLY if tracking recalculated
        // it. With the switch off, the control's value belongs to the
        // operator, and overwriting it would silently erase their tuning —
        // exactly the defect that was fixed.
        if (data.delay_followed) {
            elements.predictionDelay.value = data.delay;
            elements.predictionDelayInput.value = data.delay;
        }
        updateQFactor();
        logMessage(
            `Auto-Beta: fc=${data.new_freq.toFixed(1)} Hz, BW=${data.bandwidth.toFixed(1)} Hz, ` +
            `delay=${data.delay} samples ` +
            (data.delay_followed && data.delay_clamped ? '(tracked, clamped)'
                : data.delay_followed ? '(tracked)'
                : "(unchanged, operator's)"),
            'info'
        );
    } else if (data.type === 'auto_beta_delay_follows') {
        if (elements.delayFollowsToggle) {
            elements.delayFollowsToggle.checked = data.enabled;
        }
    } else if (data.type === 'auto_beta_status') {
        autoBetaTrackingEnabled = data.enabled;
        if (elements.autoBetaToggle) {
            elements.autoBetaToggle.checked = data.enabled;
        }
        updateAutoBetaStatusUI();
    } else if (data.type === 'stim_mode_status') {
        // The backend resyncs the mode after connecting or after a RESET (the
        // firmware goes back to STIM_MODE=0). Without this the toggle kept
        // showing "Amplitude" while the board was already in Phase+Amplitude.
        applyStimModeUI(data.mode);
        logMessage(
            `Stimulation mode synced with the Arduino: ${data.mode === 1 ? 'Amplitude (130 Hz · 3 ms)' : 'Phase+Amplitude (10 ms)'}`,
            'info'
        );
    }
}

function updateAutoBetaStatusUI() {
    if (elements.autoBetaStatus) {
        elements.autoBetaStatus.textContent = autoBetaTrackingEnabled
            ? 'Active - tracking beta frequency'
            : 'Inactive';
        elements.autoBetaStatus.className = autoBetaTrackingEnabled
            ? 'auto-beta-status status-active'
            : 'auto-beta-status status-inactive';
    }
    window.updateSCBeta?.(autoBetaTrackingEnabled);
}

// ===== EVENT LISTENERS =====
function setupEventListeners() {
    // Serial connection
    elements.refreshPortsBtn.addEventListener('click', refreshPorts);
    elements.connectBtn.addEventListener('click', toggleConnection);

    // Filter parameters - Range inputs sync with number inputs
    elements.centerFreq.addEventListener('input', (e) => {
        const value = parseFloat(e.target.value);
        elements.centerFreqInput.value = value;
        updateQFactor();
    });

    elements.centerFreqInput.addEventListener('input', (e) => {
        const value = parseFloat(e.target.value);
        if (!isNaN(value) && value >= 1 && value <= 500) {
            elements.centerFreq.value = value;
            updateQFactor();
        }
    });

    elements.bandwidth.addEventListener('input', (e) => {
        const value = parseFloat(e.target.value);
        elements.bandwidthInput.value = value;
        updateQFactor();
    });

    elements.bandwidthInput.addEventListener('input', (e) => {
        const value = parseFloat(e.target.value);
        if (!isNaN(value) && value >= 1 && value <= 100) {
            elements.bandwidth.value = value;
            updateQFactor();
        }
    });

    // Detection parameters - Range inputs sync with number inputs
    elements.magnitudeThreshold.addEventListener('input', (e) => {
        const value = clamp(parseFloat(e.target.value), MAG_THRESHOLD_MIN, MAG_THRESHOLD_MAX);
        elements.magnitudeThreshold.value = value;
        elements.magnitudeThresholdInput.value = value.toFixed(1);
        updateMagnitudeInfo();
        updateThresholdLines();
    });

    elements.magnitudeThresholdInput.addEventListener('input', (e) => {
        const value = clamp(parseFloat(e.target.value), MAG_THRESHOLD_MIN, MAG_THRESHOLD_MAX);
        if (!isNaN(value)) {
            elements.magnitudeThreshold.value = value;
            elements.magnitudeThresholdInput.value = value.toFixed(1);
            updateMagnitudeInfo();
            updateThresholdLines();
        }
    });

    elements.phaseThreshold.addEventListener('input', (e) => {
        elements.phaseThresholdInput.value = parseFloat(e.target.value).toFixed(1);
        updateThresholdLines();
    });

    elements.phaseThresholdInput.addEventListener('input', (e) => {
        const value = parseFloat(e.target.value);
        if (!isNaN(value) && value >= 0.1 && value <= 180) {
            elements.phaseThreshold.value = value;
            updateThresholdLines();
        }
    });

    elements.predictionDelay.addEventListener('input', (e) => {
        elements.predictionDelayInput.value = e.target.value;
    });

    elements.predictionDelayInput.addEventListener('input', (e) => {
        const value = parseInt(e.target.value);
        if (!isNaN(value) && value >= 0 && value <= 1000) {
            elements.predictionDelay.value = value;
        }
    });

    elements.phaseTarget.addEventListener('input', (e) => {
        elements.phaseTargetInput.value = parseFloat(e.target.value).toFixed(1);
        updatePhaseTargetLine();
    });

    elements.phaseTargetInput.addEventListener('input', (e) => {
        const value = parseFloat(e.target.value);
        if (!isNaN(value) && value >= -180 && value <= 180) {
            elements.phaseTarget.value = value;
            updatePhaseTargetLine();
        }
    });

    // Buttons
    elements.loadDefaultsBtn.addEventListener('click', loadDefaultValues);
    elements.calculateBtn.addEventListener('click', calculateFilter);
    elements.sendBtn.addEventListener('click', sendToArduino);
    elements.resetArduinoBtn.addEventListener('click', resetArduino);
    elements.clearConsoleBtn.addEventListener('click', clearConsole);
    elements.toggleStreamBtn.addEventListener('click', toggleDataStream);

    // Recording controls
    elements.startRecordingBtn.addEventListener('click', startRecording);
    elements.stopRecordingBtn.addEventListener('click', stopRecording);
    elements.viewRecordingsBtn.addEventListener('click', showRecordingsModal);
    elements.closeModalBtn.addEventListener('click', closeRecordingsModal);

    // Close modal when clicking outside
    elements.recordingsModal.addEventListener('click', (e) => {
        if (e.target === elements.recordingsModal) {
            closeRecordingsModal();
        }
    });

    // Auto Beta Tracking toggle
    elements.autoBetaToggle?.addEventListener('change', async (e) => {
        const endpoint = e.target.checked ? 'enable' : 'disable';
        try {
            const response = await fetch(`${API_BASE}/api/auto-beta-tracking/${endpoint}`, {
                method: 'POST'
            });
            const data = await response.json();
            if (data.success) {
                autoBetaTrackingEnabled = e.target.checked;
                updateAutoBetaStatusUI();
            }
        } catch (error) {
            console.error('Error toggling auto beta tracking:', error);
            e.target.checked = !e.target.checked; // Revert on error
            logMessage('Failed to change Auto Beta mode', 'error');
        }
    });

    // Delay follows tracking
    elements.delayFollowsToggle?.addEventListener('change', async (e) => {
        const enabled = e.target.checked;
        e.target.disabled = true;
        try {
            const response = await fetch(`${API_BASE}/api/auto-beta-tracking/delay-follows`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ enabled })
            });
            const data = await response.json();
            if (!data.success) throw new Error('rejected');
        } catch (error) {
            console.error('Error toggling delay-follows-tracking:', error);
            e.target.checked = !enabled; // Revert on error
            logMessage('Failed to change whether the delay follows tracking', 'error');
        } finally {
            e.target.disabled = false;
        }
    });

    // Stimulation Mode toggle (Phase+Amplitude <-> Amplitude 130 Hz · 3 ms)
    elements.stimModeToggle?.addEventListener('change', async (e) => {
        const mode = e.target.checked ? 1 : 0;
        e.target.disabled = true;
        try {
            const response = await fetch(`${API_BASE}/api/stimulation-mode`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ mode })
            });
            const data = await response.json();
            if (!response.ok || !data.success) {
                e.target.checked = !e.target.checked; // revert on failure
                logMessage(data.message || 'Failed to change stimulation mode', 'error');
                return;
            }
            applyStimModeUI(mode);
        } catch (error) {
            console.error('Error toggling stimulation mode:', error);
            e.target.checked = !e.target.checked;
            logMessage(`Failed to change stimulation mode: ${error.message}`, 'error');
        } finally {
            e.target.disabled = false;
        }
    });

    // Initialize magnitude info display
    updateMagnitudeInfo();
}

// ===== STIMULATION MODE =====
function applyStimModeUI(mode) {
    // mode: 0 = Phase+Amplitude (legacy), 1 = Amplitude only
    const amplitudeMode = (mode === 1);
    document.querySelectorAll('#rail-stream .phase-only').forEach((el) => {
        el.classList.toggle('disabled-section', amplitudeMode);
    });
    if (elements.stimModeToggle) {
        elements.stimModeToggle.checked = amplitudeMode;
    }
}

// ===== UTILITY FUNCTIONS =====
function updateMagnitudeInfo() {
    let magnitudeValue = parseFloat(elements.magnitudeThreshold.value);
    if (isNaN(magnitudeValue)) {
        magnitudeValue = MAG_THRESHOLD_MIN;
    }
    magnitudeValue = clamp(magnitudeValue, MAG_THRESHOLD_MIN, MAG_THRESHOLD_MAX);
    elements.magnitudeThreshold.value = magnitudeValue;
    elements.magnitudeThresholdInput.value = magnitudeValue.toFixed(1);

    if (elements.magnitudeThresholdVoltage) {
        elements.magnitudeThresholdVoltage.textContent = `${magnitudeValue.toFixed(1)} mV`;
    }

    if (elements.magnitudeThresholdCounts) {
        elements.magnitudeThresholdCounts.textContent = `(calibrated mV)`;
    }

    if (elements.magnitudeThresholdInfo) {
        elements.magnitudeThresholdInfo.textContent = `Threshold: ${magnitudeValue.toFixed(1)} mV`;
    }

    window.updateSCThreshold?.(magnitudeValue.toFixed(1));
}

function updateRangeValues() {
    // Sync range sliders with number inputs
    elements.centerFreqInput.value = parseFloat(elements.centerFreq.value);
    elements.bandwidthInput.value = parseFloat(elements.bandwidth.value);
    elements.magnitudeThresholdInput.value = parseFloat(elements.magnitudeThreshold.value).toFixed(1);
    elements.phaseThresholdInput.value = elements.phaseThreshold.value;
    elements.phaseTargetInput.value = elements.phaseTarget.value;
    elements.predictionDelayInput.value = elements.predictionDelay.value;
    updateQFactor();
    updateMagnitudeInfo();  // Update magnitude info when syncing values
    updateThresholdLines();
    updatePhaseTargetLine();
}

function updateQFactor() {
    const freq = parseFloat(elements.centerFreq.value);
    const bw = parseFloat(elements.bandwidth.value);
    const q = bw > 0 ? freq / bw : 0;
    elements.qFactor.textContent = q.toFixed(3);
}

function updateThresholdLines() {
    // Update magnitude plot threshold line (value in mV)
    // shapes[0]=zone rect, shapes[1]=threshold line
    const magThreshold = parseFloat(elements.magnitudeThreshold.value);
    if (isNaN(magThreshold)) {
        return;
    }
    const magnitudeUpdate = {
        'shapes[0].y0': magThreshold,   // zone bottom
        'shapes[1].y0': magThreshold,   // threshold line
        'shapes[1].y1': magThreshold,
        'annotations[0].y': magThreshold,
        'annotations[0].text': `≥ ${magThreshold.toFixed(1)} mV`
    };

    const magnitudePlot = document.getElementById('magnitude-stream-plot');
    if (magnitudePlot && magnitudePlot.data) {
        Plotly.relayout('magnitude-stream-plot', magnitudeUpdate);
    }

    // Update phase plot threshold lines (detection near 0°)
    // shapes[0]=zone rect, shapes[1]=upper line, shapes[2]=lower line, shapes[3]=target line
    const phaseThreshold = parseFloat(elements.phaseThreshold.value);
    const upperThreshold = phaseThreshold;
    const lowerThreshold = -phaseThreshold;

    const phaseUpdate = {
        'shapes[0].y0': lowerThreshold,   // zone bottom
        'shapes[0].y1': upperThreshold,   // zone top
        'shapes[1].y0': upperThreshold,
        'shapes[1].y1': upperThreshold,
        'shapes[2].y0': lowerThreshold,
        'shapes[2].y1': lowerThreshold,
        'annotations[0].y': upperThreshold,
        'annotations[0].text': `+${upperThreshold.toFixed(0)}°`,
        'annotations[1].y': lowerThreshold,
        'annotations[1].text': `-${upperThreshold.toFixed(0)}°`
    };

    const phasePlot = document.getElementById('phase-stream-plot');
    if (phasePlot && phasePlot.data) {
        Plotly.relayout('phase-stream-plot', phaseUpdate);
    }
}

function updatePhaseTargetLine() {
    const deg = parseFloat(elements.phaseTarget.value);
    const phasePlot = document.getElementById('phase-stream-plot');
    if (phasePlot && phasePlot.data) {
        Plotly.relayout('phase-stream-plot', {
            'shapes[3].y0': deg,
            'shapes[3].y1': deg,
            'annotations[2].y': deg,
            'annotations[2].text': `target: ${deg.toFixed(0)}°`
        });
    }
}

function getCurrentParameters() {
    const magnitudeValue = clamp(parseFloat(elements.magnitudeThreshold.value), MAG_THRESHOLD_MIN, MAG_THRESHOLD_MAX);
    const phaseDegrees = parseFloat(elements.phaseThreshold.value);

    return {
        center_freq: parseFloat(elements.centerFreq.value),
        bandwidth: parseFloat(elements.bandwidth.value),
        magnitude_threshold: parseFloat(magnitudeValue.toFixed(2)), // mV (the backend converts to counts for the Arduino)
        phase_threshold: phaseDegrees,   // Degrees (the backend converts to radians)
        prediction_delay: parseInt(elements.predictionDelay.value),
        phase_target: parseFloat(elements.phaseTarget.value) // Degrees (the backend converts to radians)
    };
}

// ===== SERIAL PORT FUNCTIONS =====
async function refreshPorts() {
    try {
        const response = await fetch(`${API_BASE}/api/ports`);
        const data = await response.json();

        if (data.success) {
            elements.portSelect.innerHTML = '<option value="">Select a port...</option>';
            data.ports.forEach(port => {
                const option = document.createElement('option');
                option.value = port.device;
                option.textContent = `${port.device} - ${port.description}`;
                elements.portSelect.appendChild(option);
            });

            logMessage(`${data.ports.length} port(s) found`, 'info');
        }
    } catch (error) {
        logMessage(`Failed to refresh ports: ${error.message}`, 'error');
    }
}

async function toggleConnection() {
    const isConnected = elements.connectBtn.textContent.trim() === 'Disconnect';

    if (isConnected) {
        await disconnect();
    } else {
        await connect();
    }
}

async function connect() {
    const port = elements.portSelect.value;

    if (!port) {
        logMessage('Select a serial port', 'warning');
        return;
    }

    try {
        const response = await fetch(`${API_BASE}/api/connect`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ port })
        });

        const data = await response.json();

        if (data.success) {
            updateConnectionStatus(true);
            logMessage(data.message, 'success');
        } else {
            logMessage(data.message, 'error');
        }
    } catch (error) {
        logMessage(`Connection error: ${error.message}`, 'error');
    }
}

async function disconnect() {
    try {
        const response = await fetch(`${API_BASE}/api/disconnect`, {
            method: 'POST'
        });

        const data = await response.json();

        if (data.success) {
            updateConnectionStatus(false);
            logMessage(data.message, 'info');
        }
    } catch (error) {
        logMessage(`Disconnect error: ${error.message}`, 'error');
    }
}

function updateConnectionStatus(connected) {
    if (connected) {
        elements.connectionStatus.classList.remove('status-disconnected');
        elements.connectionStatus.classList.add('status-connected');
        elements.connectionStatus.querySelector('.status-text').textContent = 'Connected';
        elements.connectBtn.innerHTML = '<span class="btn-text">Disconnect</span>';
        elements.sendBtn.disabled = false;
        elements.resetArduinoBtn.disabled = false;
        elements.toggleStreamBtn.disabled = false;
    } else {
        elements.connectionStatus.classList.remove('status-connected');
        elements.connectionStatus.classList.add('status-disconnected');
        elements.connectionStatus.querySelector('.status-text').textContent = 'Disconnected';
        elements.connectBtn.innerHTML = '<span class="btn-text">Connect</span>';
        elements.sendBtn.disabled = true;
        elements.resetArduinoBtn.disabled = true;
        elements.toggleStreamBtn.disabled = true;

        // Stop the stream if it was active
        if (isStreamingActive) {
            stopDataStream();
        }
    }
    window.updateSCConnection?.(connected, elements.portSelect?.value);
}

// ===== FILTER FUNCTIONS =====
async function loadDefaultValues() {
    try {
        const response = await fetch(`${API_BASE}/api/default-parameters`);
        const data = await response.json();

        elements.centerFreq.value = data.center_freq;
        elements.bandwidth.value = data.bandwidth;
        // magnitude_threshold arrives in mV from the backend
        elements.magnitudeThreshold.value = data.magnitude_threshold.toFixed(1);
        elements.magnitudeThresholdInput.value = data.magnitude_threshold.toFixed(1);
        elements.phaseThreshold.value = data.phase_threshold;
        elements.predictionDelay.value = data.prediction_delay;
        elements.phaseTarget.value = data.phase_target;
        elements.phaseTargetInput.value = data.phase_target;

        // Sync the stimulation mode toggle with the backend
        if (typeof data.stim_mode === 'number') {
            applyStimModeUI(data.stim_mode);
        }

        updateRangeValues();
        logMessage(`Default values loaded (fc=${data.center_freq} Hz, BW=${data.bandwidth} Hz)`, 'success');
    } catch (error) {
        logMessage(`Failed to load default values: ${error.message}`, 'error');
    }
}

async function calculateFilter() {
    const params = getCurrentParameters();

    try {
        elements.calculateBtn.disabled = true;
        elements.calculateBtn.innerHTML = '<div class="spinner"></div><span class="btn-text">Computing...</span>';

        const response = await fetch(`${API_BASE}/api/calculate-filter`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(params)
        });

        const data = await response.json();

        if (data.success) {
            currentFilterData = data;
            displayFilterResults(data);
            updatePlot(data.plot_data);
            logMessage('Filter computed successfully', 'success');
        } else {
            logMessage('Failed to compute filter', 'error');
        }
    } catch (error) {
        logMessage(`Error: ${error.message}`, 'error');
    } finally {
        elements.calculateBtn.disabled = false;
        elements.calculateBtn.innerHTML = '<span class="icon"><svg viewBox="0 0 24 24"><rect x="4" y="2" width="16" height="20" rx="2"/><line x1="8" y1="6" x2="16" y2="6"/><line x1="8" y1="10" x2="16" y2="10"/><line x1="8" y1="14" x2="12" y2="14"/><line x1="8" y1="18" x2="12" y2="18"/></svg></span><span class="btn-text">Compute Coefficients</span>';
    }
}

function displayFilterResults(data) {
    // IIR coefficients (double precision normalized)
    elements.coeffB0.textContent = data.iir.b0 !== undefined ? data.iir.b0.toFixed(6) : data.iir.b0_q15;
    elements.coeffB1.textContent = data.iir.b1 !== undefined ? data.iir.b1.toFixed(6) : data.iir.b1_q15;
    elements.coeffB2.textContent = data.iir.b2 !== undefined ? data.iir.b2.toFixed(6) : data.iir.b2_q15;
    elements.coeffA1.textContent = data.iir.a1 !== undefined ? data.iir.a1.toFixed(6) : data.iir.a1_q15;
    elements.coeffA2.textContent = data.iir.a2 !== undefined ? data.iir.a2.toFixed(6) : data.iir.a2_q15;

    // Delay information
    elements.delayIIR.textContent = `${data.delay.iir_delay_samples.toFixed(2)} samples`;
    elements.delayHilbert.textContent = `${data.delay.hilbert_delay_samples.toFixed(2)} samples`;
    elements.delayPeriod.textContent = `${data.delay.period_samples.toFixed(2)} samples (${data.delay.period_ms.toFixed(2)} ms)`;
    elements.delayHalfPeriod.textContent = `${data.delay.half_period_samples.toFixed(2)} samples (${data.delay.half_period_ms.toFixed(2)} ms)`;

    // Show integer sample counts for half and full cycle
    const halfCycleSamples = Math.round(data.delay.half_period_samples);
    const fullCycleSamples = Math.round(data.delay.period_samples);
    document.getElementById('delay-half-samples').textContent = 
        `${halfCycleSamples} samples (${data.delay.half_period_ms.toFixed(2)} ms)`;
    document.getElementById('delay-full-samples').textContent = 
        `${fullCycleSamples} samples (${data.delay.period_ms.toFixed(2)} ms)`;

    elements.delayTotal.textContent = `${data.delay.total_delay_samples.toFixed(2)} samples`;
    elements.delayMs.textContent = `${data.delay.total_delay_ms.toFixed(2)} ms`;
    elements.delayRecommended.textContent = `${data.delay.recommended_prediction_delay} samples`;

    // Log coefficients (float64)
    logMessage('IIR biquad coefficients (float64):', 'info');
    logMessage(`  b0 = ${data.iir.b0.toFixed(8)}`, 'info');
    logMessage(`  b1 = ${data.iir.b1.toFixed(8)}`, 'info');
    logMessage(`  b2 = ${data.iir.b2.toFixed(8)}`, 'info');
    logMessage(`  a1 = ${data.iir.a1.toFixed(8)}`, 'info');
    logMessage(`  a2 = ${data.iir.a2.toFixed(8)}`, 'info');
    logMessage('=== PREDICTION OF THE NEXT OCCURRENCE OF THE TARGET PHASE ===', 'info');
    logMessage(`  Actual signal period: ${fmt(data.delay.period_samples, 2)} samples (${fmt(data.delay.period_ms, 2)} ms)`, 'info');
    logMessage(`  Delay that shifts the PHASE (Hilbert): ${fmt(data.delay.phase_delay_samples, 2)} samples`, 'info');
    logMessage(`  IIR group delay: ${fmt(data.delay.iir_delay_samples, 2)} samples — it delays the ENVELOPE, not the phase`, 'info');
    logMessage('  (the RBJ band-pass has exactly 0 phase at its center, so it does not enter here)', 'info');
    logMessage('  Formula: period - (hilbert_delay mod period)', 'info');
    const _residual = data.delay.period_samples > 0
        ? data.delay.phase_delay_samples % data.delay.period_samples : 0;
    logMessage(`  ${fmt(data.delay.period_samples, 2)} - ${fmt(_residual, 2)} = ${fmt(data.delay.total_delay_samples, 2)}`, 'info');
    logMessage(`  Recommended PREDICTION_DELAY: ${data.delay.recommended_prediction_delay} samples`, 'info');
    if (data.delay.recommended_clamped) {
        logMessage(`  (clamped: the exact value would be ${data.delay.recommended_raw_samples} samples, above the configurable maximum)`, 'warning');
    }

    // Sync delay-recommended-2 with delay-recommended (both IDs exist in the new index)
    const rec2 = document.getElementById('delay-recommended-2');
    if (rec2 && elements.delayRecommended) rec2.textContent = elements.delayRecommended.textContent;
    // Notify the topbar status chip
    const p = getCurrentParameters();
    window.updateSCFilter?.(p.center_freq, p.bandwidth);
}

async function sendToArduino() {
    const params = getCurrentParameters();

    try {
        elements.sendBtn.disabled = true;
        elements.sendBtn.textContent = 'Sending...';

        const response = await fetch(`${API_BASE}/api/send-to-arduino`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(params)
        });

        const data = await response.json();

        if (data.success) {
            logMessage(data.message, 'success');
        } else {
            logMessage(data.message, 'error');
        }
    } catch (error) {
        logMessage(`Error: ${error.message}`, 'error');
    } finally {
        elements.sendBtn.disabled = false;
        elements.sendBtn.textContent = '↑ Send to Arduino';
    }
}

async function resetArduino() {
    if (!confirm('Restore the default values (30 Hz) on the Arduino?')) {
        return;
    }

    try {
        elements.resetArduinoBtn.disabled = true;
        elements.resetArduinoBtn.textContent = 'Resetting...';

        const response = await fetch(`${API_BASE}/api/reset-arduino`, {
            method: 'POST'
        });

        const data = await response.json();

        if (data.success) {
            logMessage(data.message, 'success');
        } else {
            logMessage(data.message, 'error');
        }
    } catch (error) {
        logMessage(`Error: ${error.message}`, 'error');
    } finally {
        elements.resetArduinoBtn.disabled = false;
        elements.resetArduinoBtn.textContent = '⚠ Reset';
    }
}

// ===== PLOTTING FUNCTIONS =====
function initializePlot() {
    // Magnitude plot
    const magnitudeLayout = {
        title: {
            text: 'Magnitude',
            font: { color: '#A3A3A3', size: 16 }
        },
        xaxis: {
            title: 'Frequency (Hz)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3',
            range: [0, 100]
        },
        yaxis: {
            title: 'Magnitude (dB)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        paper_bgcolor: '#111111',
        plot_bgcolor: '#161616',
        font: { color: '#A3A3A3' },
        margin: { t: 50, r: 40, b: 50, l: 60 }
    };

    const magnitudeData = [{
        x: [],
        y: [],
        type: 'scatter',
        mode: 'lines',
        line: {
            color: '#60A5FA',
            width: 2
        },
        name: 'Magnitude'
    }];

    Plotly.newPlot('magnitude-plot', magnitudeData, magnitudeLayout, {
        responsive: true,
        displayModeBar: false
    });

    // Phase plot
    const phaseLayout = {
        title: {
            text: 'Phase',
            font: { color: '#A3A3A3', size: 16 }
        },
        xaxis: {
            title: 'Frequency (Hz)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3',
            range: [0, 100]
        },
        yaxis: {
            title: 'Phase (degrees)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        paper_bgcolor: '#111111',
        plot_bgcolor: '#161616',
        font: { color: '#A3A3A3' },
        margin: { t: 50, r: 40, b: 50, l: 60 }
    };

    const phaseData = [{
        x: [],
        y: [],
        type: 'scatter',
        mode: 'lines',
        line: {
            color: '#f59e0b',
            width: 2
        },
        name: 'Phase'
    }];

    Plotly.newPlot('phase-plot', phaseData, phaseLayout, {
        responsive: true,
        displayModeBar: false
    });
}

function updatePlot(plotData) {
    const centerFreq = parseFloat(elements.centerFreq.value);

    // Update magnitude plot
    const magnitudeData = [{
        x: plotData.frequency,
        y: plotData.magnitude_db,
        type: 'scatter',
        mode: 'lines',
        line: {
            color: '#60A5FA',
            width: 2
        },
        name: 'Magnitude'
    }];

    const magnitudeLayout = {
        title: {
            text: 'Magnitude',
            font: { color: '#A3A3A3', size: 16 }
        },
        xaxis: {
            title: 'Frequency (Hz)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3',
            range: [0, 100]
        },
        yaxis: {
            title: 'Magnitude (dB)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        paper_bgcolor: '#111111',
        plot_bgcolor: '#161616',
        font: { color: '#A3A3A3' },
        margin: { t: 50, r: 40, b: 50, l: 60 },
        shapes: [{
            type: 'line',
            x0: centerFreq,
            y0: 0,
            x1: centerFreq,
            y1: 1,
            yref: 'paper',
            line: {
                color: '#EF4444',
                width: 2,
                dash: 'dash'
            }
        }],
        annotations: [{
            x: centerFreq,
            y: 0.95,
            yref: 'paper',
            text: `Center: ${centerFreq} Hz`,
            showarrow: false,
            font: { color: '#EF4444', size: 12 },
            bgcolor: 'rgba(17, 17, 17, 0.9)',
            bordercolor: '#EF4444',
            borderwidth: 1,
            borderpad: 4
        }]
    };

    Plotly.react('magnitude-plot', magnitudeData, magnitudeLayout, {
        responsive: true,
        displayModeBar: false
    });

    // Update phase plot
    const phaseData = [{
        x: plotData.frequency,
        y: plotData.phase_degrees,
        type: 'scatter',
        mode: 'lines',
        line: {
            color: '#f59e0b',
            width: 2
        },
        name: 'Phase'
    }];

    const phaseLayout = {
        title: {
            text: 'Phase',
            font: { color: '#A3A3A3', size: 16 }
        },
        xaxis: {
            title: 'Frequency (Hz)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3',
            range: [0, 100]
        },
        yaxis: {
            title: 'Phase (degrees)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        paper_bgcolor: '#111111',
        plot_bgcolor: '#161616',
        font: { color: '#A3A3A3' },
        margin: { t: 50, r: 40, b: 50, l: 60 },
        shapes: [{
            type: 'line',
            x0: centerFreq,
            y0: 0,
            x1: centerFreq,
            y1: 1,
            yref: 'paper',
            line: {
                color: '#EF4444',
                width: 2,
                dash: 'dash'
            }
        }],
        annotations: [{
            x: centerFreq,
            y: 0.95,
            yref: 'paper',
            text: `Center: ${centerFreq} Hz`,
            showarrow: false,
            font: { color: '#EF4444', size: 12 },
            bgcolor: 'rgba(17, 17, 17, 0.9)',
            bordercolor: '#EF4444',
            borderwidth: 1,
            borderpad: 4
        }]
    };

    Plotly.react('phase-plot', phaseData, phaseLayout, {
        responsive: true,
        displayModeBar: false
    });
}

// ===== CONSOLE FUNCTIONS =====
function logMessage(message, level = 'info') {
    const timestamp = new Date().toLocaleTimeString('en-GB', {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit'
    });

    const line = document.createElement('div');
    line.className = `console-line log-${level}`;
    line.innerHTML = `<span class="console-timestamp">[${timestamp}]</span> ${message}`;

    elements.console.appendChild(line);
    elements.console.scrollTop = elements.console.scrollHeight;

    // Cap the number of lines
    while (elements.console.children.length > 100) {
        elements.console.removeChild(elements.console.firstChild);
    }
}

function clearConsole() {
    elements.console.innerHTML = '';
    logMessage('Console cleared', 'info');
}

// ===== REAL-TIME VISUALIZATION FUNCTIONS =====

function initializeRealtimePlots() {
    const commonLayout = {
        xaxis: {
            title: 'Time (s)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3',
            range: [0, windowTime],
            dtick: 0.1
        },
        paper_bgcolor: '#111111',
        plot_bgcolor: '#161616',
        font: { color: '#A3A3A3' },
        margin: { t: 30, r: 40, b: 50, l: 60 },
        showlegend: false
    };

    // Plot 1: Voltage (with pulse markers)
    const voltageLayout = {
        ...commonLayout,
        yaxis: {
            title: 'Voltage (V)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        showlegend: true,
        legend: {
            x: 0.02,
            y: 0.98,
            bgcolor: 'rgba(17, 17, 17, 0.9)',
            bordercolor: '#FF6B35',
            borderwidth: 1
        }
    };

    const voltageData = [
        {
            x: [],
            y: [],
            type: 'scatter',
            mode: 'lines',
            name: 'Voltage',
            line: { color: '#10B981', width: 1.5, shape: 'spline', smoothing: 1.3 }
        },
        {
            x: [],
            y: [],
            type: 'scatter',
            mode: 'markers',
            name: 'Detected pulses',
            marker: {
                color: '#ef4444',
                size: 10,
                symbol: 'diamond'
            }
        }
    ];

    Plotly.newPlot('voltage-plot', voltageData, voltageLayout, {
        responsive: true,
        displayModeBar: false
    });

    // Plot 2: Filtered signal (with pulse markers)
    const filteredLayout = {
        ...commonLayout,
        yaxis: {
            title: 'Filtered signal',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        showlegend: true,
        legend: {
            x: 0.02,
            y: 0.98,
            bgcolor: 'rgba(17, 17, 17, 0.9)',
            bordercolor: '#FF6B35',
            borderwidth: 1
        }
    };

    const filteredData = [
        {
            x: [],
            y: [],
            type: 'scatter',
            mode: 'lines',
            name: 'Filtered',
            line: { color: '#60A5FA', width: 1.5, shape: 'spline', smoothing: 1.3 }
        },
        {
            x: [],
            y: [],
            type: 'scatter',
            mode: 'markers',
            name: 'Detected pulses',
            marker: {
                color: '#ef4444',
                size: 10,
                symbol: 'diamond'
            }
        }
    ];

    Plotly.newPlot('filtered-plot', filteredData, filteredLayout, {
        responsive: true,
        displayModeBar: false
    });

    // Plot 3: Magnitude (millivolts)
    const magnitudeThresholdValue = parseFloat(elements.magnitudeThreshold.value);
    const magnitudeLayout = {
        ...commonLayout,
        yaxis: {
            title: 'Magnitude (mV)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        shapes: [
            // [0] Detection zone (signal > threshold = active) — subtle green
            {
                type: 'rect',
                xref: 'paper', yref: 'y',
                x0: 0, x1: 1,
                y0: magnitudeThresholdValue, y1: 2000,
                fillcolor: 'rgba(16, 185, 129, 0.07)',
                line: { width: 0 },
                layer: 'below'
            },
            // [1] Threshold line — dashed red
            {
                type: 'line',
                x0: 0, x1: 1,
                xref: 'paper',
                y0: magnitudeThresholdValue,
                y1: magnitudeThresholdValue,
                line: { color: '#ef4444', width: 2, dash: 'dash' }
            }
        ],
        annotations: [{
            x: 0.99,
            xref: 'paper',
            y: magnitudeThresholdValue,
            text: `≥ ${magnitudeThresholdValue.toFixed(1)} mV`,
            showarrow: false,
            font: { color: '#ef4444', size: 10 },
            xanchor: 'right',
            bgcolor: 'rgba(17, 17, 17, 0.9)',
            bordercolor: '#ef4444',
            borderwidth: 1,
            borderpad: 3
        }]
    };

    const magnitudeData = [
        {
            x: [],
            y: [],
            type: 'scatter',
            mode: 'lines',
            name: 'Magnitude',
            line: { color: '#EC4899', width: 2, shape: 'spline', smoothing: 1.3 }
        }
    ];

    Plotly.newPlot('magnitude-stream-plot', magnitudeData, magnitudeLayout, {
        responsive: true,
        displayModeBar: false
    });

    // Plot 4: Phase
    const phaseThresholdDegrees = parseFloat(elements.phaseThreshold.value);
    const phaseTargetDegrees = parseFloat(elements.phaseTarget.value);
    const phaseLayout = {
        ...commonLayout,
        yaxis: {
            title: 'Phase (degrees)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        shapes: [
            // [0] Detection zone (between ±threshold) — subtle green
            {
                type: 'rect',
                xref: 'paper', yref: 'y',
                x0: 0, x1: 1,
                y0: -phaseThresholdDegrees, y1: phaseThresholdDegrees,
                fillcolor: 'rgba(16, 185, 129, 0.07)',
                line: { width: 0 },
                layer: 'below'
            },
            // [1] Upper threshold — dashed red
            {
                type: 'line',
                xref: 'paper',
                x0: 0, x1: 1,
                y0: phaseThresholdDegrees, y1: phaseThresholdDegrees,
                line: { color: '#ef4444', width: 2, dash: 'dash' }
            },
            // [2] Lower threshold — dashed red
            {
                type: 'line',
                xref: 'paper',
                x0: 0, x1: 1,
                y0: -phaseThresholdDegrees, y1: -phaseThresholdDegrees,
                line: { color: '#ef4444', width: 2, dash: 'dash' }
            },
            // [3] Target phase — dotted green
            {
                type: 'line',
                xref: 'paper',
                x0: 0, x1: 1,
                y0: phaseTargetDegrees, y1: phaseTargetDegrees,
                line: { color: '#10B981', width: 1.5, dash: 'dot' }
            }
        ],
        annotations: [
            // [0] Upper threshold
            {
                x: 0.99,
                xref: 'paper',
                y: phaseThresholdDegrees,
                text: `+${phaseThresholdDegrees.toFixed(0)}°`,
                showarrow: false,
                font: { color: '#ef4444', size: 10 },
                xanchor: 'right',
                bgcolor: 'rgba(17, 17, 17, 0.9)',
                bordercolor: '#ef4444',
                borderwidth: 1,
                borderpad: 3
            },
            // [1] Lower threshold
            {
                x: 0.99,
                xref: 'paper',
                y: -phaseThresholdDegrees,
                text: `-${phaseThresholdDegrees.toFixed(0)}°`,
                showarrow: false,
                font: { color: '#ef4444', size: 10 },
                xanchor: 'right',
                bgcolor: 'rgba(17, 17, 17, 0.9)',
                bordercolor: '#ef4444',
                borderwidth: 1,
                borderpad: 3
            },
            // [2] Target phase
            {
                x: 0.01,
                xref: 'paper',
                y: phaseTargetDegrees,
                text: `target: ${phaseTargetDegrees.toFixed(0)}°`,
                showarrow: false,
                font: { color: '#10B981', size: 10 },
                xanchor: 'left',
                bgcolor: 'rgba(17, 17, 17, 0.9)',
                bordercolor: '#10B981',
                borderwidth: 1,
                borderpad: 3
            }
        ]
    };

    const phaseData = [
        {
            x: [],
            y: [],
            type: 'scatter',
            mode: 'lines',
            name: 'Phase',
            line: { color: '#f59e0b', width: 1.5, shape: 'spline', smoothing: 1.3 }
        }
    ];

    Plotly.newPlot('phase-stream-plot', phaseData, phaseLayout, {
        responsive: true,
        displayModeBar: false
    });
}

function toggleDataStream() {
    if (!isStreamingActive) {
        startDataStream();
    } else {
        stopDataStream();
    }
}

function startDataStream() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws/data`;

    wsData = new WebSocket(wsUrl, wsProtocols());
    let baseSampleIndex = null;
    let sampleInterval = 1.0 / STREAM_SAMPLE_RATE;
    let startTimeFallback = null;

    wsData.onopen = () => {
        isStreamingActive = true;
        elements.toggleStreamBtn.innerHTML = '<span class="icon"><svg viewBox="0 0 24 24"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg></span><span class="btn-text">Stop Stream</span>';
        elements.toggleStreamBtn.classList.remove('btn-primary');
        elements.toggleStreamBtn.classList.add('btn-warning');
        elements.startRecordingBtn.disabled = false; // Enable recording once the stream starts
        logMessage(`Data stream started (~${STREAM_SAMPLE_RATE} Hz)`, 'success');
        window.updateSCStream?.(true);

        // Initialize plots
        initializeRealtimePlots();
        initializeFFTPlot();

        // Reset buffers
        dataBuffers.time.clear();
        dataBuffers.voltage.clear();
        dataBuffers.filtered.clear();
        dataBuffers.magnitude.clear();
        dataBuffers.phase.clear();
        dataBuffers.pulseTime.length = 0;
        dataBuffers.pulseVoltage.length = 0;
        dataBuffers.pulseFiltered.length = 0;

        // Reset pulse edge detection
        wasInPulse = false;

        // Start the unified render loop (rAF + TARGET_FPS cap).
        startRenderLoop();
    };

    wsData.onmessage = (event) => {
        const msg = JSON.parse(event.data);

        // Handle FFT data
        if (msg.type === 'fft') {
            if (spectrogramMode) {
                updateSpectrogramPlot(msg);
            } else {
                updateFFTPlot(msg);
            }
            return;
        }

        if (msg.type === 'data') {
            if (typeof msg.sample_rate === 'number' && msg.sample_rate > 0) {
                sampleInterval = 1.0 / msg.sample_rate;
            }

            let relativeTime = 0;
            if (typeof msg.sample_index === 'number') {
                if (baseSampleIndex === null || msg.sample_index < baseSampleIndex) {
                    baseSampleIndex = msg.sample_index;
                }
                relativeTime = (msg.sample_index - baseSampleIndex) * sampleInterval;
            } else {
                const referenceTimestamp = typeof msg.timestamp === 'number'
                    ? msg.timestamp
                    : (typeof msg.host_timestamp === 'number' ? msg.host_timestamp : Date.now() / 1000);

                if (startTimeFallback === null) {
                    startTimeFallback = referenceTimestamp;
                }
                relativeTime = referenceTimestamp - startTimeFallback;
            }

            // 1012 Hz hot path: ONLY write to the buffers. Rendering is driven
            // by a single independent requestAnimationFrame loop.
            dataBuffers.time.push(relativeTime);
            dataBuffers.voltage.push(msg.voltage);
            dataBuffers.filtered.push(msg.filtered);
            dataBuffers.magnitude.push(msg.magnitude);
            dataBuffers.phase.push(msg.phase_degrees);

            // Pulses on the Arduino rising edge
            if (msg.pulse_active && !wasInPulse) {
                dataBuffers.pulseTime.push(relativeTime);
                dataBuffers.pulseVoltage.push(msg.voltage);
                dataBuffers.pulseFiltered.push(msg.filtered);
            }
            wasInPulse = msg.pulse_active;

            // CFC/MVL — accumulate only. The complex plane and the time series
            // are drawn by the rAF loop (not Plotly.react per sample).
            if (msg.mvl !== undefined && msg.mvl > 0) {
                pushMVLSample(msg.mvl_normalized ?? 0, msg.mvl_phase_degrees, msg.mvl);
            }

            // β phase / HFO amplitude histogram — accumulate in the ring buffer only.
            if (typeof msg.phase_degrees === 'number' && typeof msg.hfo_envelope === 'number') {
                pushPhaseAmpSample(msg.phase_degrees, msg.hfo_envelope);
            }

            // Drop old pulses (outside the visible window). Pulses are sparse
            // (tens per second at most), so .shift() on a native Array is not a
            // bottleneck here.
            const windowStart = relativeTime - windowTime;
            while (dataBuffers.pulseTime.length > 0 && dataBuffers.pulseTime[0] < windowStart) {
                dataBuffers.pulseTime.shift();
                dataBuffers.pulseVoltage.shift();
                dataBuffers.pulseFiltered.shift();
            }

            // Mark dirty; the rAF gate decides when to redraw.
            renderDirty = true;
        }
    };

    wsData.onerror = (error) => {
        console.error('WebSocket data error:', error);
        logMessage('Data stream error', 'error');
        stopDataStream();
    };

    wsData.onclose = () => {
        if (isStreamingActive) {
            logMessage('Data stream closed', 'warning');
            stopDataStream();
        }
    };
}

function stopDataStream() {
    window.updateSCStream?.(false);
    if (wsData) {
        wsData.close();
        wsData = null;
    }

    // Stop the unified render loop.
    stopRenderLoop();

    isStreamingActive = false;

    // Reset the pause state
    isPaused = false;
    const pauseBtn = document.getElementById('pause-btn');
    if (pauseBtn) {
        pauseBtn.classList.remove('btn-active');
        pauseBtn.querySelector('.btn-text').textContent = 'Pause';
        pauseBtn.querySelector('.pause-icon').style.display = 'inline';
        pauseBtn.querySelector('.play-icon').style.display = 'none';
    }

    elements.toggleStreamBtn.innerHTML = '<span class="icon"><svg viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span><span class="btn-text">Start Stream</span>';
    elements.toggleStreamBtn.classList.remove('btn-warning');
    elements.toggleStreamBtn.classList.add('btn-primary');
    elements.startRecordingBtn.disabled = true; // Disable recording once the stream stops

    // If a recording is active, stop it automatically
    if (isRecording) {
        stopRecording();
    }

    logMessage('Data stream stopped', 'info');
}

// ===== UNIFIED RENDER LOOP =====
// Strict receive/render separation. The WS writes into the buffers and sets
// renderDirty. A single rAF loop drains the flag with an FPS cap and frame drop.
let animationFrameId = null;
let renderDirty = false;
let lastRenderMs = 0;
const TARGET_FPS = 30;
const FRAME_INTERVAL_MS = 1000 / TARGET_FPS;
let renderLoopRunning = false;

function startRenderLoop() {
    if (renderLoopRunning) return;
    renderLoopRunning = true;
    lastRenderMs = 0;
    const tick = (nowMs) => {
        if (!renderLoopRunning) {
            animationFrameId = null;
            return;
        }
        animationFrameId = requestAnimationFrame(tick);
        if (isPaused || !renderDirty) return;
        // FPS gate: if the last render was <33 ms ago, skip this frame.
        if (nowMs - lastRenderMs < FRAME_INTERVAL_MS) return;
        lastRenderMs = nowMs;
        renderDirty = false;
        try {
            performPlotUpdate();
            if (cfcRenderEnabled) renderCFCFrame();
        } catch (e) {
            console.error('Render frame error:', e);
        }
    };
    animationFrameId = requestAnimationFrame(tick);
}

function stopRenderLoop() {
    renderLoopRunning = false;
    if (animationFrameId !== null) {
        cancelAnimationFrame(animationFrameId);
        animationFrameId = null;
    }
    renderDirty = false;
}

function applyYScale() {
    const yAxisConfig = yScaleMode === 'manual'
        ? { autorange: false, range: [yScaleMin, yScaleMax] }
        : { autorange: true, range: undefined };

    ['voltage-plot', 'filtered-plot'].forEach(id => {
        Plotly.relayout(id, {
            'yaxis.autorange': yAxisConfig.autorange,
            'yaxis.range': yAxisConfig.range
        });
    });
}

function performPlotUpdate() {
    if (dataBuffers.time.length === 0) return;

    // Take only the visible tail (window + margin) so we don't ship 12k points
    // to Plotly when the user picked a 0.5 s window.
    const tailN = Math.max(maxPoints, 64);
    const t  = dataBuffers.time.tail(tailN);
    const v  = dataBuffers.voltage.tail(tailN);
    const f  = dataBuffers.filtered.tail(tailN);
    const m  = dataBuffers.magnitude.tail(tailN);
    const ph = dataBuffers.phase.tail(tailN);

    const maxTime = t[t.length - 1];
    const minTime = Math.max(0, maxTime - windowTime);
    const xAxisRange = [minTime, maxTime];

    const yLayout = {};
    if (yScaleMode === 'manual') {
        yLayout['yaxis.autorange'] = false;
        yLayout['yaxis.range'] = [yScaleMin, yScaleMax];
    }

    // Plotly accepts TypedArrays; this avoids the Array<Number> conversion.
    Plotly.update('voltage-plot',
        { x: [t, dataBuffers.pulseTime], y: [v, dataBuffers.pulseVoltage] },
        { 'xaxis.range': xAxisRange, ...yLayout }
    );
    Plotly.update('filtered-plot',
        { x: [t, dataBuffers.pulseTime], y: [f, dataBuffers.pulseFiltered] },
        { 'xaxis.range': xAxisRange, ...yLayout }
    );
    Plotly.update('magnitude-stream-plot',
        { x: [t], y: [m] },
        { 'xaxis.range': xAxisRange }
    );
    Plotly.update('phase-stream-plot',
        { x: [t], y: [ph] },
        { 'xaxis.range': xAxisRange }
    );
}

// ===== FFT VISUALIZATION FUNCTIONS =====

// EEG band configuration for the visualization
const EEG_BANDS = {
    alpha: { min: 8, max: 13, color: 'rgba(76, 175, 80, 0.4)', lineColor: '#4CAF50', name: 'Alpha' },
    beta: { min: 13, max: 30, color: 'rgba(33, 150, 243, 0.4)', lineColor: '#2196F3', name: 'Beta' },
    gamma: { min: 30, max: 60, color: 'rgba(156, 39, 176, 0.4)', lineColor: '#9C27B0', name: 'Gamma' }
};

let fftPlotInitialized = false;
let spectrogramMode = false;
let spectrogramPlotInitialized = false;

function initializeFFTPlot() {
    // Shapes for the frequency bands (colored background areas)
    const bandShapes = [
        // Alpha band (8-13 Hz)
        {
            type: 'rect',
            xref: 'x',
            yref: 'paper',
            x0: EEG_BANDS.alpha.min,
            x1: EEG_BANDS.alpha.max,
            y0: 0,
            y1: 1,
            fillcolor: EEG_BANDS.alpha.color,
            line: { width: 0 },
            layer: 'below'
        },
        // Beta band (13-30 Hz)
        {
            type: 'rect',
            xref: 'x',
            yref: 'paper',
            x0: EEG_BANDS.beta.min,
            x1: EEG_BANDS.beta.max,
            y0: 0,
            y1: 1,
            fillcolor: EEG_BANDS.beta.color,
            line: { width: 0 },
            layer: 'below'
        },
        // Gamma band (30-60 Hz)
        {
            type: 'rect',
            xref: 'x',
            yref: 'paper',
            x0: EEG_BANDS.gamma.min,
            x1: EEG_BANDS.gamma.max,
            y0: 0,
            y1: 1,
            fillcolor: EEG_BANDS.gamma.color,
            line: { width: 0 },
            layer: 'below'
        }
    ];

    // Annotations with the band names
    const bandAnnotations = [
        {
            x: (EEG_BANDS.alpha.min + EEG_BANDS.alpha.max) / 2,
            y: 1.02,
            xref: 'x',
            yref: 'paper',
            text: `<b>${EEG_BANDS.alpha.name}</b><br>(8-13 Hz)`,
            showarrow: false,
            font: { color: EEG_BANDS.alpha.lineColor, size: 11 },
            bgcolor: 'rgba(0, 0, 0, 0.6)',
            borderpad: 3
        },
        {
            x: (EEG_BANDS.beta.min + EEG_BANDS.beta.max) / 2,
            y: 1.02,
            xref: 'x',
            yref: 'paper',
            text: `<b>${EEG_BANDS.beta.name}</b><br>(13-30 Hz)`,
            showarrow: false,
            font: { color: EEG_BANDS.beta.lineColor, size: 11 },
            bgcolor: 'rgba(0, 0, 0, 0.6)',
            borderpad: 3
        },
        {
            x: (EEG_BANDS.gamma.min + EEG_BANDS.gamma.max) / 2,
            y: 1.02,
            xref: 'x',
            yref: 'paper',
            text: `<b>${EEG_BANDS.gamma.name}</b><br>(30-60 Hz)`,
            showarrow: false,
            font: { color: EEG_BANDS.gamma.lineColor, size: 11 },
            bgcolor: 'rgba(0, 0, 0, 0.6)',
            borderpad: 3
        }
    ];

    const fftLayout = {
        title: {
            text: 'Waiting for data — Welch PSD (8×2s)...',
            font: { color: '#A3A3A3', size: 14 }
        },
        xaxis: {
            title: 'Frequency (Hz)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3',
            range: [1, 250],
            dtick: 50
        },
        yaxis: {
            title: 'Power (dB)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        paper_bgcolor: '#111111',
        plot_bgcolor: '#161616',
        font: { color: '#A3A3A3' },
        margin: { t: 60, r: 40, b: 50, l: 60 },
        shapes: bandShapes,
        annotations: bandAnnotations,
        showlegend: true,
        legend: {
            x: 0.98,
            y: 0.98,
            xanchor: 'right',
            bgcolor: 'rgba(17, 17, 17, 0.9)',
            bordercolor: '#FF6B35',
            borderwidth: 1,
            font: { size: 10 }
        }
    };

    // Empty initial trace for the spectrum
    const fftData = [{
        x: [],
        y: [],
        type: 'scatter',
        mode: 'lines',
        name: 'Spectrum',
        line: { color: '#FF8C42', width: 2 },
        fill: 'tozeroy',
        fillcolor: 'rgba(255, 140, 66, 0.15)'
    },
    // Marker for the dominant frequency
    {
        x: [],
        y: [],
        type: 'scatter',
        mode: 'markers+text',
        name: 'Dominant',
        marker: { color: '#ef4444', size: 12, symbol: 'diamond' },
        textposition: 'top center',
        textfont: { color: '#ef4444', size: 11 }
    }];

    Plotly.newPlot('fft-plot', fftData, fftLayout, {
        responsive: true,
        displayModeBar: 'hover',
        scrollZoom: true
    });

    fftPlotInitialized = true;
}

function updateFFTPlot(fftData) {
    if (!fftPlotInitialized) {
        initializeFFTPlot();
    }

    // Determine which band the dominant frequency falls into
    let dominantBand = 'Gamma';
    let dominantColor = EEG_BANDS.gamma.lineColor;
    if (fftData.dominant_freq >= EEG_BANDS.alpha.min && fftData.dominant_freq < EEG_BANDS.alpha.max) {
        dominantBand = 'Alpha';
        dominantColor = EEG_BANDS.alpha.lineColor;
    } else if (fftData.dominant_freq >= EEG_BANDS.beta.min && fftData.dominant_freq < EEG_BANDS.beta.max) {
        dominantBand = 'Beta';
        dominantColor = EEG_BANDS.beta.lineColor;
    }

    // Update the spectrum data
    const updateData = {
        x: [fftData.frequencies, [fftData.dominant_freq]],
        y: [fftData.power_spectrum, [fftData.dominant_power_db]],
        text: [null, [`${fftData.dominant_freq.toFixed(1)} Hz`]]
    };

    // Update the title with the dominant frequency information
    const windowSeconds = fftData.window_seconds || 2;
    const nWindows = fftData.n_windows || 8;
    const titleText = `Welch PSD (${nWindows}×${windowSeconds}s) | Dominant: <b>${fftData.dominant_freq.toFixed(1)} Hz</b> (${dominantBand}) | ${fftData.dominant_power_db.toFixed(1)} dB`;

    Plotly.update('fft-plot', updateData, {
        title: {
            text: titleText,
            font: { color: '#A3A3A3', size: 14 }
        },
        // Update the dominant marker color according to the band
        'marker.color': [null, dominantColor]
    });
}

// ===== SPECTROGRAM FUNCTIONS =====

function initializeSpectrogramPlot() {
    const spectrogramLayout = {
        title: {
            text: 'Waiting for data — Spectrogram...',
            font: { color: '#A3A3A3', size: 14 }
        },
        xaxis: {
            title: 'Time (s)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        yaxis: {
            title: 'Frequency (Hz)',
            gridcolor: '#1E1E1E',
            color: '#A3A3A3'
        },
        paper_bgcolor: '#111111',
        plot_bgcolor: '#161616',
        font: { color: '#A3A3A3' },
        margin: { t: 60, r: 40, b: 50, l: 60 },
        shapes: [
            // Horizontal lines delimiting the EEG bands
            { type: 'line', xref: 'paper', x0: 0, x1: 1, y0: EEG_BANDS.alpha.min, y1: EEG_BANDS.alpha.min,
              line: { color: EEG_BANDS.alpha.lineColor, width: 1, dash: 'dot' } },
            { type: 'line', xref: 'paper', x0: 0, x1: 1, y0: EEG_BANDS.alpha.max, y1: EEG_BANDS.alpha.max,
              line: { color: EEG_BANDS.alpha.lineColor, width: 1, dash: 'dot' } },
            { type: 'line', xref: 'paper', x0: 0, x1: 1, y0: EEG_BANDS.beta.max, y1: EEG_BANDS.beta.max,
              line: { color: EEG_BANDS.beta.lineColor, width: 1, dash: 'dot' } },
            { type: 'line', xref: 'paper', x0: 0, x1: 1, y0: EEG_BANDS.gamma.max, y1: EEG_BANDS.gamma.max,
              line: { color: EEG_BANDS.gamma.lineColor, width: 1, dash: 'dot' } }
        ]
    };

    const spectrogramData = [{
        z: [[]],
        type: 'heatmap',
        colorscale: 'Viridis',
        colorbar: {
            title: { text: 'dB', font: { color: '#A3A3A3' } },
            tickfont: { color: '#A3A3A3' }
        },
        hoverongaps: false
    }];

    Plotly.newPlot('fft-plot', spectrogramData, spectrogramLayout, {
        responsive: true,
        displayModeBar: 'hover',
        scrollZoom: true
    });

    spectrogramPlotInitialized = true;
}

function updateSpectrogramPlot(fftData) {
    if (!fftData.spectrogram || !fftData.spectrogram.power_matrix ||
        fftData.spectrogram.power_matrix.length === 0) {
        return;
    }

    if (!spectrogramPlotInitialized) {
        initializeSpectrogramPlot();
    }

    const specData = fftData.spectrogram;

    // Transpose: a Plotly heatmap is z[y][x] and we want frequency on Y, time on X
    // power_matrix is [time_columns][freq_bins], we need [freq_bins][time_columns]
    const nCols = specData.power_matrix.length;
    const nFreqs = specData.power_matrix[0].length;
    const zTransposed = [];
    for (let f = 0; f < nFreqs; f++) {
        const row = [];
        for (let t = 0; t < nCols; t++) {
            row.push(specData.power_matrix[t][f]);
        }
        zTransposed.push(row);
    }

    // X axis: time relative to the first point, in seconds
    const t0 = specData.times[0];
    const xTimes = specData.times.map(t => (t - t0).toFixed(1));

    const titleText = `Spectrogram | ${nCols} columns | Dominant: <b>${fftData.dominant_freq.toFixed(1)} Hz</b> | ${fftData.dominant_power_db.toFixed(1)} dB`;

    Plotly.update('fft-plot',
        { z: [zTransposed], x: [xTimes], y: [specData.frequencies] },
        { title: { text: titleText, font: { color: '#A3A3A3', size: 14 } } }
    );
}

function toggleSpectrogramMode() {
    spectrogramMode = !spectrogramMode;

    // Update the button label
    const btn = document.getElementById('toggle-spectrogram-btn');
    if (btn) {
        btn.textContent = spectrogramMode ? 'View PSD' : 'View Spectrogram';
    }

    // Re-initialize the matching plot
    if (spectrogramMode) {
        fftPlotInitialized = false;
        spectrogramPlotInitialized = false;
        initializeSpectrogramPlot();
    } else {
        spectrogramPlotInitialized = false;
        fftPlotInitialized = false;
        initializeFFTPlot();
    }
}

// ===== RECORDING FUNCTIONS =====

async function startRecording() {
    const filename = elements.recordingName.value.trim() || null;

    try {
        elements.startRecordingBtn.disabled = true;

        const response = await fetch(`${API_BASE}/api/recording/start`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filename })
        });

        const data = await response.json();

        if (data.success) {
            isRecording = true;
            updateRecordingUI(true, data.filename);
            logMessage(data.message, 'success');

            // Start polling the status periodically
            startRecordingStatusPolling();
        } else {
            logMessage(data.message, 'warning');
            elements.startRecordingBtn.disabled = false;
        }
    } catch (error) {
        logMessage(`Failed to start recording: ${error.message}`, 'error');
        elements.startRecordingBtn.disabled = false;
    }
}

async function stopRecording() {
    try {
        elements.stopRecordingBtn.disabled = true;

        const response = await fetch(`${API_BASE}/api/recording/stop`, {
            method: 'POST'
        });

        const data = await response.json();

        if (data.success) {
            isRecording = false;
            updateRecordingUI(false);
            stopRecordingStatusPolling();

            const message = `Recording finished: ${data.samples_recorded} samples in ${data.duration_seconds.toFixed(1)}s`;
            logMessage(message, 'success');
        } else {
            logMessage(data.message, 'warning');
            elements.stopRecordingBtn.disabled = false;
        }
    } catch (error) {
        logMessage(`Failed to stop recording: ${error.message}`, 'error');
        elements.stopRecordingBtn.disabled = false;
    }
}

function updateRecordingUI(recording, filename = null) {
    // Get the container of the name form-group
    const nameFormGroup = elements.recordingName.closest('.form-group');

    if (recording) {
        // Recording mode
        elements.recordingStatus.className = 'recording-status status-recording';
        elements.recordingStatus.querySelector('.status-text').textContent = 'Recording';
        elements.recordingInfo.style.display = 'block';
        elements.recordingFilename.textContent = filename || '-';
        elements.startRecordingBtn.style.display = 'none';
        elements.stopRecordingBtn.style.display = 'block';
        elements.stopRecordingBtn.disabled = false;
        elements.recordingName.disabled = true;
        // Hide the name field while recording to save space
        if (nameFormGroup) nameFormGroup.style.display = 'none';
    } else {
        // Idle mode
        elements.recordingStatus.className = 'recording-status status-idle';
        elements.recordingStatus.querySelector('.status-text').textContent = 'Not recording';
        elements.recordingInfo.style.display = 'none';
        elements.startRecordingBtn.style.display = 'block';
        elements.stopRecordingBtn.style.display = 'none';
        elements.startRecordingBtn.disabled = !isStreamingActive;
        elements.recordingName.disabled = false;
        elements.recordingName.value = '';
        // Show the name field when not recording
        if (nameFormGroup) nameFormGroup.style.display = 'block';
    }
}

function updateRecordingStatusFromServer(data) {
    if (data.is_recording !== isRecording) {
        isRecording = data.is_recording;
        updateRecordingUI(isRecording, data.filename);

        if (isRecording) {
            startRecordingStatusPolling();
        } else {
            stopRecordingStatusPolling();
        }
    }
    window.updateSCRecording?.(data.is_recording, data.duration_str);
}

function startRecordingStatusPolling() {
    if (recordingStatusInterval) {
        clearInterval(recordingStatusInterval);
    }

    recordingStatusInterval = setInterval(async () => {
        try {
            const response = await fetch(`${API_BASE}/api/recording/status`);
            const data = await response.json();

            if (data.is_recording) {
                elements.recordingSamples.textContent = data.samples_recorded.toLocaleString();
                elements.recordingDuration.textContent = `${data.duration_seconds.toFixed(1)}s`;
            }
        } catch (error) {
            console.error('Failed to fetch the recording status:', error);
        }
    }, 1000); // Refresh once per second
}

function stopRecordingStatusPolling() {
    if (recordingStatusInterval) {
        clearInterval(recordingStatusInterval);
        recordingStatusInterval = null;
    }
}

// The modal is driven ONLY by the .open class, which is what the CSS defines
// (.modal { display:none } / .modal.open { display:flex }). app.js used to write
// style.display inline while proto.js toggled the class on the same buttons: two
// competing mechanisms, with the inline style always winning.
async function showRecordingsModal() {
    elements.recordingsModal.classList.add('open');
    await loadRecordingsList();
}

function closeRecordingsModal() {
    elements.recordingsModal.classList.remove('open');
}

async function loadRecordingsList() {
    try {
        elements.recordingsList.innerHTML = '<p class="loading-text">Loading recordings...</p>';

        const response = await fetch(`${API_BASE}/api/recordings`);
        const data = await response.json();

        if (data.success && data.recordings.length > 0) {
            let html = '<div class="recordings-grid">';

            data.recordings.forEach(recording => {
                const date = new Date(recording.modified).toLocaleString('en-GB');
                html += `
                    <div class="recording-item">
                        <div class="recording-icon"><svg viewBox="0 0 24 24" width="24" height="24" stroke="currentColor" stroke-width="2" fill="none"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg></div>
                        <div class="recording-details">
                            <div class="recording-name">${recording.filename}</div>
                            <div class="recording-meta">
                                <span>${recording.size_mb} MB</span>
                                <span>•</span>
                                <span>${date}</span>
                            </div>
                        </div>
                        <div class="recording-actions">
                            <button class="btn btn-sm btn-primary" onclick="downloadRecording('${recording.filename}')">
                                <span class="icon"><svg viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg></span>
                                Download
                            </button>
                            <button class="btn btn-sm btn-danger" onclick="deleteRecording('${recording.filename}')">
                                <span class="icon"><svg viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg></span>
                                Delete
                            </button>
                        </div>
                    </div>
                `;
            });

            html += '</div>';
            elements.recordingsList.innerHTML = html;
        } else {
            elements.recordingsList.innerHTML = '<p class="empty-text">No recordings available</p>';
        }
    } catch (error) {
        elements.recordingsList.innerHTML = '<p class="error-text">Failed to load recordings</p>';
        logMessage(`Failed to load recordings: ${error.message}`, 'error');
    }
}

async function downloadRecording(filename) {
    // fetch + blob instead of window.location.href: a browser navigation does
    // not carry the X-API-Key header, so with ADBS_API_KEY configured every
    // download returned 401.
    let objectUrl = null;
    try {
        logMessage(`Downloading: ${filename}`, 'info');

        const response = await fetch(
            `${API_BASE}/api/recordings/${encodeURIComponent(filename)}`
        );
        if (!response.ok) {
            const detail = response.status === 401
                ? 'unauthorized (check the API key)'
                : `HTTP ${response.status}`;
            logMessage(`Failed to download ${filename}: ${detail}`, 'error');
            return;
        }

        const blob = await response.blob();
        objectUrl = URL.createObjectURL(blob);

        const link = document.createElement('a');
        link.href = objectUrl;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        link.remove();

        logMessage(`Download finished: ${filename}`, 'success');
    } catch (error) {
        logMessage(`Download error: ${error.message}`, 'error');
    } finally {
        if (objectUrl) {
            // Release after giving the browser time to start the download.
            setTimeout(() => URL.revokeObjectURL(objectUrl), 10000);
        }
    }
}

async function deleteRecording(filename) {
    if (!confirm(`Delete the recording "${filename}"?`)) {
        return;
    }

    try {
        const response = await fetch(`${API_BASE}/api/recordings/${filename}`, {
            method: 'DELETE'
        });

        const data = await response.json();

        if (data.success) {
            logMessage(data.message, 'success');
            await loadRecordingsList(); // Reload the list
        } else {
            logMessage(data.message, 'error');
        }
    } catch (error) {
        logMessage(`Delete error: ${error.message}`, 'error');
    }
}

// ===== CFC / MVL (Cross-Frequency Coupling) =====

const COMPLEX_BUFFER_MAX = 200;     // Historical vectors in the complex plane
const PHASE_AMP_BUFFER_MAX = 5000;  // ~5s @ 1000Hz
const PHASE_HIST_NBINS = 18;        // β phase bins (every 20°)
const MVL_TIME_PLOT_MAXPOINTS = 4000; // Cap delegated to Plotly's C/WASM engine
const MVL_MIN_PUSH_INTERVAL_MS = 250;  // minimum pace of the MVL time series

// Typed ring buffers — no .shift(). All preallocated.
const complexBuf_re   = new RingBuffer(COMPLEX_BUFFER_MAX, Float32Array);
const complexBuf_im   = new RingBuffer(COMPLEX_BUFFER_MAX, Float32Array);
const phaseAmpBuf_ph  = new RingBuffer(PHASE_AMP_BUFFER_MAX, Float32Array);
const phaseAmpBuf_amp = new RingBuffer(PHASE_AMP_BUFFER_MAX, Float32Array);

// Queue of MVL/time samples not yet injected into Plotly. Plotly keeps the
// history internally through extendTraces+maxPoints; here we only hold the new
// samples pending since the last frame.
let mvlPendingX = [];
let mvlPendingY = [];
let mvlStreamStartMs = 0;     // Absolute time origin for the X axis
let mvlLastReadout = null;    // {mvlNorm, phaseDeg, mvlMv} for the readouts
let mvlLastPushed = null;     // last inserted pair, used for deduplication
let mvlMaxRadius = 0;         // largest radius seen, used to autoscale the complex plane

let mvlTimeRangeSeconds = 30;
let cfcRenderEnabled = false;   // Turned on by the proto.js initializers
let cfcDirty = false;           // Redraw request for the rAF loop

function initializeMVLComplexPlane() {
    // Reference unit circle r=0.5 (typical reach of the scaled MVL)
    const refTheta = [];
    const refRX = [];
    const refRY = [];
    const refUnitX = [];
    const refUnitY = [];
    for (let a = 0; a <= 360; a += 6) {
        const rad = a * Math.PI / 180;
        refRX.push(0.5 * Math.cos(rad));
        refRY.push(0.5 * Math.sin(rad));
        refUnitX.push(Math.cos(rad));
        refUnitY.push(Math.sin(rad));
        refTheta.push(a);
    }

    const traces = [
        // [0] Circle r=1 (outer reference)
        { x: refUnitX, y: refUnitY, mode: 'lines',
          line: { color: 'rgba(150,150,150,0.18)', width: 1, dash: 'dot' },
          hoverinfo: 'skip', showlegend: false },
        // [1] Circle r=0.5 (inner reference)
        { x: refRX, y: refRY, mode: 'lines',
          line: { color: 'rgba(150,150,150,0.12)', width: 1, dash: 'dot' },
          hoverinfo: 'skip', showlegend: false },
        // [2] Historical estimates: ONE per firmware window.
        //     Position = MVL_norm * e^(j*preferred_phase). Size and opacity grow
        //     with inverse age (the most recent ones are the largest).
        { x: [], y: [], mode: 'markers', type: 'scatter',
          name: 'Per-window estimates',
          marker: { size: 5, color: 'rgba(232,96,31,0.35)', line: { width: 0 } },
          hovertemplate: 'Single-window estimate<br>Re %{x:.3f} · Im %{y:.3f}<extra></extra>',
          showlegend: false },
        // [3] 2σ covariance ellipse of that cloud: it measures the STABILITY of
        //     the coupling. Small = repeatable estimate; large = scattered.
        { x: [], y: [], mode: 'lines',
          name: '2σ spread',
          line: { color: 'rgba(232,96,31,0.5)', width: 1.5, dash: 'dash' },
          hovertemplate: '2σ spread of the estimates<extra></extra>',
          showlegend: false },
        // [4] Mean vector of every historical estimate. Its length is the mean
        //     MVL and its angle the mean preferred beta phase.
        { x: [0, 0], y: [0, 0], mode: 'lines+markers',
          name: 'Mean vector',
          line: { color: '#e8601f', width: 3 },
          marker: { size: [0, 10], color: '#e8601f' },
          hovertemplate: 'Mean vector<br>Re %{x:.3f} · Im %{y:.3f}<extra></extra>',
          showlegend: false },
    ];

    const layout = {
        xaxis: { title: 'Re (MVL norm.)', range: [-1.1, 1.1], zeroline: true,
                 zerolinecolor: '#1e1e1e', gridcolor: 'rgba(255,255,255,0.05)',
                 tickfont: { size: 9, color: '#888' }, scaleanchor: 'y', scaleratio: 1 },
        yaxis: { title: 'Im (MVL norm.)', range: [-1.1, 1.1], zeroline: true,
                 zerolinecolor: '#1e1e1e', gridcolor: 'rgba(255,255,255,0.05)',
                 tickfont: { size: 9, color: '#888' } },
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        margin: { t: 10, b: 30, l: 40, r: 10 },
        showlegend: false,
        font: { color: '#ccc' }
    };

    Plotly.newPlot('mvl-polar-plot', traces, layout, { responsive: true, displayModeBar: false });
}

function _covarianceEllipsePoints(reArr, imArr, sigma = 2.0) {
    const n = reArr.length;
    if (n < 3) return { x: [], y: [] };
    const meanRe = reArr.reduce((a, b) => a + b, 0) / n;
    const meanIm = imArr.reduce((a, b) => a + b, 0) / n;
    let sxx = 0, syy = 0, sxy = 0;
    for (let i = 0; i < n; i++) {
        const dx = reArr[i] - meanRe;
        const dy = imArr[i] - meanIm;
        sxx += dx * dx;
        syy += dy * dy;
        sxy += dx * dy;
    }
    sxx /= (n - 1); syy /= (n - 1); sxy /= (n - 1);

    // Eigenvalues + angle of the principal eigenvector
    const tr = sxx + syy;
    const det = sxx * syy - sxy * sxy;
    const disc = Math.sqrt(Math.max(0, tr * tr / 4 - det));
    const lambda1 = tr / 2 + disc;
    const lambda2 = tr / 2 - disc;
    const angle = Math.atan2(2 * sxy, sxx - syy) / 2;

    const a = sigma * Math.sqrt(Math.max(lambda1, 1e-12));
    const b = sigma * Math.sqrt(Math.max(lambda2, 1e-12));
    const cos = Math.cos(angle), sin = Math.sin(angle);

    const xs = [], ys = [];
    for (let t = 0; t <= 360; t += 6) {
        const rad = t * Math.PI / 180;
        const px = a * Math.cos(rad);
        const py = b * Math.sin(rad);
        xs.push(meanRe + px * cos - py * sin);
        ys.push(meanIm + px * sin + py * cos);
    }
    return { x: xs, y: ys, meanRe, meanIm };
}

// Accumulates one MVL sample into the buffers (complex plane + time series).
// It does NOT draw: rendering is done by renderCFCFrame() from the unified rAF
// loop.
//
// DEDUPLICATION: the firmware recomputes the MVL once per window (1 s by
// default) but resends it in EVERY packet, at 1012 Hz. One point per packet used
// to be inserted, so Plotly's MVL_TIME_PLOT_MAXPOINTS cap only held ~4 s of
// history while the X axis showed 30 s: hence the time series looking squeezed
// against the right edge. Now a point is only inserted when the value really
// changes.
function pushMVLSample(mvlNorm, phaseDeg, mvlMv) {
    mvlLastReadout = { mvlNorm, phaseDeg, mvlMv };

    const nowMs = Date.now();
    const changed = (mvlLastPushed === null
        || Math.abs(mvlNorm - mvlLastPushed.mvlNorm) > 1e-9
        || Math.abs(phaseDeg - mvlLastPushed.phaseDeg) > 1e-9);
    // Time-based push even when the value does not change: with a perfectly
    // periodic synthetic signal the MVL can repeat bit for bit across windows,
    // and without this the trace would freeze. At 4 Hz maximum, Plotly's point
    // cap covers ~1000 s of history, plenty for the 60 s window.
    const stale = (mvlLastPushed === null
        || nowMs - mvlLastPushed.atMs >= MVL_MIN_PUSH_INTERVAL_MS);
    if (!changed && !stale) return;

    if (mvlStreamStartMs === 0) mvlStreamStartMs = nowMs;
    const tSec = (nowMs - mvlStreamStartMs) / 1000;

    // TIME SERIES: repeated values are accepted. They are what draws the flat
    // segment of each step between firmware updates.
    mvlPendingX.push(tSec);
    mvlPendingY.push(mvlNorm);

    // COMPLEX PLANE: NEW estimates only. Every point stands for one firmware
    // window, so inserting the repeats from the time-based push (4 per second)
    // would artificially tighten the spread ellipse and fill the 200-point
    // buffer with duplicates in barely 50 s.
    if (changed) {
        const phaseRad = phaseDeg * Math.PI / 180;
        complexBuf_re.push(mvlNorm * Math.cos(phaseRad));
        complexBuf_im.push(mvlNorm * Math.sin(phaseRad));
    }

    mvlLastPushed = { mvlNorm, phaseDeg, atMs: nowMs };
    cfcDirty = true;
}

function renderMVLComplexPlane() {
    const el = document.getElementById('mvl-polar-plot');
    if (!el || !el.data) return;
    const reArr = complexBuf_re.toArray();
    const imArr = complexBuf_im.toArray();
    const n = reArr.length;
    if (n === 0) return;

    const opacities = new Float32Array(n);
    const sizes = new Float32Array(n);
    for (let i = 0; i < n; i++) {
        const k = (i + 1) / n;
        opacities[i] = 0.15 + 0.85 * k;
        sizes[i] = 3 + 4 * k;
    }

    const ell = _covarianceEllipsePoints(reArr, imArr, 2.0);
    const meanRe = ell.meanRe ?? 0;
    const meanIm = ell.meanIm ?? 0;

    Plotly.restyle('mvl-polar-plot',
        { x: [reArr], y: [imArr],
          'marker.opacity': [opacities], 'marker.size': [sizes] }, [2]);
    Plotly.restyle('mvl-polar-plot',
        { x: [ell.x || []], y: [ell.y || []] }, [3]);
    Plotly.restyle('mvl-polar-plot',
        { x: [[0, meanRe]], y: [[0, meanIm]] }, [4]);

    // AUTOSCALING: the range was pinned to ±1.1 assuming the MVL lived in
    // [0,1]. With the normalized MVL that is almost always true again, but with
    // short windows or heavy noise it can exceed 1 and the points fell off the
    // plot with no warning. The range is only widened when needed.
    let rMax = 0;
    for (let i = 0; i < n; i++) {
        const r = Math.hypot(reArr[i], imArr[i]);
        if (r > rMax) rMax = r;
    }
    const target = Math.max(1.1, rMax * 1.15);
    // Hysteresis: relayout only when the change is appreciable (>5 %), so we
    // don't fire one relayout per frame.
    if (Math.abs(target - mvlMaxRadius) / Math.max(target, 1e-9) > 0.05) {
        mvlMaxRadius = target;
        Plotly.relayout('mvl-polar-plot', {
            'xaxis.range': [-target, target],
            'yaxis.range': [-target, target],
        });
    }
}

function updateMVLReadouts() {
    if (!mvlLastReadout) return;
    const mvlReadout = document.getElementById('mvl-readout');
    const phaseReadout = document.getElementById('mvl-phase-readout');
    const mvlMvReadout = document.getElementById('mvl-mv-readout');
    // Primary: the normalized MVL (dimensionless, ~k/2). This is the comparable one.
    if (mvlReadout) mvlReadout.textContent = fmt(mvlLastReadout.mvlNorm, 4);
    if (phaseReadout) phaseReadout.textContent = fmt(mvlLastReadout.phaseDeg, 1) + '°';
    // Secondary: Canolty's raw MVL, amplitude-weighted, in mV.
    if (mvlMvReadout) mvlMvReadout.textContent = fmt(mvlLastReadout.mvlMv, 1) + ' mV';
}


function initializeMVLTimeSeries() {
    const traces = [{
        x: [], y: [], mode: 'lines', type: 'scatter',
        line: { color: '#10b981', width: 1.8 },
        hoverinfo: 'x+y', showlegend: false
    }];
    const layout = {
        xaxis: { title: 'Time (s)', gridcolor: 'rgba(255,255,255,0.05)',
                 tickfont: { size: 9, color: '#888' } },
        // autorange: this used to be pinned to [0, 0.3]. The firmware MVL
        // arrived in ADC counts (tens), so the trace sat off-screen and the panel
        // looked empty. It now arrives normalized (~0-0.5), but autoscaling is
        // kept so we never depend on a guessed range again.
        yaxis: { title: 'MVL (norm.)', autorange: true, rangemode: 'tozero',
                 gridcolor: 'rgba(255,255,255,0.05)',
                 tickfont: { size: 9, color: '#888' } },
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        margin: { t: 10, b: 30, l: 45, r: 15 },
        font: { color: '#ccc' }
    };
    Plotly.newPlot('hfo-mvl-time', traces, layout, { responsive: true, displayModeBar: false });
}

// MVL/time: drawn per frame with Plotly.extendTraces. Plotly keeps the internal
// queue bounded by maxPoints (C/WASM routine) — zero copying from JS.
function renderMVLTimeSeriesFrame() {
    if (mvlPendingX.length === 0) return;
    const el = document.getElementById('hfo-mvl-time');
    if (!el || !el.data) {
        // Plot not initialized yet: drop the pending samples (frame drop).
        mvlPendingX.length = 0;
        mvlPendingY.length = 0;
        return;
    }
    const xs = mvlPendingX;
    const ys = mvlPendingY;
    mvlPendingX = [];
    mvlPendingY = [];
    Plotly.extendTraces('hfo-mvl-time', { x: [xs], y: [ys] }, [0], MVL_TIME_PLOT_MAXPOINTS);

    // Keep a sliding visible window. Relayout only when the last x goes past
    // the current range (cheap, axis metadata only).
    const lastX = xs[xs.length - 1];
    Plotly.relayout('hfo-mvl-time', {
        'xaxis.range': [Math.max(0, lastX - mvlTimeRangeSeconds), lastX]
    });
}

// Empties the traces Plotly keeps internally when CFC is reconfigured.
//
// The JS ring buffers are cleared separately, but the MVL time series lives
// INSIDE Plotly (it is fed with extendTraces, which accumulates its own queue).
// Resetting `mvlStreamStartMs` sends the X axis back to 0 while the old points
// keep their large X values: the polyline jumped backwards and it looked like
// several overlapping plots were being drawn.
function clearCFCPlots() {
    const timeEl = document.getElementById('hfo-mvl-time');
    if (timeEl && timeEl.data) {
        Plotly.restyle('hfo-mvl-time', { x: [[]], y: [[]] }, [0]);
    }

    const polarEl = document.getElementById('mvl-polar-plot');
    if (polarEl && polarEl.data) {
        // [2] point cloud, [3] 2σ ellipse, [4] mean vector
        Plotly.restyle('mvl-polar-plot', { x: [[], []], y: [[], []] }, [2, 3]);
        Plotly.restyle('mvl-polar-plot', { x: [[0, 0]], y: [[0, 0]] }, [4]);
    }

    const histEl = document.getElementById('hfo-phase-hist');
    if (histEl && histEl.data) {
        Plotly.restyle('hfo-phase-hist', { x: [[]], y: [[]] }, [0]);
    }
}

function pushPhaseAmpSample(phaseDeg, amp) {
    phaseAmpBuf_ph.push(phaseDeg);
    phaseAmpBuf_amp.push(amp);
    cfcDirty = true;
}

function initializePhaseAmpHistogram() {
    const traces = [{
        x: [], y: [], type: 'bar',
        marker: { color: 'rgba(96,165,250,0.45)', line: { color: 'rgba(96,165,250,0.8)', width: 0.5 } },
        hoverinfo: 'x+y', showlegend: false
    }];
    const layout = {
        xaxis: { title: 'β phase (°)', range: [-180, 180], gridcolor: 'rgba(255,255,255,0.05)',
                 tickfont: { size: 9, color: '#888' } },
        yaxis: { title: 'Mean HFO amplitude (mV)', gridcolor: 'rgba(255,255,255,0.05)',
                 tickfont: { size: 9, color: '#888' } },
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        margin: { t: 10, b: 35, l: 50, r: 10 },
        font: { color: '#ccc' }
    };
    Plotly.newPlot('hfo-phase-hist', traces, layout, { responsive: true, displayModeBar: false });
}

// Recompute from the typed ring buffers — a single O(N) pass over Float32Array.
// The statistics use every sample; the visual injection follows the rAF loop
// rate (natural frame dropping).
function renderPhaseAmpHistogram() {
    const phArr = phaseAmpBuf_ph.toArray();
    const ampArr = phaseAmpBuf_amp.toArray();
    if (phArr.length < 10) return;

    const binSize = 360 / PHASE_HIST_NBINS;
    const sums = new Float64Array(PHASE_HIST_NBINS);
    const counts = new Int32Array(PHASE_HIST_NBINS);

    const len = phArr.length;
    for (let i = 0; i < len; i++) {
        let bin = ((phArr[i] + 180) / binSize) | 0;
        if (bin < 0) bin = 0;
        else if (bin >= PHASE_HIST_NBINS) bin = PHASE_HIST_NBINS - 1;
        const a = ampArr[i];
        sums[bin] += a < 0 ? -a : a;
        counts[bin]++;
    }
    const xs = new Float32Array(PHASE_HIST_NBINS);
    const ys = new Float32Array(PHASE_HIST_NBINS);
    let maxY = 0;
    for (let b = 0; b < PHASE_HIST_NBINS; b++) {
        xs[b] = -180 + (b + 0.5) * binSize;
        ys[b] = counts[b] > 0 ? sums[b] / counts[b] : 0;
        if (ys[b] > maxY) maxY = ys[b];
    }
    const threshold = 0.85 * maxY;
    const colors = new Array(PHASE_HIST_NBINS);
    for (let b = 0; b < PHASE_HIST_NBINS; b++) {
        colors[b] = ys[b] >= threshold ? 'rgba(232,96,31,0.85)' : 'rgba(96,165,250,0.45)';
    }

    Plotly.restyle('hfo-phase-hist', {
        x: [xs], y: [ys],
        'marker.color': [colors]
    }, [0]);
}

// Unified CFC render frame — called from the main rAF loop.
// Idempotent and cheap when there is nothing to draw.
function renderCFCFrame() {
    if (!cfcDirty) return;
    cfcDirty = false;
    updateMVLReadouts();
    renderMVLComplexPlane();
    renderMVLTimeSeriesFrame();
    renderPhaseAmpHistogram();
}

function initializePACComodulogram() {
    // Placeholder with NO data. It used to use z=[[0]]: with a single value
    // zmin==zmax and the color mapping degenerates, so Plotly painted the whole
    // panel a flat orange that looked like a failure. With a null z nothing is
    // drawn, and the axes already show the real range the comodulogram will have.
    const layout = {
        xaxis: { title: 'β phase frequency (Hz)', tickfont: { size: 9, color: '#888' },
                 range: [13, 30] },
        yaxis: { title: 'HFO amplitude frequency (Hz)', tickfont: { size: 9, color: '#888' },
                 range: [100, 400] },
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        margin: { t: 10, b: 35, l: 55, r: 30 },
        font: { color: '#ccc' },
        annotations: [{
            text: 'Press "Compute PAC" after ≥2 s of streaming',
            xref: 'paper', yref: 'paper', x: 0.5, y: 0.5,
            showarrow: false, font: { color: '#666', size: 11 }
        }]
    };
    Plotly.newPlot('pac-comodulogram', [{
        z: [[null]], x: [21.5], y: [250],
        type: 'heatmap',
        colorscale: [[0, '#0a0f1f'], [0.3, 'rgba(232,96,31,0.3)'], [0.7, 'rgba(232,96,31,0.7)'], [1, '#e8601f']],
        zmin: 0, zmax: 1,
        showscale: false,   // with no data the colorbar means nothing
        hoverinfo: 'skip'
    }], layout, { responsive: true, displayModeBar: false });
}

// Formatting that tolerates missing fields. Without this, a backend on another
// version (e.g. a server not restarted after updating the frontend) made
// `data.field.toFixed()` throw a TypeError and the whole result was lost.
function fmt(value, digits = 2, fallback = '—') {
    return (typeof value === 'number' && isFinite(value))
        ? value.toFixed(digits)
        : fallback;
}

async function computePACComodulogram() {
    const statusEl = document.getElementById('pac-status-text');
    const btn = document.getElementById('compute-pac-btn');
    if (statusEl) statusEl.textContent = 'computing…';
    if (btn) btn.disabled = true;

    try {
        const response = await fetch(`${API_BASE}/api/compute-pac`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({})  // use the defaults
        });
        const data = await response.json();

        if (!response.ok || !data.success) {
            const errMsg = data.detail || data.error || data.message || 'unknown error';
            logMessage(`Error PAC: ${errMsg}`, 'error');
            if (statusEl) statusEl.textContent = 'error';
            return;
        }

        Plotly.react('pac-comodulogram', [{
            z: data.mvl_matrix,
            x: data.phase_centers,
            y: data.amp_centers,
            type: 'heatmap',
            colorscale: [[0, '#0a0f1f'], [0.3, 'rgba(232,96,31,0.3)'], [0.7, 'rgba(232,96,31,0.7)'], [1, '#e8601f']],
            showscale: true,
            colorbar: { title: 'MVL norm.', titlefont: { size: 10, color: '#888' }, tickfont: { size: 9, color: '#888' }, thickness: 12 },
            hovertemplate: 'φβ %{x:.1f} Hz<br>A_HFO %{y:.0f} Hz<br>MVL norm.=%{z:.4f}<extra></extra>'
        }], {
            xaxis: { title: 'β phase frequency (Hz)', tickfont: { size: 9, color: '#888' } },
            yaxis: { title: 'HFO amplitude frequency (Hz)', tickfont: { size: 9, color: '#888' } },
            paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
            margin: { t: 10, b: 35, l: 55, r: 30 }, font: { color: '#ccc' },
            annotations: [{
                x: data.max_phase_freq, y: data.max_amp_freq,
                text: `★ ${fmt(data.max_mvl, 4)}`,
                showarrow: true, arrowcolor: '#fff', arrowsize: 1, arrowwidth: 1,
                font: { color: '#fff', size: 10 }, ax: 25, ay: -25
            }]
        });

        if (statusEl) statusEl.textContent =
            `max ${fmt(data.max_mvl, 3)} @ ${fmt(data.max_phase_freq, 1)}×${fmt(data.max_amp_freq, 0)}Hz (${fmt(data.duration_seconds, 1)}s)`;

        const floorNote = (typeof data.noise_floor === 'number')
            ? ` | noise floor ${fmt(data.noise_floor, 4)}` : '';
        logMessage(
            `PAC: max MVL=${fmt(data.max_mvl, 4)} (norm.) / ${fmt(data.max_mvl_raw, 2)} mV ` +
            `at ${fmt(data.max_phase_freq, 1)} Hz × ${fmt(data.max_amp_freq, 0)} Hz${floorNote}`,
            'success'
        );

        // Explicit warning when the backend does not carry the new fields: it
        // almost always means the server was not restarted after updating.
        if (data.max_mvl_raw === undefined) {
            logMessage(
                'The backend did not return max_mvl_raw: restart the server so ' +
                'that frontend and backend are on the same version.',
                'warning'
            );
        }
    } catch (err) {
        logMessage(`Error PAC: ${err.message}`, 'error');
        if (statusEl) statusEl.textContent = 'error';
    } finally {
        if (btn) btn.disabled = false;
    }
}

// Compatibility: alias for external integrations expecting these names
const initializeMVLPolarPlot = initializeMVLComplexPlane;

// Wrapper that turns on CFC rendering in the rAF loop the first time proto.js
// initializes the Beta-HFO plots. Initialization is lazy.
function _enableCFCRendering() { cfcRenderEnabled = true; }

// IMPORTANT: app.js is a classic script (not a module), so every top-level
// `function foo()` creates window.foo. If the wrapper did
// `window.initializeX = () => initializeX()`, the assignment would overwrite
// window.initializeX and the lookup inside the arrow would resolve to the
// wrapper itself → infinite recursion → stack overflow → init fails silently.
// That is why the original references are captured in `const` (top-level consts
// create script-scope bindings, not properties of the global object).
const _origInitMVLComplexPlane    = initializeMVLComplexPlane;
const _origInitPhaseAmpHistogram  = initializePhaseAmpHistogram;
const _origInitMVLTimeSeries      = initializeMVLTimeSeries;

window.initializeMVLComplexPlane   = () => { _origInitMVLComplexPlane();    _enableCFCRendering(); };
window.initializeMVLPolarPlot      = window.initializeMVLComplexPlane;
window.initializePhaseAmpHistogram = () => { _origInitPhaseAmpHistogram();  _enableCFCRendering(); };
window.initializeMVLTimeSeries     = () => { _origInitMVLTimeSeries();      _enableCFCRendering(); };
window.initializePACComodulogram   = initializePACComodulogram;

function setupCFCControls() {
    // MVL window slider
    const mvlWindow = document.getElementById('mvl-window');
    const mvlWindowValue = document.getElementById('mvl-window-value');
    if (mvlWindow) {
        mvlWindow.addEventListener('input', () => {
            mvlWindowValue.textContent = parseFloat(mvlWindow.value).toFixed(2);
        });
    }

    // MVL time range selector
    const rangeSel = document.getElementById('mvl-time-range');
    if (rangeSel) {
        rangeSel.addEventListener('change', () => {
            mvlTimeRangeSeconds = parseInt(rangeSel.value, 10) || 30;
            // The X axis relayout is done by the next frame of the rAF loop.
            cfcDirty = true;
        });
    }

    // Compute PAC button
    const pacBtn = document.getElementById('compute-pac-btn');
    if (pacBtn) {
        pacBtn.addEventListener('click', computePACComodulogram);
    }

    // Apply CFC: handler shared by the button and the #cfc-enabled toggle
    const applyBtn = document.getElementById('apply-cfc');
    const cfcToggle = document.getElementById('cfc-enabled');

    async function applyCFCConfig(enabled) {
        const hfoCenterFreq = parseFloat(document.getElementById('hfo-center-freq').value);
        const hfoBandwidth = parseFloat(document.getElementById('hfo-bandwidth').value);
        const windowSeconds = parseFloat(document.getElementById('mvl-window').value);

        if (applyBtn) {
            applyBtn.disabled = true;
            applyBtn.textContent = '⏳ Configuring…';
        }
        if (cfcToggle) cfcToggle.disabled = true;

        try {
            const response = await fetch(`${API_BASE}/api/cfc/configure`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    enabled: enabled,
                    window_seconds: windowSeconds,
                    hfo_center_freq: hfoCenterFreq,
                    hfo_bandwidth: hfoBandwidth
                })
            });

            const data = await response.json();
            if (data.success) {
                logMessage(`CFC ${enabled ? 'enabled' : 'disabled'}: HFO=${hfoCenterFreq} Hz, window=${windowSeconds}s`, 'success');
                // Reset the ring buffers when the CFC configuration changes.
                complexBuf_re.clear();
                complexBuf_im.clear();
                phaseAmpBuf_ph.clear();
                phaseAmpBuf_amp.clear();
                mvlPendingX.length = 0;
                mvlPendingY.length = 0;
                mvlStreamStartMs = 0;
                mvlLastReadout = null;
                mvlLastPushed = null;
                mvlMaxRadius = 0;
                clearCFCPlots();
            } else {
                logMessage(`Error CFC: ${data.message}`, 'error');
                if (cfcToggle) cfcToggle.checked = !enabled;
            }
        } catch (error) {
            logMessage(`Error CFC: ${error.message}`, 'error');
            if (cfcToggle) cfcToggle.checked = !enabled;
        } finally {
            if (applyBtn) {
                applyBtn.disabled = false;
                applyBtn.textContent = '▶ Apply CFC';
            }
            if (cfcToggle) cfcToggle.disabled = false;
        }
    }

    if (applyBtn) {
        applyBtn.addEventListener('click', () => {
            const enabled = cfcToggle ? cfcToggle.checked : false;
            applyCFCConfig(enabled);
        });
    }

    if (cfcToggle) {
        cfcToggle.addEventListener('change', (e) => {
            applyCFCConfig(e.target.checked);
        });
    }
}

function setupEstimatorControls() {
    const sel = document.getElementById('estimator-select');
    const badge = document.getElementById('estimator-badge');
    const hint = document.getElementById('estimator-hint');
    const sspeBox = document.getElementById('sspe-controls');
    const ciGateInput = document.getElementById('sspe-ci-gate');
    const calBtn = document.getElementById('calibrate-sspe-btn');
    const fitInfo = document.getElementById('sspe-fit-info');

    if (!sel) return;

    const HINTS = {
        0: 'Causal RBJ biquad + 127-tap Hilbert FIR (group delay 12.6 ms).',
        1: 'Zero-delay recursive complex LMS oscillator (McNamara et al. 2022). Set delay ≈ 0.',
        2: 'Zero-delay 3-oscillator steady-state Kalman LTI + 95% CI gate (Wodeyar et al. 2021).',
        3: 'Zero-delay exact 128-pt FIR-equivalent ecHT @ 500 Hz (Schreglmann et al. 2021).'
    };
    const NAMES = { 0: 'HILBERT127', 1: 'OSCILLTRACK', 2: 'SSPE', 3: 'ECHT' };

    function updateEstimatorUI(id) {
        if (badge) badge.textContent = NAMES[id] || 'UNKNOWN';
        if (hint) hint.textContent = HINTS[id] || '';
        if (sspeBox) sspeBox.style.display = (id === 2) ? 'flex' : 'none';
    }

    sel.addEventListener('change', async () => {
        const id = parseInt(sel.value, 10);
        updateEstimatorUI(id);
        const fc = parseFloat(elements.centerFreq?.value) || 30.0;
        const bw = parseFloat(elements.bandwidth?.value) || 10.0;
        const ciGate = parseFloat(ciGateInput?.value);
        try {
            const resp = await fetch(`${API_BASE}/api/estimator`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    estimator_id: id,
                    center_freq: fc,
                    bandwidth: bw,
                    sspe_ci_gate_deg: Number.isFinite(ciGate) ? ciGate : 0.0
                })
            });
            const data = await resp.json();
            if (data.success) {
                logMessage(`Active phase estimator: ${NAMES[id]}`, 'success');
            } else {
                logMessage(`Estimator switch: ${data.message || 'failed'}`, 'error');
            }
        } catch (err) {
            logMessage(`Estimator switch error: ${err.message}`, 'error');
        }
    });

    if (calBtn) {
        calBtn.addEventListener('click', async () => {
            const fc = parseFloat(elements.centerFreq?.value) || 30.0;
            const bw = parseFloat(elements.bandwidth?.value) || 10.0;
            const ciGate = parseFloat(ciGateInput?.value);
            calBtn.disabled = true;
            calBtn.textContent = '⏳ Fitting EM + DARE…';
            try {
                const resp = await fetch(`${API_BASE}/api/sspe/calibrate`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        target_freq_hz: fc,
                        bandwidth_hz: bw,
                        n_osc: 3,
                        duration_seconds: 5.0,
                        ci_gate_deg: Number.isFinite(ciGate) ? ciGate : 10.0,
                        activate: true
                    })
                });
                const data = await resp.json();
                if (data.success && data.calibration) {
                    const oscs = data.calibration.oscillators
                        .map(o => `${o.freq_hz.toFixed(1)}Hz${o.is_target ? '*' : ''}`)
                        .join(', ');
                    if (fitInfo) {
                        fitInfo.textContent = `Fitted: [${oscs}] (${data.calibration.em_iterations} iters, ρ=${data.calibration.spectral_radius_cl.toFixed(3)})`;
                    }
                    sel.value = '2';
                    updateEstimatorUI(2);
                    logMessage(`SSPE EM calibrated & active: [${oscs}]`, 'success');
                } else {
                    const msg = data.message || data.error || 'calibration failed';
                    if (fitInfo) fitInfo.textContent = msg;
                    logMessage(`SSPE calibration: ${msg}`, 'error');
                }
            } catch (err) {
                logMessage(`SSPE calibration error: ${err.message}`, 'error');
            } finally {
                calBtn.disabled = false;
                calBtn.textContent = '⚙ Calibrate SSPE (EM)';
            }
        });
    }

    updateEstimatorUI(parseInt(sel.value, 10) || 0);
}
