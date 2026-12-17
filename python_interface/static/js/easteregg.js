/* ================================================================
   Megaomega Easter Egg v4 — "Logo Reveal"
   Script: central flare → circuits spreading out → liquid gold rising and
   solidifying the emblem → bloom → wordmark with a shine sweep → tagline →
   the circuits fade out.
   Trigger: 5 clicks on the topbar logo (.app-logo).
   Assets: /static/images/egg-emblem.png · egg-wordmark.png · egg-tagline.png
   ================================================================ */

(function () {
  'use strict';

  /* ── Timings (s) ─────────────────────────────────────────────── */
  var T = {
    flare:    0.00,
    circuits: 0.28,
    pour:     1.35,   // the gold starts rising
    pourEnd:  2.65,   // emblem complete
    lock:     2.70,   // bloom + shockwave
    word:     3.30,
    tagline:  4.55,
    fadeOut:  7.60,   // the circuits fade out
    close:   11.50
  };

  /* ── Asset path ──────────────────────────────────────────────── */
  /* Production serves /static/images/. A host can set window.MO_EGG_BASE to
     use relative paths. */
  var BASE = window.MO_EGG_BASE || '/static/images/';

  /* ── Trigger ─────────────────────────────────────────────────── */
  var clickCount = 0, clickTimer = null;

  function initLogoTrigger() {
    document.addEventListener('click', function (e) {
      var logo = e.target && e.target.closest ? e.target.closest('.app-logo') : null;
      if (!logo) return;
      clickCount++;
      if (clickTimer) clearTimeout(clickTimer);
      clickTimer = setTimeout(function () { clickCount = 0; }, 2000);
      if (clickCount >= 5) {
        clickCount = 0;
        clearTimeout(clickTimer);
        launchEgg();
      }
    });
    var s = document.createElement('style');
    s.textContent = '.app-logo{cursor:pointer}';
    document.head.appendChild(s);
  }

  window.launchMegaomegaEgg = function () { launchEgg(); };

  /* ── Utilities ───────────────────────────────────────────────── */
  var PI2 = Math.PI * 2;
  var rand = function (a, b) { return a + Math.random() * (b - a); };
  var clamp = function (v, a, b) { return Math.min(Math.max(v, a), b); };
  var norm = function (t, a, b) { return clamp((t - a) / (b - a), 0, 1); };
  var easeOut = function (t) { return 1 - Math.pow(1 - t, 3); };
  var easeInOut = function (t) { return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2; };

  /* ── Overlay ─────────────────────────────────────────────────── */
  function buildOverlay() {
    var el = document.createElement('div');
    el.id = 'mo-egg-overlay';
    el.style.cssText =
      'position:fixed;inset:0;z-index:9999;background:#000;overflow:hidden;cursor:pointer;' +
      'display:flex;align-items:center;justify-content:center;' +
      'opacity:0;transition:opacity 0.3s ease;';

    el.innerHTML =
      '<canvas id="mo-canvas" style="position:absolute;inset:0;"></canvas>' +

      '<div style="position:relative;z-index:10;display:flex;flex-direction:column;' +
        'align-items:center;gap:clamp(14px,2vh,30px);pointer-events:none;padding:0 6vw;">' +

        /* Emblem: revealed bottom-up following the gold level */
        '<img id="mo-emblem" src="' + BASE + 'egg-emblem.png" alt="" ' +
          'style="height:clamp(190px,34vh,420px);width:auto;' +
          'clip-path:inset(100% 0 0 0);will-change:clip-path,filter;">' +

        /* Wordmark: shine sweep from left to right */
        '<img id="mo-wordmark" src="' + BASE + 'egg-wordmark.png" alt="MEGAOMEGA" ' +
          'style="width:clamp(320px,52vw,900px);height:auto;opacity:0;' +
          '-webkit-mask-image:linear-gradient(90deg,#000 0%,#000 0%,transparent 0%);' +
          'mask-image:linear-gradient(90deg,#000 0%,#000 0%,transparent 0%);' +
          'will-change:opacity,mask-image;">' +

        /* Tagline */
        '<img id="mo-tagline" src="' + BASE + 'egg-tagline.png" alt="Engineering for wellbeing" ' +
          'style="width:clamp(250px,40vw,700px);height:auto;opacity:0;' +
          'transition:opacity 1.1s ease, letter-spacing 1.1s ease;">' +
      '</div>' +

      '<div id="mo-hint" style="position:absolute;bottom:34px;left:50%;transform:translateX(-50%);' +
        'font-family:\'IBM Plex Mono\',monospace;font-size:clamp(12px,1.05vw,17px);' +
        'letter-spacing:0.24em;color:rgba(255,214,170,0.34);text-transform:uppercase;' +
        'opacity:0;transition:opacity 0.8s ease;">click to close &middot; esc</div>';

    document.body.appendChild(el);
    return el;
  }

  /* ── PCB-style circuits ──────────────────────────────────────── */
  function buildCircuits(W, H, cx, cy) {
    var traces = [], pads = [];
    var reach = Math.hypot(W, H) * 0.58;
    var ring = Math.min(W, H) * 0.16;      // they start on a ring, not on the exact point
    var COUNT = 64;
    var QUARTER = Math.PI / 4, HALF = Math.PI / 2;

    for (var k = 0; k < COUNT; k++) {
      var base = (PI2 / COUNT) * k + rand(-0.05, 0.05);
      var ang = base;
      var x = cx + Math.cos(base) * ring * rand(0.35, 1);
      var y = cy + Math.sin(base) * ring * rand(0.35, 1);
      var pts = [{ x: x, y: y }];
      var dist = 0;
      var steps = 10 + Math.floor(rand(0, 7));

      for (var s = 0; s < steps; s++) {
        /* 45°/90° turns, like a printed circuit trace */
        if (s > 0) {
          var roll = Math.random();
          if (roll < 0.42) ang = base + (Math.random() < 0.5 ? QUARTER : -QUARTER);
          else if (roll < 0.60) ang = base + (Math.random() < 0.5 ? HALF : -HALF);
          else ang = base;
        }
        var len = rand(0.035, 0.085) * reach;
        x += Math.cos(ang) * len;
        y += Math.sin(ang) * len;
        dist += len;
        pts.push({ x: x, y: y });
        if (dist > reach) break;
      }

      var total = 0;
      for (var i = 1; i < pts.length; i++) total += Math.hypot(pts[i].x - pts[i-1].x, pts[i].y - pts[i-1].y);
      traces.push({ pts: pts, total: total, delay: rand(0, 0.5), speed: rand(1, 1.9),
        w: rand(0.8, 1.9), a: rand(0.22, 0.6) });

      pads.push({ x: x, y: y, r: rand(2.2, 4.4), delay: rand(0.5, 1.1), pulse: Math.random() });
      var extra = 1 + Math.floor(Math.random() * 2);
      for (var e = 0; e < extra; e++) {
        if (pts.length < 4) break;
        var m = pts[2 + Math.floor(Math.random() * (pts.length - 3))];
        pads.push({ x: m.x, y: m.y, r: rand(1.3, 2.6), delay: rand(0.35, 1), pulse: Math.random() });
      }
    }
    return { traces: traces, pads: pads };
  }

  function drawCircuits(ctx, cir, t, fade, S) {
    var grow = norm(t, T.circuits, T.circuits + 1.25);
    cir.traces.forEach(function (tr) {
      var g = clamp((grow - tr.delay / 1.6) * tr.speed, 0, 1);
      if (g <= 0) return;
      var want = tr.total * easeOut(g);
      var acc = 0;
      ctx.beginPath();
      ctx.moveTo(tr.pts[0].x, tr.pts[0].y);
      for (var i = 1; i < tr.pts.length; i++) {
        var p0 = tr.pts[i-1], p1 = tr.pts[i];
        var seg = Math.hypot(p1.x - p0.x, p1.y - p0.y);
        if (acc + seg <= want) { ctx.lineTo(p1.x, p1.y); acc += seg; }
        else {
          var k = (want - acc) / seg;
          ctx.lineTo(p0.x + (p1.x - p0.x) * k, p0.y + (p1.y - p0.y) * k);
          break;
        }
      }
      ctx.strokeStyle = 'rgba(255,176,92,' + (tr.a * fade).toFixed(3) + ')';
      ctx.lineWidth = tr.w * S;
      ctx.shadowColor = 'rgba(255,150,60,' + (0.55 * fade).toFixed(3) + ')';
      ctx.shadowBlur = 9 * S;
      ctx.stroke();
      ctx.shadowBlur = 0;
    });

    cir.pads.forEach(function (p) {
      var a = clamp(grow * 1.4 - p.delay, 0, 1) * fade;
      if (a <= 0) return;
      var puls = 0.6 + 0.4 * Math.sin(t * 3 + p.pulse * PI2);
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r * S, 0, PI2);
      ctx.fillStyle = 'rgba(255,214,150,' + (a * puls * 0.9).toFixed(3) + ')';
      ctx.shadowColor = 'rgba(255,170,80,' + (a * 0.8).toFixed(3) + ')';
      ctx.shadowBlur = 12 * S;
      ctx.fill();
      ctx.shadowBlur = 0;
    });
  }

  /* ── Engine ──────────────────────────────────────────────────── */
  function runCanvas(canvas, refs) {
    var ctx = canvas.getContext('2d');
    var W, H, cx, cy, S, dpr, cir;

    function resize() {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      W = window.innerWidth; H = window.innerHeight;
      canvas.width = W * dpr; canvas.height = H * dpr;
      canvas.style.width = W + 'px'; canvas.style.height = H + 'px';
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      cx = W / 2; cy = H / 2;
      S = clamp(Math.min(W, H) / 900, 0.7, 1.7);
      cir = buildCircuits(W, H, cx, cy);
    }
    resize();
    window.addEventListener('resize', resize);

    var alive = true, startT = null;
    var sparks = [], drops = [], shock = null, nodes = null;

    function seedDrops(box) {
      for (var i = 0; i < 26; i++) {
        drops.push({
          x: box.cx + rand(-box.w * 0.34, box.w * 0.34),
          y: box.bottom + rand(0, 60) * S,
          vy: -rand(40, 130) * S,
          r: rand(1.4, 4.2) * S,
          life: rand(0.6, 1.5), age: 0
        });
      }
    }

    function burst(n, spread, x, y) {
      for (var i = 0; i < n; i++) {
        var a = rand(0, PI2), sp = rand(0.6, 4.6) * spread * S;
        sparks.push({ x: x, y: y, vx: Math.cos(a) * sp, vy: Math.sin(a) * sp,
          r: rand(0.7, 2.6) * S, life: rand(0.5, 1.2), age: 0 });
      }
    }
    burst(120, 1.6, cx, cy);

    function frame(ts) {
      if (!alive) return;
      if (!startT) startT = ts;
      var t = (ts - startT) / 1000;
      var dt = 1 / 60;

      /* Background */
      ctx.clearRect(0, 0, W, H);
      var vig = ctx.createRadialGradient(cx, cy, 0, cx, cy, Math.max(W, H) * 0.8);
      vig.addColorStop(0, '#0b0704');
      vig.addColorStop(0.55, '#050302');
      vig.addColorStop(1, '#000');
      ctx.fillStyle = vig;
      ctx.fillRect(0, 0, W, H);

      var circFade = 1 - norm(t, T.fadeOut, T.fadeOut + 1.7);

      /* Initial flare */
      var fl = 1 - norm(t, 0, 0.85);
      if (fl > 0) {
        var fr = (0.05 + easeOut(norm(t, 0, 0.5)) * 0.34) * Math.min(W, H);
        var fg = ctx.createRadialGradient(cx, cy, 0, cx, cy, fr);
        fg.addColorStop(0, 'rgba(255,248,235,' + (0.95 * fl).toFixed(3) + ')');
        fg.addColorStop(0.25, 'rgba(255,196,110,' + (0.7 * fl).toFixed(3) + ')');
        fg.addColorStop(1, 'rgba(255,120,40,0)');
        ctx.fillStyle = fg;
        ctx.fillRect(0, 0, W, H);
      }

      if (circFade > 0) drawCircuits(ctx, cir, t, circFade, S);

      /* Emblem box in screen coordinates */
      var box = null;
      if (refs.emblem) {
        var r = refs.emblem.getBoundingClientRect();
        if (r.width > 0) box = { cx: r.left + r.width / 2, w: r.width, top: r.top, bottom: r.bottom, h: r.height };
      }
      if (!box) {
        var fb = Math.min(W, H) * 0.30;
        box = { cx: cx, w: fb, top: cy - fb * 0.75, bottom: cy + fb * 0.25, h: fb };
      }

      /* Soft shadow separating the lockup from the circuit mesh */
      var sepA = norm(t, T.circuits + 0.3, T.circuits + 1);
      if (sepA > 0) {
        var sg = ctx.createRadialGradient(box.cx, box.top + box.h * 0.62, 0,
          box.cx, box.top + box.h * 0.62, box.h * 1.4);
        sg.addColorStop(0, 'rgba(0,0,0,' + (0.9 * sepA).toFixed(3) + ')');
        sg.addColorStop(0.55, 'rgba(0,0,0,' + (0.62 * sepA).toFixed(3) + ')');
        sg.addColorStop(1, 'rgba(0,0,0,0)');
        ctx.fillStyle = sg;
        ctx.fillRect(0, 0, W, H);
      }

      /* Rising liquid gold */
      if (box) {
        var pour = norm(t, T.pour, T.pourEnd);
        var level = box.bottom - easeInOut(pour) * box.h;   // y of the meniscus

        if (refs.emblem) {
          var pct = (1 - easeInOut(pour)) * 100;
          refs.emblem.style.clipPath = 'inset(' + pct.toFixed(2) + '% 0 0 0)';
        }

        if (pour > 0 && pour < 1) {
          if (drops.length === 0) seedDrops(box);

          /* Pool / meniscus with ripple */
          ctx.save();
          ctx.beginPath();
          var halfW = box.w * 0.44;
          ctx.moveTo(box.cx - halfW, box.bottom + 40 * S);
          for (var x = -halfW; x <= halfW; x += 6) {
            var wob = Math.sin(x * 0.035 + t * 9) * 4.5 * S + Math.sin(x * 0.09 - t * 6) * 2.2 * S;
            ctx.lineTo(box.cx + x, level + wob);
          }
          ctx.lineTo(box.cx + halfW, box.bottom + 40 * S);
          ctx.closePath();
          var lg = ctx.createLinearGradient(0, level, 0, box.bottom + 40 * S);
          lg.addColorStop(0, 'rgba(255,236,200,0.85)');
          lg.addColorStop(0.18, 'rgba(255,178,88,0.42)');
          lg.addColorStop(1, 'rgba(190,90,20,0.05)');
          ctx.fillStyle = lg;
          ctx.shadowColor = 'rgba(255,170,70,0.85)';
          ctx.shadowBlur = 34 * S;
          ctx.fill();
          ctx.shadowBlur = 0;

          /* Bright edge of the meniscus */
          ctx.beginPath();
          for (var x2 = -halfW; x2 <= halfW; x2 += 4) {
            var w2 = Math.sin(x2 * 0.035 + t * 9) * 4.5 * S + Math.sin(x2 * 0.09 - t * 6) * 2.2 * S;
            x2 === -halfW ? ctx.moveTo(box.cx + x2, level + w2) : ctx.lineTo(box.cx + x2, level + w2);
          }
          ctx.strokeStyle = 'rgba(255,246,225,0.95)';
          ctx.lineWidth = 2.4 * S;
          ctx.shadowColor = 'rgba(255,200,110,1)';
          ctx.shadowBlur = 22 * S;
          ctx.stroke();
          ctx.shadowBlur = 0;
          ctx.restore();

          if (Math.random() < 0.5) burst(2, 0.7, box.cx + rand(-halfW, halfW), level);
        }
      }

      /* Rising droplets */
      for (var i = drops.length - 1; i >= 0; i--) {
        var d = drops[i];
        d.age += dt;
        if (d.age > d.life) { drops.splice(i, 1); continue; }
        d.y += d.vy * dt;
        d.vy *= 0.985;
        var a = 1 - d.age / d.life;
        ctx.beginPath();
        ctx.ellipse(d.x, d.y, d.r * a, d.r * a * 1.5, 0, 0, PI2);
        ctx.fillStyle = 'rgba(255,214,150,' + (a * 0.9).toFixed(3) + ')';
        ctx.shadowColor = 'rgba(255,170,80,0.9)';
        ctx.shadowBlur = 10 * S;
        ctx.fill();
        ctx.shadowBlur = 0;
      }

      /* Lock-in: bloom + shockwave + nodes of the neural half */
      if (t >= T.lock && !shock) {
        shock = { r: 0 };
        burst(150, 2.2, cx, box ? box.top + box.h * 0.45 : cy);
        if (box) {
          nodes = [];
          for (var n = 0; n < 16; n++) {
            nodes.push({
              x: box.cx + rand(0.02, 0.30) * box.w,
              y: box.top + rand(0.10, 0.55) * box.h,
              r: rand(1.6, 3.4) * S, ph: Math.random()
            });
          }
        }
      }
      if (shock) {
        shock.r += 15 * S;
        var sa = clamp(1 - shock.r / (Math.max(W, H) * 0.9), 0, 1);
        if (sa > 0) {
          ctx.beginPath();
          ctx.arc(cx, box ? box.top + box.h * 0.45 : cy, shock.r, 0, PI2);
          ctx.strokeStyle = 'rgba(255,190,110,' + (sa * 0.55).toFixed(3) + ')';
          ctx.lineWidth = 3 * S * sa;
          ctx.stroke();
        }
      }
      if (nodes && circFade > -1) {
        nodes.forEach(function (nd) {
          var p = 0.45 + 0.55 * Math.sin(t * 4 + nd.ph * PI2);
          ctx.beginPath();
          ctx.arc(nd.x, nd.y, nd.r * (0.7 + p * 0.5), 0, PI2);
          ctx.fillStyle = 'rgba(255,238,205,' + (0.28 + p * 0.42).toFixed(3) + ')';
          ctx.shadowColor = 'rgba(255,180,90,0.9)';
          ctx.shadowBlur = 14 * S;
          ctx.fill();
          ctx.shadowBlur = 0;
        });
      }

      /* Sparks */
      for (var j = sparks.length - 1; j >= 0; j--) {
        var sp = sparks[j];
        sp.age += dt;
        if (sp.age > sp.life) { sparks.splice(j, 1); continue; }
        sp.x += sp.vx; sp.y += sp.vy;
        sp.vx *= 0.985; sp.vy *= 0.985;
        var sa2 = 1 - sp.age / sp.life;
        ctx.beginPath();
        ctx.arc(sp.x, sp.y, sp.r * sa2, 0, PI2);
        ctx.fillStyle = 'rgba(255,206,140,' + (sa2 * 0.85).toFixed(3) + ')';
        ctx.fill();
      }

      /* Warm halo behind the lockup */
      if (box) {
        var lockT = norm(t, T.lock, T.lock + 0.5);
        var breathe = 0.72 + 0.28 * Math.sin(t * 1.5);
        var hg = ctx.createRadialGradient(box.cx, box.top + box.h * 0.5, 0,
          box.cx, box.top + box.h * 0.5, box.h * 1.5);
        hg.addColorStop(0, 'rgba(255,150,60,' + (0.16 * lockT * breathe).toFixed(3) + ')');
        hg.addColorStop(1, 'rgba(255,120,40,0)');
        ctx.fillStyle = hg;
        ctx.fillRect(0, 0, W, H);
      }

      requestAnimationFrame(frame);
    }

    requestAnimationFrame(frame);
    return function () { alive = false; window.removeEventListener('resize', resize); };
  }

  /* ── Launch ──────────────────────────────────────────────────── */
  function launchEgg() {
    if (document.getElementById('mo-egg-overlay')) return;
    var overlay = buildOverlay();

    var emblem = document.getElementById('mo-emblem');
    var word = document.getElementById('mo-wordmark');
    var tag = document.getElementById('mo-tagline');
    var hint = document.getElementById('mo-hint');

    requestAnimationFrame(function () {
      requestAnimationFrame(function () { overlay.style.opacity = '1'; });
    });

    var stop = runCanvas(document.getElementById('mo-canvas'), { emblem: emblem });

    /* Emblem bloom as it solidifies (the asset already carries its own glow) */
    setTimeout(function () {
      if (!emblem) return;
      emblem.style.transition = 'filter 0.9s ease';
      emblem.style.filter = 'brightness(1.4) saturate(1.1)';
      setTimeout(function () { emblem.style.filter = 'brightness(1)'; }, 620);
    }, T.lock * 1000);

    /* Wordmark: shine sweep left → right */
    setTimeout(function () {
      if (!word) return;
      word.style.opacity = '1';
      var t0 = performance.now();
      (function sweep(now) {
        var k = clamp((now - t0) / 950, 0, 1);
        var e = easeOut(k) * 118;
        var m = 'linear-gradient(90deg,#000 0%,#000 ' + Math.max(0, e - 14).toFixed(1) + '%,' +
                'rgba(0,0,0,0.35) ' + e.toFixed(1) + '%,transparent ' + Math.min(100, e + 6).toFixed(1) + '%)';
        word.style.webkitMaskImage = m;
        word.style.maskImage = m;
        if (k < 1) requestAnimationFrame(sweep);
        else {
          word.style.webkitMaskImage = 'none';
          word.style.maskImage = 'none';
        }
      })(t0);
    }, T.word * 1000);

    setTimeout(function () { if (tag) tag.style.opacity = '1'; }, T.tagline * 1000);
    setTimeout(function () { if (hint) hint.style.opacity = '1'; }, (T.tagline + 1.6) * 1000);

    var closed = false;
    function close() {
      if (closed) return;
      closed = true;
      overlay.style.transition = 'opacity 0.55s ease';
      overlay.style.opacity = '0';
      stop();
      setTimeout(function () { overlay.remove(); }, 580);
    }

    overlay.addEventListener('click', close);
    document.addEventListener('keydown', function onKey(e) {
      if (e.key === 'Escape') { close(); document.removeEventListener('keydown', onKey); }
    });
    setTimeout(close, T.close * 1000);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initLogoTrigger);
  } else {
    initLogoTrigger();
  }
})();
