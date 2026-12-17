/* ================================================================
   aDBSinador proto.js
   Tab switching + Plotly dark theme init + status chip updates
   ================================================================ */

'use strict';

// ===== PLOTLY DARK THEME =====
const PLY = {
  paper: '#0a0a0a',
  plot:  '#0a0a0a',
  grid:  '#1a1a1a',
  axis:  '#4a4a4a',
  font:  '#8a8a8a',
  orange:'#e8601f',
  green: '#10b981',
  blue:  '#60a5fa',
  pink:  '#ec4899',
  red:   '#ef4444',
  yellow:'#f59e0b',
};

const baseLayout = (extra = {}) => ({
  paper_bgcolor: PLY.paper,
  plot_bgcolor:  PLY.plot,
  font: { color: PLY.font, family: "'IBM Plex Mono', monospace", size: 9 },
  margin: { t: 8, r: 12, b: 36, l: 48 },
  xaxis: {
    gridcolor: PLY.grid,
    linecolor: '#1e1e1e',
    tickcolor: PLY.axis,
    color: PLY.axis,
    zerolinecolor: '#2a2a2a',
  },
  yaxis: {
    gridcolor: PLY.grid,
    linecolor: '#1e1e1e',
    tickcolor: PLY.axis,
    color: PLY.axis,
    zerolinecolor: '#2a2a2a',
  },
  showlegend: false,
  ...extra,
});

const plyConfig = { responsive: true, displayModeBar: false };

// ===== TAB SWITCHING =====
const TAB_PANELS = { filter: 'panel-filter', stream: 'panel-stream', hfo: 'panel-hfo' };
const RAIL_SECTIONS = { filter: 'rail-filter', stream: 'rail-stream', hfo: 'rail-hfo' };

let activeTab = 'filter';

const panelInitialized = {};

function switchTab(name) {
  if (name === activeTab) return;
  activeTab = name;

  // Panels
  Object.entries(TAB_PANELS).forEach(([k, id]) => {
    const el = document.getElementById(id);
    if (el) el.hidden = (k !== name);
  });

  // Rail context sections
  Object.entries(RAIL_SECTIONS).forEach(([k, id]) => {
    const el = document.getElementById(id);
    if (el) el.hidden = (k !== name);
  });

  // Tab buttons
  document.querySelectorAll('.stab[data-tab]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.tab === name);
  });

  // After panel is visible: init (first time) or resize
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (name === 'stream' && !panelInitialized.stream) {
      panelInitialized.stream = true;
      // Initialize stream plots NOW that panel has real dimensions
      initStreamPlots();
      // Re-fire slider events so app.js applies threshold shapes
      ['magnitude-threshold','phase-threshold','phase-target'].forEach(id => {
        document.getElementById(id)?.dispatchEvent(new Event('input'));
      });
    } else if (name === 'hfo' && !panelInitialized.hfo) {
      panelInitialized.hfo = true;
      // Initialize the 4 Beta-HFO Plotly visualizations once the panel has real dimensions
      try { window.initializeMVLComplexPlane?.(); } catch(e) { console.warn('MVL complex plane init failed', e); }
      try { window.initializePhaseAmpHistogram?.(); } catch(e) { console.warn('Phase-Amp histogram init failed', e); }
      try { window.initializeMVLTimeSeries?.(); } catch(e) { console.warn('MVL time series init failed', e); }
      try { window.initializePACComodulogram?.(); } catch(e) { console.warn('PAC comodulogram init failed', e); }
    } else {
      resizePanelPlots(TAB_PANELS[name]);
    }
  }));
}

function resizePanelPlots(panelId) {
  const panel = document.getElementById(panelId);
  if (!panel) return;
  panel.querySelectorAll('[id]').forEach(el => {
    if (el._fullLayout) { // Plotly plot check
      try { Plotly.Plots.resize(el); } catch(e) {}
    }
  });
}

