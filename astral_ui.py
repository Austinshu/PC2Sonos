"""The astral screen: a moving scene behind the dashboard that follows the
music -- an astral being seated above an astral land, between astral planes.

Everything is drawn in the browser on one canvas from the sixteen frequency
bands /api/visuals gives (see visuals.py). Each band drives something you
can see: the bass moves the planes and the being's aura, the middle shapes
the land and the aurora, the top end lights the stars and the halo.

The page is a Jinja template: no doubled curly braces in here."""

ASTRAL = """
<style>
  #astral { position:fixed; left:0; top:0; width:100vw; height:100vh; z-index:-1; display:none; }
  body.astral-on { background:#05030f; }
  body.astral-on #astral { display:block; }
  body.astral-on .card { background:rgba(20,17,34,0.86); border-color:rgba(170,150,255,0.20); }
  body.astral-on .stat-tile { background:rgba(20,17,34,0.6); }
  body.astral-view > *:not(#astral):not(#astralBar):not(#astralHint) { opacity:0; pointer-events:none; }
  body > * { transition:opacity .5s; }
  #astralBar { position:fixed; right:14px; bottom:14px; z-index:60; display:flex; gap:6px; }
  #astralBar button { background:rgba(20,17,34,0.85); color:#d9d2ff; border:1px solid rgba(170,150,255,0.35);
                      border-radius:99px; padding:7px 13px; font-size:12px; cursor:pointer; }
  #astralBar button:hover { filter:brightness(1.25); }
  #astralBar select { background:rgba(20,17,34,0.85); color:#d9d2ff; border:1px solid rgba(170,150,255,0.35);
                      border-radius:99px; padding:6px 10px; font-size:12px; cursor:pointer; margin:0; }
  #astralShow { display:none; }
  body.astral-view #astralBar > *:not(#astralShow) { display:none !important; }
  body.astral-view #astralShow { display:inline-block; font-size:14px; font-weight:600; padding:10px 18px; }
  body.astral-auto #astralShow { opacity:0.45; }
  body.astral-auto #astralShow:hover { opacity:1; }
  body.astral-auto #astralHint { display:none; }
  #astralHint { position:fixed; left:0; right:0; bottom:60px; text-align:center; color:#cfc6ff; font-size:13px;
                z-index:60; display:none; pointer-events:none; text-shadow:0 0 12px #000; }
  body.astral-view #astralHint { display:block; }
</style>
<canvas id="astral" aria-hidden="true"></canvas>
<div id="astralHint">Press Show controls, click anywhere, or press Esc to bring the controls back</div>
<div id="astralBar">
  <button id="astralShow" onclick="astralShowControls()" title="Bring the controls back">Show controls</button>
  <select id="astralHide" onchange="astralHideAfter(this.value); this.blur()" title="Hide the controls by themselves when you haven't touched anything for this long. Move the mouse to bring them back.">
    <option value="0">Hide controls: never</option>
    <option value="15">Hide controls after 15 sec</option>
    <option value="30">Hide controls after 30 sec</option>
    <option value="60">Hide controls after 1 min</option>
    <option value="120">Hide controls after 2 min</option>
    <option value="300">Hide controls after 5 min</option>
  </select>
  <button id="astralView" onclick="astralViewOnly(true)" title="Hide the controls and watch">Watch</button>
  <button id="astralToggle" onclick="astralToggle()" title="The moving scene behind the dashboard">Astral screen: on</button>
</div>
<script>
(function(){
  var cv = document.getElementById('astral'), ctx = cv.getContext('2d');
  var W = 0, H = 0, on = false, timer = null, raf = 0;
  var N = 16, queue = [], target = { level: 0, bands: [] }, bands = [], level = 0;
  var bass = 0, mid = 0, tre = 0, beat = 0, bassAvg = 0.2, lagMs = 300;
  var last = performance.now(), T = 0, scroll = 0, hue = 0, ripples = [], stars = [], isles = [];
  /* It sits behind a dashboard on any computer, so it has to stay cheap: at
     most 30 frames a second, a canvas no wider than MAX_W (the browser
     stretches it), and glows drawn as soft discs. No shadowBlur and no
     backdrop-filter: both are blurs redone every frame, and together they
     kept a laptop's graphics chip and fan busy (issue #9). */
  var FRAME_MS = 1000 / 30, MAX_W = 1280, shade = null;
  var i;
  for (i = 0; i < N; i++) { bands.push(0); target.bands.push(0); }
  for (i = 0; i < 240; i++) stars.push({ a: Math.random() * 6.283, r: Math.random(), tw: Math.random() * 6.283, s: 0.4 + Math.random() });
  for (i = 0; i < 4; i++) isles.push({ x: [0.10, 0.27, 0.74, 0.91][i], y: [0.40, 0.25, 0.30, 0.44][i], s: [1.0, 0.6, 0.7, 0.95][i], p: i * 1.7 });

  function hsla(h, s, l, a) { return 'hsla(' + (h % 360) + ',' + s + '%,' + l + '%,' + a + ')'; }
  function resize() {
    var d = Math.min(1, MAX_W / Math.max(1, window.innerWidth));
    W = cv.width = Math.max(2, Math.floor(window.innerWidth * d));
    H = cv.height = Math.max(2, Math.floor(window.innerHeight * d));
    shade = ctx.createRadialGradient(W / 2, H / 2, Math.min(W, H) * 0.35, W / 2, H / 2, Math.max(W, H) * 0.75);
    shade.addColorStop(0, 'rgba(0,0,0,0)'); shade.addColorStop(1, 'rgba(0,0,0,0.55)');
  }
  function glow(x, y, r, h, a) {
    var g = ctx.createRadialGradient(x, y, 0, x, y, r);
    g.addColorStop(0, hsla(h, 100, 70, a)); g.addColorStop(0.4, hsla(h, 100, 65, a * 0.35)); g.addColorStop(1, hsla(h, 100, 60, 0));
    ctx.fillStyle = g; ctx.fillRect(x - r, y - r, r * 2, r * 2);
  }
  function avg(a, b) { var s = 0; for (var k = a; k < b; k++) s += bands[k]; return s / (b - a); }

  /* ---- the music ---- */
  function poll() {
    if (!on || document.hidden) return;
    fetch('/api/visuals').then(function(r){ return r.json(); }).then(function(f){
      lagMs = f.lag_ms || 300;
      queue.push({ due: performance.now() + Math.min(lagMs, 2500), f: f });
      if (queue.length > 80) queue.shift();
    }).catch(function(){});
  }
  function listen(now, dt) {
    while (queue.length && queue[0].due <= now) target = queue.shift().f;
    var up = Math.min(1, dt * 22), down = Math.min(1, dt * 7);
    for (var k = 0; k < N; k++) {
      var v = target.bands[k] || 0;
      bands[k] += (v - bands[k]) * (v > bands[k] ? up : down);
    }
    level += ((target.level || 0) - level) * Math.min(1, dt * 10);
    bass = avg(0, 4); mid = avg(4, 11); tre = avg(11, 16);
    bassAvg += (bass - bassAvg) * Math.min(1, dt * 1.2);
    if (bass > bassAvg * 1.18 + 0.04 && beat < 0.35) { beat = 1; ripples.push({ r: 0 }); if (ripples.length > 6) ripples.shift(); }
    beat = Math.max(0, beat - dt * 3.2);
  }

  /* ---- the scene ---- */
  function sky(y0) {
    var g = ctx.createLinearGradient(0, 0, 0, H);
    g.addColorStop(0, hsla(248 + hue, 65, 3 + bass * 4, 1));
    g.addColorStop(0.45, hsla(262 + hue, 60, 9 + level * 7, 1));
    g.addColorStop(y0 / H, hsla(292 + hue, 70, 20 + bass * 14 + beat * 5, 1));
    g.addColorStop(Math.min(1, y0 / H + 0.01), hsla(258 + hue, 60, 5, 1));
    g.addColorStop(1, hsla(250 + hue, 60, 2, 1));
    ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
  }
  function starfield(cx, cy, dt) {
    var R = Math.sqrt(W * W + H * H) / 2, sp = 0.012 + level * 0.10 + beat * 0.05;
    for (var k = 0; k < stars.length; k++) {
      var s = stars[k];
      s.r += dt * sp * (0.3 + s.r); if (s.r > 1) { s.r = 0.02; s.a = Math.random() * 6.283; }
      var x = cx + Math.cos(s.a) * s.r * R, y = cy + Math.sin(s.a) * s.r * R * 0.8;
      var tw = 0.45 + 0.55 * Math.sin(T * 2.2 + s.tw) * (0.3 + tre);
      ctx.fillStyle = hsla(210 + (k % 5) * 30, 80, 85, Math.max(0.05, Math.min(1, s.r * 1.4 * (0.5 + tw))));
      var z = s.s * (0.6 + s.r * 1.8) * (W / 1400 + 0.6);
      ctx.fillRect(x, y, z, z);
    }
  }
  function aurora() {
    ctx.globalCompositeOperation = 'lighter';
    for (var k = 0; k < 3; k++) {
      ctx.beginPath();
      for (var x = -20; x <= W + 20; x += W / 48) {
        var y = H * (0.14 + k * 0.09) + Math.sin(x * 0.0035 + T * (0.25 + k * 0.1) + k * 2) * H * (0.03 + mid * 0.07)
              + Math.sin(x * 0.011 - T * 0.4 + k) * H * 0.012;
        if (x < 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.lineWidth = H * (0.05 + mid * 0.09);
      ctx.strokeStyle = hsla(150 + k * 55 + hue * 2, 85, 60, 0.035 + mid * 0.09);
      ctx.stroke();
    }
    ctx.globalCompositeOperation = 'source-over';
  }
  function planes(cx, y0, dt) {
    /* the ground plane rushing toward you, and its faint twin overhead */
    scroll = (scroll + dt * (0.18 + bass * 1.6 + beat * 0.6)) % 1;
    ctx.lineWidth = Math.max(1, W / 1100);
    var a = 0.14 + bass * 0.34 + beat * 0.12;
    for (var half = 0; half < 2; half++) {
      var depth = half ? -y0 * 0.85 : (H - y0), fade = half ? 0.28 : 1;
      ctx.strokeStyle = hsla((half ? 195 : 285) + hue, 95, 68, a * fade);
      ctx.beginPath();
      for (var v = -14; v <= 14; v++) { ctx.moveTo(cx + v * W * 0.012, y0); ctx.lineTo(cx + v * W * 0.2, y0 + depth); }
      ctx.stroke();
      for (var j = 0; j < 12; j++) {
        var p = ((j + scroll) % 12) / 12, y = y0 + depth * p * p;
        ctx.strokeStyle = hsla((half ? 195 : 285) + hue, 95, 68, a * fade * p);
        ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
      }
    }
    /* each beat sends a ring out across the ground */
    for (var q = 0; q < ripples.length; q++) {
      var rp = ripples[q]; rp.r += dt * 0.55;
      if (rp.r < 1) {
        ctx.strokeStyle = hsla(185 + hue, 95, 75, (1 - rp.r) * 0.55);
        ctx.lineWidth = 2 + (1 - rp.r) * 3;
        ctx.beginPath(); ctx.ellipse(cx, y0 + (H - y0) * 0.30, W * 0.62 * rp.r, (H - y0) * 0.50 * rp.r, 0, 0, 6.283); ctx.stroke();
      }
    }
  }
  function land(cx, y0) {
    /* two ridges on the horizon; the music lifts the near one band by band */
    for (var layer = 0; layer < 2; layer++) {
      ctx.beginPath(); ctx.moveTo(0, y0 + 2);
      for (var x = 0; x <= W; x += W / 110) {
        var d = Math.min(1, Math.abs(x - cx) / (W / 2)), b = bands[Math.min(N - 1, Math.floor(d * N))];
        var n = Math.sin(x * 0.006 + layer * 9) * 0.5 + Math.sin(x * 0.017 + layer * 4) * 0.3 + Math.sin(x * 0.041 + layer) * 0.2;
        var h = H * ((layer ? 0.035 : 0.06) + (n + 1) * (layer ? 0.02 : 0.035) + (layer ? b * 0.10 : b * 0.03));
        h *= 0.25 + 0.75 * Math.min(1, d * 2.6);       /* a valley where the being sits */
        ctx.lineTo(x, y0 - h);
      }
      ctx.lineTo(W, y0 + 2); ctx.closePath();
      ctx.fillStyle = layer ? hsla(262 + hue, 55, 6, 1) : hsla(275 + hue, 50, 13, 1);
      ctx.fill();
      ctx.strokeStyle = hsla(305 + hue, 95, 74, layer ? 0.35 + level * 0.5 : 0.18);
      ctx.lineWidth = layer ? 1.6 : 1; ctx.stroke();
    }
  }
  function islands() {
    for (var k = 0; k < isles.length; k++) {
      var s = isles[k], b = bands[(k * 4 + 2) % N], w = W * 0.055 * s.s;
      var x = W * s.x, y = H * s.y + Math.sin(T * 0.6 + s.p) * H * 0.012 - b * H * 0.03;
      ctx.beginPath();
      ctx.moveTo(x - w, y); ctx.quadraticCurveTo(x, y - w * 0.28, x + w, y);
      ctx.quadraticCurveTo(x + w * 0.45, y + w * 0.5, x + w * 0.1, y + w * 1.25);
      ctx.quadraticCurveTo(x - w * 0.4, y + w * 0.55, x - w, y); ctx.closePath();
      ctx.fillStyle = hsla(268 + hue, 50, 9, 0.96); ctx.fill();
      ctx.strokeStyle = hsla(190 + hue, 90, 72, 0.25 + b * 0.6); ctx.lineWidth = 1.3; ctx.stroke();
      /* a crystal on top, lit by its own band */
      ctx.globalCompositeOperation = 'lighter';
      glow(x, y - w * 0.4, w * (0.45 + b * 0.8), 175 + k * 40 + hue, 0.15 + b * 0.45);
      ctx.fillStyle = hsla(175 + k * 40 + hue, 95, 70, 0.35 + b * 0.65);
      ctx.beginPath(); ctx.moveTo(x, y - w * 0.22 - w * (0.35 + b * 0.5)); ctx.lineTo(x + w * 0.12, y - w * 0.2); ctx.lineTo(x - w * 0.12, y - w * 0.2); ctx.closePath(); ctx.fill();
      ctx.globalCompositeOperation = 'source-over';
    }
  }
  function being(cx, y0) {
    var s = Math.min(H * 0.30, W * 0.26), by = y0 - H * 0.012, hy = by - s * 0.55;
    var breathe = 1 + Math.sin(T * 0.9) * 0.012 + beat * 0.03, k, a;
    ctx.globalCompositeOperation = 'lighter';
    /* its aura: one ray per band, twice round */
    for (k = 0; k < 64; k++) {
      var bi = k % 32; if (bi > 15) bi = 31 - bi;
      var b = bands[bi]; a = k / 64 * 6.283 - 1.5708 + Math.sin(T * 0.15) * 0.2;
      var r0 = s * 0.50 * breathe, r1 = r0 + s * (0.06 + b * 0.85);
      ctx.strokeStyle = hsla(200 + bi * 9 + hue * 2, 95, 70, 0.07 + b * 0.38);
      ctx.lineWidth = 1 + b * 2.5;
      ctx.beginPath(); ctx.moveTo(cx + Math.cos(a) * r0, hy + Math.sin(a) * r0); ctx.lineTo(cx + Math.cos(a) * r1, hy + Math.sin(a) * r1); ctx.stroke();
    }
    var g = ctx.createRadialGradient(cx, hy, 0, cx, hy, s * (1.1 + level * 0.5 + beat * 0.25));
    g.addColorStop(0, hsla(265 + hue, 90, 72, 0.30 + level * 0.25));
    g.addColorStop(0.5, hsla(215 + hue, 90, 55, 0.10 + bass * 0.12));
    g.addColorStop(1, hsla(215, 90, 50, 0));
    ctx.fillStyle = g; ctx.fillRect(cx - s * 2, hy - s * 2, s * 4, s * 4);
    /* the planes it sits between: tilted rings, opened by the beat */
    for (k = 0; k < 3; k++) {
      ctx.strokeStyle = hsla(185 + k * 45 + hue, 90, 72, 0.16 + bass * 0.22);
      ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.ellipse(cx, hy + s * (k - 1) * 0.30, s * (0.80 + k * 0.16 + beat * 0.10), s * (0.10 + k * 0.03), Math.sin(T * 0.2 + k) * 0.10, 0, 6.283); ctx.stroke();
    }
    /* the figure, seated: light, not flesh */
    glow(cx, by - s * 0.34, s * (0.55 + level * 0.15 + beat * 0.08), 265 + hue, 0.35 + level * 0.3);
    glow(cx, by - s * 0.71, s * (0.24 + level * 0.08 + beat * 0.05), 255 + hue, 0.35 + level * 0.3);
    var body = ctx.createLinearGradient(0, by - s * 0.85, 0, by);
    body.addColorStop(0, hsla(205 + hue, 100, 92, 0.95));
    body.addColorStop(0.55, hsla(255 + hue, 95, 76, 0.75));
    body.addColorStop(1, hsla(295 + hue, 95, 62, 0.45));
    ctx.fillStyle = body; ctx.strokeStyle = body; ctx.lineCap = 'round';
    ctx.beginPath(); ctx.ellipse(cx, by - s * 0.07, s * 0.40, s * 0.085, 0, 0, 6.283); ctx.fill();          /* crossed legs */
    ctx.beginPath();                                                                                         /* torso */
    ctx.moveTo(cx - s * 0.15, by - s * 0.10);
    ctx.quadraticCurveTo(cx - s * 0.24 * breathe, by - s * 0.36, cx - s * 0.19, by - s * 0.54);
    ctx.quadraticCurveTo(cx, by - s * 0.60, cx + s * 0.19, by - s * 0.54);
    ctx.quadraticCurveTo(cx + s * 0.24 * breathe, by - s * 0.36, cx + s * 0.15, by - s * 0.10);
    ctx.closePath(); ctx.fill();
    ctx.lineWidth = s * 0.055;                                                                               /* arms to the knees */
    for (k = -1; k <= 1; k += 2) {
      ctx.beginPath(); ctx.moveTo(cx + k * s * 0.19, by - s * 0.52);
      ctx.quadraticCurveTo(cx + k * s * 0.37, by - s * 0.30, cx + k * s * 0.29, by - s * 0.11); ctx.stroke();
    }
    ctx.beginPath(); ctx.arc(cx, by - s * 0.71, s * 0.105, 0, 6.283); ctx.fill();                            /* head */
    /* headphones: a band over the head and two cups that thump with the bass */
    var hx = cx, hd = by - s * 0.71, thump = 1 + bass * 0.10 + beat * 0.16;
    ctx.globalCompositeOperation = 'source-over';
    ctx.lineCap = 'round';
    ctx.strokeStyle = hsla(255 + hue, 45, 10, 0.96); ctx.lineWidth = s * 0.034;
    ctx.beginPath(); ctx.arc(hx, hd, s * 0.128, 3.1416 * 1.06, 3.1416 * 1.94); ctx.stroke();
    ctx.strokeStyle = hsla(185 + hue, 95, 72, 0.55 + bass * 0.45); ctx.lineWidth = s * 0.007;
    ctx.beginPath(); ctx.arc(hx, hd, s * 0.146, 3.1416 * 1.08, 3.1416 * 1.92); ctx.stroke();
    for (k = -1; k <= 1; k += 2) {
      var ex = hx + k * s * 0.124, ey = hd + s * 0.012;
      glow(ex, ey, s * (0.09 + bass * 0.06 + beat * 0.04), 185 + hue, 0.25 + bass * 0.5);
      ctx.fillStyle = hsla(255 + hue, 45, 9, 0.97);
      ctx.strokeStyle = hsla(185 + hue, 95, 72, 0.7 + bass * 0.3); ctx.lineWidth = s * 0.008;
      ctx.beginPath(); ctx.ellipse(ex, ey, s * 0.036 * thump, s * 0.058 * thump, 0, 0, 6.283); ctx.fill(); ctx.stroke();
      /* the speaker inside each cup */
      ctx.fillStyle = hsla(185 + hue, 95, 70, 0.35 + bass * 0.65);
      ctx.beginPath(); ctx.ellipse(ex, ey, s * 0.014 * thump, s * 0.026 * thump, 0, 0, 6.283); ctx.fill();
      /* and the sound coming off it */
      for (var w = 1; w <= 2; w++) {
        ctx.strokeStyle = hsla(185 + hue, 95, 75, Math.max(0, (bass * 0.9 + beat * 0.5) - w * 0.18));
        ctx.lineWidth = s * 0.006;
        ctx.beginPath(); ctx.arc(ex + k * s * 0.01, ey, s * (0.05 + w * 0.035) * thump, k > 0 ? -0.7 : 3.1416 - 0.7, k > 0 ? 0.7 : 3.1416 + 0.7); ctx.stroke();
      }
    }
    ctx.globalCompositeOperation = 'lighter';
    /* halo and third eye: the top end of the music */
    ctx.strokeStyle = hsla(48, 100, 80, 0.45 + tre * 0.55); ctx.lineWidth = 1.5 + tre * 3;
    ctx.beginPath(); ctx.arc(cx, by - s * 0.71, s * (0.215 + beat * 0.03), 0, 6.283); ctx.stroke();
    ctx.fillStyle = hsla(190, 100, 92, 0.7 + beat * 0.3);
    ctx.beginPath(); ctx.arc(cx, by - s * 0.735, s * 0.012 * (1 + beat * 2.2 + tre), 0, 6.283); ctx.fill();
    /* seven lights up the spine, low notes at the base */
    for (k = 0; k < 7; k++) {
      var cb = bands[Math.min(N - 1, k * 2 + 1)];
      glow(cx, by - s * (0.13 + k * 0.105), s * (0.03 + cb * 0.05), k * 45, 0.2 + cb * 0.5);
      ctx.fillStyle = hsla(k * 45, 100, 62, 0.45 + cb * 0.55);
      ctx.beginPath(); ctx.arc(cx, by - s * (0.13 + k * 0.105), s * 0.016 * (0.7 + cb * 1.7), 0, 6.283); ctx.fill();
    }
    ctx.globalCompositeOperation = 'source-over';
  }
  function vignette() { ctx.fillStyle = shade; ctx.fillRect(0, 0, W, H); }
  function frame(now) {
    if (!on) return;
    raf = requestAnimationFrame(frame);
    if (now - last < FRAME_MS - 4) return;      /* a faster screen: skip this one */
    var dt = Math.min(0.1, (now - last) / 1000); last = now; T += dt;
    listen(now, dt);
    hue = (hue + dt * (1.5 + level * 6)) % 360;
    var cx = W / 2, y0 = H * 0.66;
    sky(y0); starfield(cx, y0 - H * 0.2, dt); aurora(); planes(cx, y0, dt); land(cx, y0); islands(); being(cx, y0); vignette();
  }

  /* ---- on, off, watch ---- */
  function label() {
    document.getElementById('astralToggle').textContent = 'Astral screen: ' + (on ? 'on' : 'off');
    document.getElementById('astralView').style.display = on ? '' : 'none';
    document.getElementById('astralHide').style.display = on ? '' : 'none';
  }
  /* ---- hiding the controls by themselves ---- */
  var hideAfter = 0, idleTimer = null, movedAt = 0;
  function wake() {
    if (document.body.classList.contains('astral-auto')) document.body.classList.remove('astral-auto', 'astral-view');
    clearTimeout(idleTimer);
    if (on && hideAfter > 0) idleTimer = setTimeout(function(){
      /* not while something is open that needs an answer, or being typed in */
      var busy = document.querySelector('.modal-overlay.show') || (document.activeElement && /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName));
      if (busy || !on) { wake(); return; }
      document.body.classList.add('astral-view', 'astral-auto');
    }, hideAfter * 1000);
  }
  window.astralHideAfter = function(seconds) {
    hideAfter = Math.max(0, parseInt(seconds, 10) || 0);
    fetch('/api/extras', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ astral_hide_after_s: hideAfter }) });
    wake();
  };
  ['mousemove', 'mousedown', 'keydown', 'wheel', 'touchstart'].forEach(function(name){
    document.addEventListener(name, function(e){
      /* a mouse that merely sits there reports tiny moves: ignore those */
      if (name === 'mousemove') { var n = Date.now(); if (!e.movementX && !e.movementY) return; if (n - movedAt < 150) return; movedAt = n; }
      wake();
    }, { passive: true });
  });
  function start() {
    if (on) return;
    on = true; document.body.classList.add('astral-on'); resize(); last = performance.now();
    timer = setInterval(poll, 66); raf = requestAnimationFrame(frame); label();
  }
  function stop() {
    on = false; document.body.classList.remove('astral-on', 'astral-view');
    document.body.classList.remove('astral-auto'); clearTimeout(idleTimer);
    clearInterval(timer); cancelAnimationFrame(raf); queue = []; label();
  }
  window.astralToggle = function() {
    if (on) stop(); else start();
    fetch('/api/extras', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ astral_screen: on }) });
  };
  window.astralShowControls = function() { document.body.classList.remove('astral-view', 'astral-auto'); wake(); };
  window.astralViewOnly = function(yes) { document.body.classList.toggle('astral-view', !!yes && on); };
  document.addEventListener('keydown', function(e){ if (e.key === 'Escape') astralViewOnly(false); });
  document.addEventListener('click', function(e){
    if (document.body.classList.contains('astral-view') && !e.target.closest('#astralBar')) astralViewOnly(false);
  });
  window.addEventListener('resize', function(){ if (on) resize(); });
  document.addEventListener('visibilitychange', function(){ if (on && !document.hidden) last = performance.now(); });
  label();
  fetch('/api/extras').then(function(r){ return r.json(); }).then(function(s){
    var calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    hideAfter = s.astral_hide_after_s || 0;
    document.getElementById('astralHide').value = String(hideAfter);
    if (document.getElementById('astralHide').value !== String(hideAfter)) document.getElementById('astralHide').value = '0';
    if (s.astral_screen && !calm) start();
    wake();
  }).catch(function(){});
})();
</script>
"""
