/* =================================================================
   aDBSinador — ui-v5.js
   Interface layer of the redesign. It does NOT modify app.js.
   It loads AFTER app.js and adds:
     1. Collapsible control rail
     2. Maximize any plot to full screen
     3. Y axis modes for the envelope (Fit / Log / Full)
     4. Comodulogram palette with uniform luminance
     5. Readable typography and margins in ALL Plotly plots
     6. Collapsible console drawer + last line on the bar
     7. Key readout strip (KPI) and topbar status chips
   Everything is implemented by intercepting Plotly and reading the DOM that
   app.js already maintains, so no backend computation changes.
   ================================================================= */
(function () {
  'use strict';

  /* ---------------------------------------------------------------
     0. Style constants (mirror of styles-v5.css)
     --------------------------------------------------------------- */
  var C = {
    paper: '#0a0a0a', plot: '#0a0a0a', grid: '#1c1c1c',
    axis: '#8a8a8a', font: '#9a9a9a', line: '#2a2a2a', zero: '#2f2f2f',
    orange: '#e8601f', green: '#10b981', red: '#ef4444'
  };

  var PAC_SCALES = {
    ember: [[0, '#0b0b0b'], [0.18, '#2b1005'], [0.38, '#6b230a'],
            [0.58, '#b04412'], [0.76, '#e8601f'], [0.9, '#f79c4e'], [1, '#ffe3c4']],
    mono:  [[0, '#0a0a0a'], [0.25, '#3a2408'], [0.5, '#8a5410'],
            [0.75, '#d9931f'], [1, '#ffffff']],
    legacy: null   // null = keep the scale app.js sends
  };

  /* Envelope / magnitude plots the Y axis mode acts upon */
  var ENV_PLOTS = ['magnitude-stream-plot'];
  var PAC_PLOTS = ['pac-comodulogram'];

  var state = {
    envYMode: localStorage.getItem('adbs.envYMode') || 'fit',
    pacPalette: localStorage.getItem('adbs.pacPalette') || 'ember',
    railCollapsed: localStorage.getItem('adbs.railCollapsed') === '1',
    maximized: null,
    psdOpen: localStorage.getItem('adbs.psdOpen') === '1'
  };

  function $(id) { return document.getElementById(id); }
  function num(v, d) { var n = parseFloat(v); return isNaN(n) ? d : n; }

  /* ===============================================================
     1. Plotly interceptor — legibility + Y axis + palette
     =============================================================== */
  function divId(gd) {
    if (!gd) return '';
    if (typeof gd === 'string') return gd.replace(/^#/, '');
    return gd.id || '';
  }

  /* Type scale and margins: the original problem was font-size 8-9 with
     36/48 px margins that squeezed the plotting area. */
  function upgradeLayout(layout, id) {
    if (!layout) return layout;

    layout.paper_bgcolor = layout.paper_bgcolor || C.paper;
    layout.plot_bgcolor = layout.plot_bgcolor || C.plot;

    layout.font = Object.assign({}, layout.font, {
      family: "'IBM Plex Mono', monospace",
      size: 12,
      color: C.font
    });

    // Margins: real room for the axis titles without clipping the plot
    var m = layout.margin || {};
    layout.margin = {
      t: Math.max(m.t == null ? 0 : m.t, 14),
      r: Math.max(m.r == null ? 0 : m.r, 20),
      b: Math.max(m.b == null ? 0 : m.b, 46),
      l: Math.max(m.l == null ? 0 : m.l, 66)
    };

    ['xaxis', 'yaxis', 'xaxis2', 'yaxis2'].forEach(function (k) {
      var ax = layout[k];
      if (!ax) return;
      ax.gridcolor = C.grid;
      ax.linecolor = C.line;
      ax.zerolinecolor = C.zero;
      ax.tickcolor = '#3a3a3a';
      ax.color = C.axis;
      ax.tickfont = Object.assign({}, ax.tickfont, { size: 11, color: C.axis });
      if (ax.title) {
        if (typeof ax.title === 'string') ax.title = { text: ax.title };
        ax.title.font = Object.assign({}, ax.title.font, { size: 12, color: C.font });
        ax.title.standoff = 12;
      }
    });

    if (layout.legend) {
      layout.legend.font = Object.assign({}, layout.legend.font, { size: 12 });
      layout.legend.bgcolor = 'rgba(10,10,10,0.75)';
      layout.legend.bordercolor = 'rgba(232,96,31,0.25)';
      layout.legend.borderwidth = 1;
    }

    if (layout.polar) {
      layout.polar.bgcolor = C.plot;
      ['radialaxis', 'angularaxis'].forEach(function (k) {
        if (!layout.polar[k]) return;
        layout.polar[k].gridcolor = C.grid;
        layout.polar[k].color = C.axis;
        layout.polar[k].tickfont = Object.assign({}, layout.polar[k].tickfont, { size: 11 });
      });
      layout.margin = { t: 28, r: 28, b: 28, l: 28 };
    }

    if (Array.isArray(layout.annotations)) {
      layout.annotations.forEach(function (a) {
        a.font = Object.assign({}, a.font, { size: Math.max((a.font && a.font.size) || 0, 12) });
        if (a.borderpad != null) a.borderpad = Math.max(a.borderpad, 5);
      });
    }

    // More visible threshold lines
    if (Array.isArray(layout.shapes)) {
      layout.shapes.forEach(function (s) {
        if (s.line && s.line.dash === 'dash' && s.line.width && s.line.width < 2) s.line.width = 2;
      });
    }

    if (ENV_PLOTS.indexOf(id) !== -1) applyEnvYMode(layout, id);

    return layout;
  }

  /* --- Envelope Y axis mode -------------------------------------------
     'fit'  : range fitted to the data while keeping the threshold in view.
              Fixes the "it looks like a flat line at the bottom but zooming
              in it was a wave" case: the 0–1650 range flattened the signal.
     'log'  : logarithmic scale, reveals small oscillations.
     'full' : full ADC range (original behavior).
  -------------------------------------------------------------------- */
  function envDataRange(id) {
    var gd = $(id);
    if (!gd || !gd.data) return null;
    var lo = Infinity, hi = -Infinity;
    gd.data.forEach(function (tr) {
      if (tr.mode === 'markers' || !tr.y) return;
      for (var i = 0; i < tr.y.length; i++) {
        var v = tr.y[i];
        if (typeof v !== 'number' || !isFinite(v)) continue;
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      }
    });
    return isFinite(lo) && isFinite(hi) ? { lo: lo, hi: hi } : null;
  }

  function currentThreshold() {
    var el = $('magnitude-threshold');
    return el ? num(el.value, 200) : 200;
  }

  function applyEnvYMode(layout, id) {
    var thr = currentThreshold();
    var r = envDataRange(id);
    if (!layout.yaxis) layout.yaxis = {};
    var ax = layout.yaxis;
    delete ax.autorange;

    if (state.envYMode === 'full') {
      ax.type = 'linear';
      ax.range = [0, 1650];
    } else if (state.envYMode === 'log') {
      var lo = r ? Math.max(1, r.lo * 0.6) : 1;
      var hi = Math.max(r ? r.hi : thr, thr) * 1.5;
      ax.type = 'log';
      ax.range = [Math.log10(lo), Math.log10(hi)];
    } else {
      ax.type = 'linear';
      if (r) {
        var top = Math.max(r.hi, thr) * 1.12;
        var floor = Math.min(r.lo, thr);
        var bot = Math.max(0, floor - (top - floor) * 0.10);
        if (top - bot < 1) { bot = Math.max(0, bot - 0.5); top = bot + 1; }
        ax.range = [bot, top];
      } else {
        ax.range = [0, Math.max(thr * 1.6, 100)];
      }
    }

    // Green band above the threshold + readable threshold line
    var top = state.envYMode === 'full' ? 1650 : (r ? Math.max(r.hi, thr) * 3 : thr * 3);
    var keep = (layout.shapes || []).filter(function (s) { return !s._adbsThr; });
    keep.push({ _adbsThr: 1, type: 'rect', xref: 'paper', yref: 'y', x0: 0, x1: 1,
      y0: thr, y1: top, fillcolor: 'rgba(16,185,129,0.07)', line: { width: 0 } });
    keep.push({ _adbsThr: 1, type: 'line', xref: 'paper', x0: 0, x1: 1,
      y0: thr, y1: thr, line: { color: C.red, width: 2, dash: 'dash' } });
    layout.shapes = keep;

    var anns = (layout.annotations || []).filter(function (a) { return !a._adbsThr; });
    anns.push({ _adbsThr: 1, x: 0.012, xref: 'paper', y: thr, text: 'Threshold ' + thr.toFixed(0) + ' mV',
      showarrow: false, xanchor: 'left', yanchor: 'bottom',
      font: { color: '#ffb4a8', size: 12 },
      bgcolor: 'rgba(10,10,10,0.85)', bordercolor: C.red, borderwidth: 1, borderpad: 5 });
    layout.annotations = anns;
  }

  /* --- Comodulogram palette ------------------------------------------ */
  function upgradeData(data, id) {
    if (!Array.isArray(data)) return data;

    if (PAC_PLOTS.indexOf(id) !== -1) {
      var scale = PAC_SCALES[state.pacPalette];
      data.forEach(function (tr) {
        if (tr.type !== 'heatmap') return;
        if (scale) tr.colorscale = scale;
        tr.zsmooth = tr.zsmooth || 'best';
        tr.colorbar = Object.assign({ thickness: 14, len: 0.92, outlinewidth: 0 }, tr.colorbar, {
          tickfont: { size: 11, color: C.font },
          title: { text: 'MVL', font: { size: 11, color: C.font }, side: 'right' }
        });
      });
    }

    // Lines and markers below the legibility threshold
    data.forEach(function (tr) {
      if (tr.line && tr.line.width != null && tr.line.width < 1.6) tr.line.width = 1.6;
      if (tr.mode && tr.mode.indexOf('markers') !== -1 && tr.marker &&
          tr.marker.size != null && tr.marker.size < 8) tr.marker.size = 8;
    });

    return data;
  }

  function wrapPlotly() {
    if (!window.Plotly || window.Plotly.__adbsV5) return false;
    ['newPlot', 'react'].forEach(function (fn) {
      var orig = window.Plotly[fn];
      if (typeof orig !== 'function') return;
      window.Plotly[fn] = function (gd, data, layout, config) {
        var id = divId(gd);
        try {
          data = upgradeData(data, id);
          layout = upgradeLayout(layout, id);
          config = Object.assign({ responsive: true, displayModeBar: false }, config);
        } catch (e) { /* never block the plotting */ }
        return orig.call(this, gd, data, layout, config);
      };
    });

    var origRelayout = window.Plotly.relayout;
    if (typeof origRelayout === 'function') {
      window.Plotly.relayout = function (gd, update) {
        var id = divId(gd);
        try {
          // If app.js re-imposes the 0–1650 range on the envelope, replace it
          if (ENV_PLOTS.indexOf(id) !== -1 && update && state.envYMode !== 'full') {
            if ('yaxis.range' in update || 'yaxis.range[0]' in update) {
              var probe = { yaxis: {} };
              applyEnvYMode(probe, id);
              update = Object.assign({}, update);
              delete update['yaxis.range[0]'];
              delete update['yaxis.range[1]'];
              update['yaxis.range'] = probe.yaxis.range;
              update['yaxis.type'] = probe.yaxis.type;
            }
          }
        } catch (e) { /* noop */ }
        return origRelayout.call(this, gd, update);
      };
    }

    window.Plotly.__adbsV5 = true;
    return true;
  }

  function redrawEnv() {
    ENV_PLOTS.forEach(function (id) {
      var gd = $(id);
      if (!gd || !gd.data || !window.Plotly) return;
      var layout = Object.assign({}, gd.layout);
      applyEnvYMode(layout, id);
      window.Plotly.relayout(gd, {
        'yaxis.type': layout.yaxis.type,
        'yaxis.range': layout.yaxis.range,
        shapes: layout.shapes,
        annotations: layout.annotations
      });
    });
  }

  function redrawPac() {
    PAC_PLOTS.forEach(function (id) {
      var gd = $(id);
      if (!gd || !gd.data || !gd.data.length || !window.Plotly) return;
      var scale = PAC_SCALES[state.pacPalette];
      if (!scale) return;
      gd.data.forEach(function (tr, i) {
        if (tr.type === 'heatmap') window.Plotly.restyle(gd, { colorscale: [scale] }, [i]);
      });
    });
  }

  /* ===============================================================
     2. Collapsible rail
     =============================================================== */
  function applyRail() {
    document.body.classList.toggle('rail-collapsed', state.railCollapsed);
    var btn = $('rail-toggle');
    if (btn) {
      btn.textContent = state.railCollapsed ? '›' : '‹';
      btn.title = state.railCollapsed ? 'Expand controls' : 'Collapse controls';
    }
    localStorage.setItem('adbs.railCollapsed', state.railCollapsed ? '1' : '0');
    resizeAllPlots();
  }

  /* ===============================================================
     3. Maximize plot
     =============================================================== */
  function openMax(plotId) {
    var body = $(plotId);
    if (!body) return;
    var cell = body.closest('.plot-cell');
    var overlay = $('plot-overlay');
    var inner = $('plot-overlay-inner');
    if (!cell || !overlay || !inner) return;

    state.maximized = { plotId: plotId, cell: cell, placeholder: document.createElement('div') };
    state.maximized.placeholder.style.cssText = 'display:flex;flex-direction:column;background:#111111;min-height:0;min-width:0;';
    cell.parentNode.insertBefore(state.maximized.placeholder, cell);
    inner.appendChild(cell);
    overlay.classList.add('open');
    resizeAllPlots();
  }

  function closeMax() {
    if (!state.maximized) return;
    var m = state.maximized;
    m.placeholder.parentNode.insertBefore(m.cell, m.placeholder);
    m.placeholder.remove();
    $('plot-overlay').classList.remove('open');
    state.maximized = null;
    resizeAllPlots();
  }

  function resizeAllPlots() {
    if (!window.Plotly) return;
    setTimeout(function () {
      document.querySelectorAll('.plot-body').forEach(function (el) {
        if (el.data) { try { window.Plotly.Plots.resize(el); } catch (e) {} }
      });
    }, 220);
  }

  /* ===============================================================
     4. Tabs and console
     =============================================================== */
  var TABS = ['filter', 'stream', 'hfo'];

  /* proto.js owns switchTab: it lazily initializes the stream plots and the
     four Beta-HFO ones once the panel has real dimensions. Here we ONLY wrap it
     to remember the tab and resize; replacing it left the HFO plots
     uncreated. */
  function wrapSwitchTab() {
    var orig = window.switchTab;
    if (typeof orig !== 'function' || orig.__adbsV5) return false;
    var wrapped = function (name) {
      var r = orig.apply(this, arguments);
      if (TABS.indexOf(name) !== -1) localStorage.setItem('adbs.tab', name);
      resizeAllPlots();
      return r;
    };
    wrapped.__adbsV5 = true;
    window.switchTab = wrapped;
    return true;
  }

  window.toggleConsole = function (stripId) {
    var strip = $(stripId);
    if (strip) strip.classList.toggle('open');
  };

  /* Only the last line goes on the status bar. Mirroring #console into the
     consoles of the other tabs is already done by proto.js
     (setupConsoleMirror); duplicating it here produced repeated lines. */
  function mirrorConsole() {
    var src = $('console');
    if (!src) return;
    var lines = src.querySelectorAll('.console-line');
    var last = lines.length ? lines[lines.length - 1] : null;
    if (!last) return;
    var text = last.textContent || '';
    var cls = last.className.indexOf('log-error') !== -1 ? 'is-error'
            : last.className.indexOf('log-success') !== -1 ? 'is-success'
            : last.className.indexOf('log-warning') !== -1 ? 'is-warning' : '';
    ['console-last-filter', 'console-last-stream', 'console-last-hfo'].forEach(function (id) {
      var el = $(id);
      if (!el) return;
      el.textContent = text;
      el.className = 'console-last-line ' + cls;
    });
  }

  /* ===============================================================
     5. Collapsible PSD
     =============================================================== */
  function applyPsd() {
    var strip = $('psd-strip');
    if (!strip) return;
    strip.classList.toggle('collapsed', !state.psdOpen);
    var title = $('psd-toggle-title');
    if (title) {
      title.textContent = (state.psdOpen ? '▾ ' : '▸ ') + 'Welch PSD — Power Spectrum 1–250 Hz';
    }
    localStorage.setItem('adbs.psdOpen', state.psdOpen ? '1' : '0');
    resizeAllPlots();
  }

  /* ===============================================================
     6. Status chips and key readouts
     =============================================================== */
  function syncChips() {
    var conn = $('connection-status');
    var connected = conn && conn.classList.contains('status-connected');
    var chip = $('sc-connection');
    if (chip) {
      chip.classList.toggle('connected', !!connected);
      var port = $('port-select');
      var label = connected && port && port.value ? port.value + ' · Connected' : 'No connection';
      $('sc-connection-text').textContent = label;
    }

    var streamBtn = $('toggle-stream');
    var streaming = streamBtn && /stop|detener|■/i.test(streamBtn.textContent);
    var sChip = $('sc-stream');
    if (sChip) {
      sChip.classList.toggle('streaming', !!streaming);
      $('sc-stream-text').textContent = streaming ? 'Stream 1012 Hz' : 'Stream idle';
    }

    var rec = $('recording-status');
    var recording = rec && rec.classList.contains('status-recording');
    var rChip = $('sc-recording');
    if (rChip) {
      rChip.classList.toggle('recording', !!recording);
      var dur = $('recording-duration');
      $('sc-recording-text').textContent = recording
        ? 'Recording' + (dur ? ' · ' + dur.textContent : '')
        : 'Not recording';
    }

    var fc = $('center-freq'), bw = $('bandwidth');
    if (fc && bw) {
      $('sc-filter-text').textContent = 'fc ' + num(fc.value, 0).toFixed(1) +
        ' Hz · BW ' + num(bw.value, 0).toFixed(1) + ' Hz';
    }

    var thr = currentThreshold();
    $('sc-threshold-text').textContent = 'Threshold ' + thr.toFixed(0) + ' mV';

    var beta = $('auto-beta-toggle');
    var bChip = $('sc-beta');
    if (beta && bChip) {
      bChip.classList.toggle('param', beta.checked);
      $('sc-beta-text').textContent = 'Auto-β ' + (beta.checked ? 'ON' : 'OFF');
    }

    // Header badges
    var magBadge = $('mag-badge');
    if (magBadge) magBadge.textContent = 'Threshold ' + thr.toFixed(0) + ' mV';
    var phBadge = $('phase-badge');
    var pt = $('phase-threshold'), pg = $('phase-target');
    if (phBadge && pt && pg) {
      phBadge.textContent = '±' + num(pt.value, 10).toFixed(0) + '° · target ' + num(pg.value, 0).toFixed(0) + '°';
    }

    // Mirror the duplicated selects of the stream bar
    ['time-scale-select', 'y-scale-mode'].forEach(function (id) {
      var a = $(id), b = $(id + '-2');
      if (a && b && b.value !== a.value) b.value = a.value;
    });

    // Mirror the values into the rail displays
    [['phase-threshold', 'ph-thr-display', 0], ['phase-target', 'ph-tgt-display', 0],
     ['prediction-delay', 'delay-display', 0]].forEach(function (p) {
      var src = $(p[0]), dst = $(p[1]);
      if (src && dst) dst.textContent = num(src.value, 0).toFixed(p[2]);
    });
  }

  /* Key readouts derived from what is already plotted — nothing asked of the backend */
  var pulseHistory = [];

  function syncKpis() {
    var thr = currentThreshold();
    var kThr = $('kpi-thr');
    if (kThr) kThr.textContent = thr.toFixed(0);

    var gd = $('magnitude-stream-plot');
    if (gd && gd.data && gd.data.length) {
      var tr = null;
      for (var i = 0; i < gd.data.length; i++) {
        if (gd.data[i].y && gd.data[i].mode !== 'markers') { tr = gd.data[i]; break; }
      }
      if (tr && tr.y && tr.y.length) {
        var y = tr.y, n = y.length;
        // Mean of the last 250 ms (≈253 samples at 1012 Hz)
        var w = Math.min(n, 253), sum = 0, cnt = 0;
        for (var j = n - w; j < n; j++) {
          if (typeof y[j] === 'number' && isFinite(y[j])) { sum += y[j]; cnt++; }
        }
        var kMag = $('kpi-mag');
        if (kMag && cnt) kMag.textContent = (sum / cnt).toFixed(0);

        // % of time above threshold over 1 s
        var w2 = Math.min(n, 1012), over = 0, tot = 0;
        for (var k = n - w2; k < n; k++) {
          if (typeof y[k] !== 'number' || !isFinite(y[k])) continue;
          tot++;
          if (y[k] > thr) over++;
        }
        var kOver = $('kpi-over');
        if (kOver && tot) kOver.textContent = Math.round(100 * over / tot);
      }
    }

    // Pulses over 10 s: count the markers of the pulse trace
    var vgd = $('voltage-plot');
    if (vgd && vgd.data) {
      var count = 0;
      vgd.data.forEach(function (tr2) {
        if (tr2.mode && tr2.mode.indexOf('markers') !== -1 && tr2.x) count += tr2.x.length;
      });
      var now = Date.now();
      pulseHistory.push({ t: now, n: count });
      pulseHistory = pulseHistory.filter(function (p) { return now - p.t <= 10000; });
      var total = 0, prev = null;
      pulseHistory.forEach(function (p) {
        if (prev !== null && p.n > prev) total += p.n - prev;
        prev = p.n;
      });
      var kP = $('kpi-pulses');
      if (kP) kP.textContent = total > 0 ? total : count;
    }
  }

  /* ===============================================================
     7. Stimulation mode: dims the phase controls
     =============================================================== */
  function syncStimMode() {
    var t = $('stim-mode-toggle');
    if (!t) return;
    document.querySelectorAll('.phase-only').forEach(function (el) {
      el.classList.toggle('disabled-section', t.checked);
    });
    var hint = $('stim-mode-hint');
    if (hint) {
      hint.textContent = t.checked
        ? 'Continuous 130 Hz pulses while Magnitude > Threshold. Phase ignored.'
        : 'One pulse per cycle when the phase enters the target window.';
    }
  }

  /* ===============================================================
     8. Startup
     =============================================================== */
  function init() {
    wrapPlotly();

    // Rail
    var railBtn = $('rail-toggle');
    if (railBtn) railBtn.addEventListener('click', function () {
      state.railCollapsed = !state.railCollapsed;
      applyRail();
    });
    var stub = $('rail-stub');
    if (stub) stub.addEventListener('click', function () {
      state.railCollapsed = false;
      applyRail();
    });
    applyRail();

    // Maximize
    document.addEventListener('click', function (e) {
      var btn = e.target.closest('.plot-max-btn');
      if (btn) {
        e.stopPropagation();
        if (state.maximized) closeMax();
        openMax(btn.getAttribute('data-max'));
      }
    });
    var closeBtn = $('plot-overlay-close');
    if (closeBtn) closeBtn.addEventListener('click', closeMax);
    var overlay = $('plot-overlay');
    if (overlay) overlay.addEventListener('click', function (e) {
      if (e.target === overlay) closeMax();
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        if (state.maximized) closeMax();
        else {
          var modal = $('recordings-modal');
          if (modal && modal.classList.contains('open')) modal.classList.remove('open');
        }
      }
    });

    // Envelope Y axis mode
    var seg = $('env-y-seg');
    if (seg) {
      seg.querySelectorAll('button').forEach(function (b) {
        b.classList.toggle('active', b.getAttribute('data-envy') === state.envYMode);
        b.addEventListener('click', function (e) {
          e.stopPropagation();
          state.envYMode = b.getAttribute('data-envy');
          localStorage.setItem('adbs.envYMode', state.envYMode);
          seg.querySelectorAll('button').forEach(function (o) {
            o.classList.toggle('active', o === b);
          });
          redrawEnv();
        });
      });
    }

    // PAC palette
    var pal = $('pac-palette');
    if (pal) {
      pal.value = state.pacPalette;
      pal.addEventListener('change', function () {
        state.pacPalette = pal.value;
        localStorage.setItem('adbs.pacPalette', state.pacPalette);
        redrawPac();
      });
    }

    // Collapsible PSD
    var psdHdr = $('fft-panel-title');
    if (psdHdr) psdHdr.addEventListener('click', function (e) {
      if (e.target.closest('button') && e.target.id !== 'psd-toggle-title') return;
      state.psdOpen = !state.psdOpen;
      applyPsd();
    });
    applyPsd();

    // Threshold: redraw the envelope when it moves
    ['magnitude-threshold', 'magnitude-threshold-input'].forEach(function (id) {
      var el = $(id);
      if (el) el.addEventListener('input', function () { redrawEnv(); });
    });

    // Stimulation mode
    var stim = $('stim-mode-toggle');
    if (stim) stim.addEventListener('change', syncStimMode);
    syncStimMode();

    // Recordings modal (uses .open instead of style.display)
    var openRec = $('view-recordings-btn'), modal = $('recordings-modal'), closeRec = $('close-modal');
    if (openRec && modal) openRec.addEventListener('click', function () { modal.classList.add('open'); });
    if (closeRec && modal) closeRec.addEventListener('click', function () { modal.classList.remove('open'); });
    if (modal) modal.addEventListener('click', function (e) {
      if (e.target === modal) modal.classList.remove('open');
    });

    // Remembered tab (proto.js defines switchTab in its own
     // DOMContentLoaded, which runs before this init)
    wrapSwitchTab();
    var saved = localStorage.getItem('adbs.tab');
    if (saved && saved !== 'filter' && typeof window.switchTab === 'function') {
      window.switchTab(saved);
    }

    // Lightweight synchronization loops
    setInterval(function () { syncChips(); mirrorConsole(); }, 350);
    setInterval(syncKpis, 250);

    window.addEventListener('resize', resizeAllPlots);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  // If Plotly or proto.js load late, retry wrapping them
  var tries = 0;
  var iv = setInterval(function () {
    var a = wrapPlotly();
    var b = window.switchTab && window.switchTab.__adbsV5 ? true : wrapSwitchTab();
    if ((a && b) || ++tries > 40) clearInterval(iv);
  }, 250);
})();