// ===== INIT BODE PLOTS (mock data) =====
function initBodePlots() {
  const N = 400;
  const fc = 30, bw = 10;
  const fs = 1000;
  const freqs = Array.from({length: N}, (_, i) => i * (fs / 2) / N);

  // Simple bandpass magnitude & phase (mock IIR response)
  const mag = freqs.map(f => {
    const fn = f / (fs / 2);
    const fnc = fc / (fs / 2);
    const q = fc / bw;
    const d = Math.pow(1 - fn * fn / (fnc * fnc), 2) + Math.pow(fn / (fnc * q), 2);
    return -10 * Math.log10(d + 1e-10);
  });

  const phase = freqs.map(f => {
    if (f === 0) return 90;
    const fn = f / (fs / 2);
    const fnc = fc / (fs / 2);
    const q = fc / bw;
    return Math.atan2(fn / (fnc * q), 1 - fn * fn / (fnc * fnc)) * 180 / Math.PI;
  });

  const shapeFC = {
    type: 'line', x0: fc, x1: fc, y0: 0, y1: 1, yref: 'paper',
    line: { color: PLY.orange, width: 1, dash: 'dash' }
  };

  Plotly.newPlot('magnitude-plot',
    [{ x: freqs, y: mag, type: 'scatter', mode: 'lines', line: { color: PLY.blue, width: 1.5 } }],
    baseLayout({
      xaxis: { ...baseLayout().xaxis, title: { text: 'Frequency (Hz)', font: { size: 8 } }, range: [0, 100] },
      yaxis: { ...baseLayout().yaxis, title: { text: 'Magnitude (dB)', font: { size: 8 } } },
      shapes: [shapeFC],
      annotations: [{
        x: fc, y: 0.92, yref: 'paper',
        text: `Center: ${fc} Hz`,
        showarrow: false,
        font: { color: PLY.orange, size: 8 },
        bgcolor: 'rgba(10,10,10,0.85)',
        bordercolor: PLY.orange,
        borderwidth: 1,
        borderpad: 3,
      }]
    }),
    plyConfig
  );

  Plotly.newPlot('phase-plot',
    [{ x: freqs, y: phase, type: 'scatter', mode: 'lines', line: { color: PLY.yellow, width: 1.5 } }],
    baseLayout({
      xaxis: { ...baseLayout().xaxis, title: { text: 'Frequency (Hz)', font: { size: 8 } }, range: [0, 100] },
      yaxis: { ...baseLayout().yaxis, title: { text: 'Phase (°)', font: { size: 8 } } },
      shapes: [shapeFC],
    }),
    plyConfig
  );
}

// ===== INIT STREAM PLOTS (empty, ready for app.js) =====
function initStreamPlots() {
  const windowTime = 0.5;

  const streamLayout = (yTitle, extra = {}) => baseLayout({
    xaxis: {
      ...baseLayout().xaxis,
      title: { text: 'Time (s)', font: { size: 8 } },
      range: [0, windowTime],
      dtick: 0.1,
    },
    yaxis: {
      ...baseLayout().yaxis,
      title: { text: yTitle, font: { size: 8 } },
    },
    showlegend: true,
    legend: {
      x: 0.01, y: 0.99,
      bgcolor: 'rgba(10,10,10,0.7)',
      bordercolor: 'rgba(232,96,31,0.2)',
      borderwidth: 1,
      font: { size: 8 },
    },
    ...extra,
  });

  // Voltage
  Plotly.newPlot('voltage-plot', [
    { x:[], y:[], type:'scatter', mode:'lines', name:'LFP', line:{ color: PLY.green, width: 1.2, shape:'spline', smoothing:1.2 } },
    { x:[], y:[], type:'scatter', mode:'markers', name:'Pulses', marker:{ color: PLY.red, size: 7, symbol:'diamond' } },
  ], streamLayout('Voltage (V)'), plyConfig);

  // Filtered
  Plotly.newPlot('filtered-plot', [
    { x:[], y:[], type:'scatter', mode:'lines', name:'Beta', line:{ color: PLY.blue, width: 1.2, shape:'spline', smoothing:1.2 } },
    { x:[], y:[], type:'scatter', mode:'markers', name:'Pulses', marker:{ color: PLY.red, size: 7, symbol:'diamond' } },
  ], streamLayout('Filtered signal'), plyConfig);

  // Magnitude
  const magThr = 200;
  Plotly.newPlot('magnitude-stream-plot', [
    { x:[], y:[], type:'scatter', mode:'lines', name:'Magnitude', line:{ color: PLY.pink, width: 1.5, shape:'spline', smoothing:1.2 } },
  ], streamLayout('Magnitude (mV)', {
    shapes: [
      { type:'rect', xref:'paper', yref:'y', x0:0, x1:1, y0:magThr, y1:2000,
        fillcolor:'rgba(16,185,129,0.05)', line:{ width:0 } },
      { type:'line', xref:'paper', x0:0, x1:1, y0:magThr, y1:magThr,
        line:{ color: PLY.red, width: 1, dash:'dash' } },
    ],
    annotations: [{ x:0.98, xref:'paper', y:magThr,
      text:`≥ ${magThr} mV`, showarrow:false,
      font:{ color: PLY.red, size:8 }, xanchor:'right',
      bgcolor:'rgba(10,10,10,0.8)', bordercolor: PLY.red, borderwidth:1, borderpad:3,
    }],
  }), plyConfig);

  // Phase
  const phThr = 10;
  Plotly.newPlot('phase-stream-plot', [
    { x:[], y:[], type:'scatter', mode:'lines', name:'Phase', line:{ color: PLY.yellow, width: 1.5, shape:'spline', smoothing:1.2 } },
  ], streamLayout('Phase (°)', {
    yaxis: { ...baseLayout().yaxis, range:[-200,200] },
    shapes: [
      { type:'rect', xref:'paper', yref:'y', x0:0, x1:1, y0:-phThr, y1:phThr,
        fillcolor:'rgba(16,185,129,0.05)', line:{ width:0 } },
      { type:'line', xref:'paper', x0:0, x1:1, y0: phThr, y1: phThr, line:{ color: PLY.red, width:1, dash:'dash' } },
      { type:'line', xref:'paper', x0:0, x1:1, y0:-phThr, y1:-phThr, line:{ color: PLY.red, width:1, dash:'dash' } },
      { type:'line', xref:'paper', x0:0, x1:1, y0:0, y1:0, line:{ color: PLY.green, width:1, dash:'dot' } },
    ],
  }), plyConfig);

  // FFT/PSD
  Plotly.newPlot('fft-plot', [
    { x:[], y:[], type:'scatter', mode:'lines', name:'PSD', line:{ color: PLY.blue, width: 1.5 } },
  ], baseLayout({
    xaxis: { ...baseLayout().xaxis, title:{ text:'Frequency (Hz)', font:{size:8} }, range:[1,250] },
    yaxis: { ...baseLayout().yaxis, title:{ text:'PSD (dB/Hz)', font:{size:8} } },
    margin: { t:6, r:12, b:32, l:48 },
  }), plyConfig);
}

// ===== STATUS CHIPS — sync with app.js state =====
function updateStatusChips() {
  // These are called by app.js via patched functions or can be called directly
  // Exposed as global for app.js to call
}

window.updateSCConnection = function(connected, portName) {
  const el = document.getElementById('sc-connection');
  const txt = document.getElementById('sc-connection-text');
  if (!el || !txt) return;
  if (connected) {
    el.className = 'sc connected';
    txt.textContent = (portName || 'Serial') + ' · Connected';
  } else {
    el.className = 'sc';
    txt.textContent = 'No connection';
  }
};

window.updateSCStream = function(active) {
  const el = document.getElementById('sc-stream');
  const txt = document.getElementById('sc-stream-text');
  if (!el || !txt) return;
  el.className = active ? 'sc streaming' : 'sc';
  txt.textContent = active ? 'Stream 1012 Hz' : 'Stream idle';
};

window.updateSCRecording = function(recording, duration) {
  const el = document.getElementById('sc-recording');
  const txt = document.getElementById('sc-recording-text');
  if (!el || !txt) return;
  el.className = recording ? 'sc recording' : 'sc';
  txt.textContent = recording ? `⏺ Recording · ${duration || '00:00'}` : 'Not recording';
};

window.updateSCFilter = function(fc, bw) {
  const txt = document.getElementById('sc-filter-text');
  if (txt) txt.textContent = `fc ${fc} Hz · BW ${bw} Hz`;
};

window.updateSCThreshold = function(mv) {
  const txt = document.getElementById('sc-threshold-text');
  if (txt) txt.textContent = `Threshold ${mv} mV`;
};

window.updateSCBeta = function(enabled) {
  const el = document.getElementById('sc-beta');
  const txt = document.getElementById('sc-beta-text');
  if (!el || !txt) return;
  el.className = enabled ? 'sc param' : 'sc';
  txt.textContent = enabled ? 'Auto-β ON' : 'Auto-β OFF';
};

// ===== SYNC SLIDER DISPLAYS =====
function setupSliderDisplays() {
  const syncPairs = [
    ['center-freq', 'center-freq-input', 'fc-display'],
    ['bandwidth', 'bandwidth-input', 'bw-display'],
    ['phase-threshold', 'phase-threshold-input', 'ph-thr-display'],
    ['phase-target', 'phase-target-input', 'ph-tgt-display'],
    ['prediction-delay', 'prediction-delay-input', 'delay-display'],
  ];

  syncPairs.forEach(([rangeId, numId, displayId]) => {
    const range = document.getElementById(rangeId);
    const num   = document.getElementById(numId);
    const disp  = document.getElementById(displayId);
    if (!range) return;

    range.addEventListener('input', () => {
      if (num)  num.value = range.value;
      if (disp) disp.textContent = parseFloat(range.value).toFixed(
        rangeId === 'prediction-delay' ? 0 : 1
      );
      onParamChange(rangeId, range.value);
    });

    if (num) num.addEventListener('input', () => {
      range.value = num.value;
      if (disp) disp.textContent = parseFloat(num.value).toFixed(
        rangeId === 'prediction-delay' ? 0 : 0
      );
      onParamChange(rangeId, num.value);
    });
  });

  // MVL window display
  const mvlSlider = document.getElementById('mvl-window');
  const mvlVal    = document.getElementById('mvl-window-value');
  if (mvlSlider && mvlVal) {
    mvlSlider.addEventListener('input', () => {
      mvlVal.textContent = parseFloat(mvlSlider.value).toFixed(2);
    });
  }

  // Magnitude threshold badge
  const magSlider = document.getElementById('magnitude-threshold');
  if (magSlider) {
    magSlider.addEventListener('input', () => {
      const v = parseFloat(magSlider.value).toFixed(1);
      const badge = document.getElementById('mag-badge');
      if (badge) badge.textContent = `Threshold ${v} mV`;
      window.updateSCThreshold(v);
    });
  }
}

function onParamChange(id, value) {
  if (id === 'center-freq' || id === 'bandwidth') {
    const fc = parseFloat(document.getElementById('center-freq')?.value || 0);
    const bw = parseFloat(document.getElementById('bandwidth')?.value || 0);
    window.updateSCFilter(fc.toFixed(1), bw.toFixed(1));
  }
}

// ===== MODAL =====
// Handled entirely by app.js (showRecordingsModal / closeRecordingsModal), which
// also loads the recordings list when it opens. There used to be a second set of
// listeners on the same buttons here; it was removed to leave a single owner.

// ===== PAUSE BUTTON SYNC =====
function setupPauseSync() {
  // Keep pause-btn-2 (stream bar) in sync with pause-btn (rail)
  const origBtn  = document.getElementById('pause-btn');
  const proxyBtn = document.getElementById('pause-btn-2');
  if (!origBtn || !proxyBtn) return;

  const obs = new MutationObserver(() => {
    const isActive = origBtn.classList.contains('btn-active');
    proxyBtn.classList.toggle('active', isActive);
    const t = origBtn.querySelector('.btn-text');
    proxyBtn.querySelector('.btn-text').textContent = t ? t.textContent : 'Pause';
  });
  obs.observe(origBtn, { attributes: true, childList: true, subtree: true });
}

// ===== CONSOLE MIRROR =====
// Mirror console entries to stream + HFO tab console strips
function setupConsoleMirror() {
  const mainConsole = document.getElementById('console');
  if (!mainConsole) return;

  const obs = new MutationObserver(() => {
    const lastLine = mainConsole.lastElementChild;
    if (!lastLine) return;
    ['console-stream', 'console-hfo'].forEach(id => {
      const el = document.getElementById(id);
      if (!el) return;
      const clone = lastLine.cloneNode(true);
      el.appendChild(clone);
      // Keep only last 3 lines
      while (el.children.length > 3) el.removeChild(el.firstChild);
      el.scrollTop = el.scrollHeight;
    });
  });

  obs.observe(mainConsole, { childList: true });
}

// ===== RESIZE OBSERVER =====
function setupResizeObserver() {
  if (!window.ResizeObserver) return;
  const ro = new ResizeObserver(() => {
    resizePanelPlots(TAB_PANELS[activeTab]);
  });
  const viz = document.querySelector('.viz');
  if (viz) ro.observe(viz);
}

// ===== INIT =====
document.addEventListener('DOMContentLoaded', () => {
  // Init only visible plots (filter tab is active by default)
  initBodePlots();
  // Stream plots init lazily when stream tab first opens

  // UI setup
  setupSliderDisplays();
  setupPauseSync();
  setupConsoleMirror();
  setupResizeObserver();

  // Expose switchTab globally so onclick= attrs work
  window.switchTab = switchTab;

  // Initial status chip values
  const fc = document.getElementById('center-freq')?.value || '30';
  const bw = document.getElementById('bandwidth')?.value || '10';
  window.updateSCFilter(parseFloat(fc).toFixed(1), parseFloat(bw).toFixed(1));
  window.updateSCThreshold(
    parseFloat(document.getElementById('magnitude-threshold')?.value || '200').toFixed(1)
  );
});
