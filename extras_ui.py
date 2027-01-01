"""The dashboard pieces for the 1.6 features (see extras.py for their API).

webapp.py's page has <!--X16:name--> markers where each piece goes;
inject() fills them in. The page is rendered as a Jinja template, so
nothing in here may contain a doubled curly brace."""

_ICON_CHECK = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
               'stroke-linecap="round" stroke-linejoin="round"><path d="M9 12l2 2 4-4"/>'
               '<circle cx="12" cy="12" r="9"/></svg>')
_ICON_STAR = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
              'stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="7" height="7" rx="1.5"/>'
              '<rect x="14" y="4" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/>'
              '<rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>')
_ICON_APPS = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
              'stroke-linecap="round" stroke-linejoin="round"><path d="M4 6h16M4 12h10M4 18h13"/></svg>')
_ICON_KEYS = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
              'stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="6" width="20" height="12" rx="2"/>'
              '<path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10"/></svg>')

STYLE = """
<style>
  .x-pill { font-size:11px; padding:3px 9px; border-radius:99px; font-weight:600; }
  .x-pill.ok { background:#0f3d1f; color:#4caf50; }
  .x-pill.warn { background:#3a2a10; color:#f0b050; }
  .x-pill.bad { background:#3d1414; color:#f07070; }
  .x-check { display:flex; gap:10px; align-items:flex-start; padding:8px 0; border-top:1px solid #262626; }
  .x-check:first-child { border-top:0; }
  .x-dot { width:9px; height:9px; border-radius:50%; margin-top:5px; flex-shrink:0; }
  .x-dot.ok { background:#1db954; } .x-dot.warn { background:#f0b050; } .x-dot.bad { background:#f07070; }
  .x-check-title { font-size:13px; color:#eee; }
  .x-check-detail { font-size:12px; color:#999; line-height:1.5; margin-top:2px; }
  .x-row { display:flex; align-items:center; gap:10px; padding:7px 0; font-size:13px; color:#ddd; }
  .x-row .x-grow { flex:1; min-width:0; }
  .x-row small { display:block; color:#888; font-size:11px; line-height:1.4; }
  .x-preset { display:flex; align-items:center; gap:8px; padding:6px 0; border-top:1px solid #262626; }
  .x-preset:first-child { border-top:0; }
  .x-preset .x-grow { flex:1; min-width:0; font-size:13px; }
  .x-preset small { color:#888; font-size:11px; display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .x-key { width:118px; padding:5px 7px; background:#111; color:#eee; border:1px solid #333; border-radius:6px; font-size:12px; }
  .x-note { font-size:12px; color:#888; margin-top:8px; min-height:16px; }
  #cutoutBanner { display:none; background:#3a2a10; border:2px solid #f0b050; }
  #cutoutBanner .x-big { font-size:18px; font-weight:700; color:#ffd58a; margin-bottom:6px; }
  #cutoutBanner p { font-size:14px; color:#eadfc8; line-height:1.5; margin:0 0 12px 0; }
  #cutoutBanner button.x-main { font-size:16px; font-weight:700; padding:12px 18px; background:#f0b050; color:#2a1c00; border:0; border-radius:10px; cursor:pointer; }
  #muteBtn.muted { background:#f0b050; color:#2a1c00; }
  .x-welcome { max-width:520px !important; }
  .x-welcome h3 { font-size:20px !important; }
  .x-welcome ul { margin:0 0 16px 0; padding:0; list-style:none; max-height:46vh; overflow-y:auto; }
  .x-welcome li { font-size:13px; color:#ccc; line-height:1.5; padding:7px 0; border-top:1px solid #262626; }
  .x-welcome li:first-child { border-top:0; }
  .x-welcome li b { color:#eee; display:block; }
  .x-steps { display:flex; gap:6px; margin-bottom:14px; }
  .x-steps span { flex:1; height:4px; border-radius:4px; background:#333; }
  .x-steps span.on { background:#1db954; }
  .x-wiz-speaker { display:flex; align-items:center; gap:10px; padding:8px 0; font-size:14px; }
</style>
"""

TAKEBACK = """
  <div style="display:flex; justify-content:center; margin-top:10px;">
    <button id="muteBtn" class="btn-ghost" onclick="xToggleMute()" style="padding:7px 16px; font-size:13px;">Mute Sonos</button>
  </div>
"""

TOP = """
<div class="card" id="cutoutBanner" style="margin-bottom:14px;">
  <div class="x-big">&#9888; <span id="cutoutWho">A speaker</span> keeps cutting out</div>
  <p>Its Wi-Fi connection can't keep up with uncompressed sound. <b>Low bandwidth</b> sends a sixth
  of the data, which fixes this for most speakers. Sonos will play about two seconds later than your
  PC, so if you also listen on PC speakers they won't line up exactly.</p>
  <button class="x-main" onclick="xSwitchLowBandwidth()">Switch to Low bandwidth</button>
  <button class="btn-ghost" onclick="xHideCutout()" style="margin-left:10px; padding:10px 14px;">Not now</button>
</div>

<div class="card" id="healthCard" style="margin-bottom:14px;">
  <div class="card-header" style="margin-bottom:0;">
    <span class="card-icon">""" + _ICON_CHECK + """</span>
    <span class="card-title">Check my setup</span>
    <span class="x-pill ok" id="healthPill" style="margin-left:6px;">Checking...</span>
    <button onclick="xRunHealth(true)" id="healthBtn" class="btn-ghost" style="margin-left:auto;">Check now</button>
  </div>
  <div id="healthList" style="display:none; margin-top:10px;"></div>
  <div class="x-note" id="healthNote" style="display:none;"></div>
</div>
"""

ROW = """
<div class="grid">
<div class="grid-col">
<div class="card">
  <div class="card-header">
    <span class="card-icon">""" + _ICON_STAR + """</span>
    <span class="card-title">Presets</span>
  </div>
  <div class="card-desc" style="margin-bottom:8px;">A preset remembers which speakers are on and how loud. Set
  your speakers how you like them, name it, and switch back to it with one click.</div>
  <div id="presetList"></div>
  <div style="display:flex; gap:8px; margin-top:10px; flex-wrap:wrap;">
    <input type="text" id="presetName" placeholder="Name, e.g. Whole house" maxlength="40" style="flex:1; min-width:140px;">
    <input type="text" id="presetKey" class="x-key" placeholder="shortcut (optional)" title="For example ctrl+alt+1. Works when keyboard shortcuts are switched on.">
    <button onclick="xSavePreset()">Save current</button>
  </div>
  <div class="x-note" id="presetNote"></div>
</div>
</div>
<div class="grid-col">
<div class="card" id="sourcesCard">
  <div class="card-header">
    <span class="card-icon">""" + _ICON_APPS + """</span>
    <span class="card-title">What plays on Sonos</span>
    <button onclick="xLoadSources()" class="btn-ghost" style="margin-left:auto;">Refresh</button>
  </div>
  <label class="x-row" style="cursor:pointer;">
    <input type="radio" name="xSource" id="xSourceAll" onchange="xApplySources()">
    <span class="x-grow">Everything on this PC</span>
  </label>
  <label class="x-row" style="cursor:pointer;">
    <input type="radio" name="xSource" id="xSourceApps" onchange="xApplySources()">
    <span class="x-grow">Only the apps I pick<small>Everything else stays off Sonos. Play something in an app to make it appear here.</small></span>
  </label>
  <div id="xSourceList" style="margin:2px 0 0 26px; max-height:150px; overflow-y:auto;"></div>
  <div class="x-note" id="xSourceNote"></div>
</div>
</div>
</div>
"""

_ICON_SYNC = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
              'stroke-linecap="round" stroke-linejoin="round"><path d="M4 12h4l2-6 4 12 2-6h4"/></svg>')

COL = """
<div class="card" id="syncCard">
  <div class="card-header">
    <span class="card-icon">""" + _ICON_SYNC + """</span>
    <span class="card-title">Sync with PC speakers</span>
    <span class="x-pill ok" id="syncPill" style="margin-left:auto;">Automatic</span>
  </div>
  <div class="card-desc" style="margin-bottom:8px;">Sonos plays a moment after your PC, so PC2Sonos holds your PC
  speakers back to match. Hear an echo? Press the button for whichever you hear <b>first</b>, until it's gone.</div>
  <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
    <button onclick="xNudgeDelay(20)" title="Holds the PC speakers back 20 ms more">I hear PC speakers first</button>
    <button onclick="xNudgeDelay(-20)" title="Holds the PC speakers back 20 ms less">I hear Sonos first</button>
    <span style="margin-left:auto; display:flex; align-items:center; gap:6px; font-size:13px; color:#ccc;">
      PC speaker delay <input type="number" id="syncMs" min="0" max="5000" step="10" style="width:78px;" onchange="xSetDelay(this.value)"> ms
    </span>
  </div>
  <div style="margin-top:12px; padding-top:12px; border-top:1px solid #262626;">
    <div style="font-size:13px; color:#ddd; margin-bottom:8px;">Or let PC2Sonos set it for you</div>
    <button onclick="xMeasureSync()" id="syncMeasureBtn">Measure with microphone</button>
    <div style="font-size:12px; color:#888; line-height:1.5; margin-top:8px;">Play some music first. For about 20 seconds
    it listens through your microphone, to your PC speakers and then to Sonos (each goes quiet for a moment), and
    sets the delay. Nothing is saved. Keep the microphone near where you sit.</div>
    <div class="x-note" id="syncMeasureNote" style="color:#ffd58a;"></div>
  </div>
  <div class="x-row" style="margin-top:6px;">
    <span class="x-grow">Automatic<small id="syncAutoNote">Uses the usual delay for your streaming quality.</small></span>
    <label class="switch"><input type="checkbox" id="syncAuto" onchange="xSetDelayAuto(this.checked)"><span class="switch-track"></span></label>
  </div>
</div>
<div class="card" id="shortcutsCard">
  <div class="card-header">
    <span class="card-icon">""" + _ICON_KEYS + """</span>
    <span class="card-title">Shortcuts &amp; automation</span>
  </div>
  <div class="x-row">
    <span class="x-grow">Quiet for calls<small id="callNote">Mutes Sonos while Teams, Zoom, Discord or a browser meeting is using your microphone. PC2Sonos never listens itself.</small></span>
    <label class="switch"><input type="checkbox" id="xCalls" onchange="xSet('pause_on_calls', this.checked)"><span class="switch-track"></span></label>
  </div>
  <div class="x-row">
    <span class="x-grow">Volume keys control Sonos<small>Your keyboard's volume and mute keys change the Sonos volume instead of Windows'.</small></span>
    <label class="switch"><input type="checkbox" id="xMediaKeys" onchange="xSet('media_volume_keys', this.checked)"><span class="switch-track"></span></label>
  </div>
  <div class="x-row">
    <span class="x-grow">Keyboard shortcuts<small>Work from any program.</small></span>
    <label class="switch"><input type="checkbox" id="xHotkeys" onchange="xSet('hotkeys_enabled', this.checked)"><span class="switch-track"></span></label>
  </div>
  <div id="xHotkeyFields" style="display:none; margin-left:2px;">
    <div class="x-row"><span class="x-grow">Mute / unmute Sonos</span><input type="text" class="x-key" id="hk_mute"></div>
    <div class="x-row"><span class="x-grow">Play PC audio on Sonos</span><input type="text" class="x-key" id="hk_take_over"></div>
    <div class="x-row"><span class="x-grow">Sonos volume up</span><input type="text" class="x-key" id="hk_volume_up"></div>
    <div class="x-row"><span class="x-grow">Sonos volume down</span><input type="text" class="x-key" id="hk_volume_down"></div>
    <button onclick="xSaveHotkeys()" class="btn-ghost">Save shortcuts</button>
  </div>
  <div class="x-row">
    <span class="x-grow">Open in its own window<small>Instead of a tab in your browser.</small></span>
    <label class="switch"><input type="checkbox" id="xAppWindow" onchange="xSet('open_in_app_window', this.checked)"><span class="switch-track"></span></label>
  </div>
  <div class="x-note" id="shortcutNote"></div>
</div>
"""

END = """
<div class="modal-overlay" id="welcomeModal">
  <div class="modal-box x-welcome">
    <h3>Welcome to PC2Sonos <span id="welcomeVersion"></span></h3>
    <p style="margin-bottom:10px;">Here's what's new.</p>
    <ul id="welcomeList"></ul>
    <div class="modal-actions">
      <button class="btn-cancel" onclick="xWelcomeSound()">Play the welcome sound again</button>
      <button onclick="xCloseWelcome()">Got it</button>
    </div>
  </div>
</div>

<div class="modal-overlay" id="wizardModal">
  <div class="modal-box x-welcome">
    <div class="x-steps"><span id="wizDot1" class="on"></span><span id="wizDot2"></span><span id="wizDot3"></span></div>
    <div id="wizStep1">
      <h3>Welcome to PC2Sonos</h3>
      <p>Let's get your PC playing on Sonos. First, pick the speakers you want.</p>
      <div id="wizSpeakers" style="margin-bottom:14px;"></div>
      <div class="modal-actions">
        <button class="btn-cancel" onclick="xWizRescan()">Search again</button>
        <button onclick="xWizGo(2)" id="wizNext1">Next</button>
      </div>
    </div>
    <div id="wizStep2" style="display:none;">
      <h3>Let's hear it</h3>
      <p>Press the button and listen for a short chime from your Sonos.</p>
      <button onclick="xWizTest()" style="width:100%; padding:14px; font-size:16px; font-weight:700; margin-bottom:12px;">Play test sound</button>
      <div class="x-note" id="wizTestNote" style="margin-bottom:12px;"></div>
      <div class="modal-actions">
        <button class="btn-cancel" onclick="xWizNoSound()">I didn't hear it</button>
        <button onclick="xWizGo(3)">I heard it</button>
      </div>
    </div>
    <div id="wizStep3" style="display:none;">
      <h3>You're set</h3>
      <ul>
        <li><b>Just play something.</b>Anything your PC plays now comes out of the speakers you picked.</li>
        <li><b>It lives in the tray.</b>PC2Sonos starts with Windows. Right-click its green icon by the clock for speakers and volume.</li>
        <li><b>Speaker went to the TV?</b>The big green button takes it back.</li>
        <li><b>Something off?</b>"Check my setup" at the top finds and fixes most problems.</li>
      </ul>
      <div class="modal-actions"><button onclick="xWizFinish()">Done</button></div>
    </div>
  </div>
</div>

<script>
async function xPost(url, body){
  const res = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body || {})});
  return res.json();
}
function xEl(id){ return document.getElementById(id); }
function xText(tag, cls, text){ const e = document.createElement(tag); if (cls) e.className = cls; e.textContent = text; return e; }

/* ---- check my setup ---- */
let xHealthOpen = false;
async function xRunHealth(deep){
  const pill = xEl('healthPill'), btn = xEl('healthBtn');
  if (deep) { btn.disabled = true; btn.textContent = 'Checking...'; xHealthOpen = true; }
  try {
    const d = await (await fetch('/api/health?deep=' + (deep ? '1' : '0'))).json();
    pill.className = 'x-pill ' + d.status;
    pill.textContent = d.status === 'ok' ? 'All good'
      : (d.bad + d.warn) + (d.bad + d.warn === 1 ? ' thing' : ' things') + ' to look at';
    if (d.status !== 'ok') xHealthOpen = true;
    const list = xEl('healthList');
    list.style.display = xHealthOpen ? 'block' : 'none';
    list.innerHTML = '';
    d.items.forEach(i => {
      if (!deep && i.status === 'ok') return;   // the quick look only lists problems
      const row = xText('div', 'x-check', '');
      row.appendChild(xText('span', 'x-dot ' + i.status, ''));
      const body = xText('div', 'x-grow', '');
      body.style.flex = '1';
      body.appendChild(xText('div', 'x-check-title', i.title));
      if (i.detail) body.appendChild(xText('div', 'x-check-detail', i.detail));
      row.appendChild(body);
      if (i.fix) {
        const b = xText('button', '', i.fix_label || 'Fix');
        b.onclick = () => xFix(i.fix, b);
        row.appendChild(b);
      }
      list.appendChild(row);
    });
  } catch (e) {}
  if (deep) { btn.disabled = false; btn.textContent = 'Check again'; }
}
async function xFix(fix, button){
  button.disabled = true;
  const d = await xPost('/api/health/fix', {fix});
  const note = xEl('healthNote');
  note.style.display = 'block';
  note.textContent = d.message || (d.ok ? 'Done.' : 'That didn\\'t work.');
  setTimeout(() => xRunHealth(true), 2500);
}

/* ---- cutting out ---- */
let xCutoutHiddenUntil = 0;
function xHideCutout(){ xCutoutHiddenUntil = Date.now() + 30 * 60 * 1000; xEl('cutoutBanner').style.display = 'none'; }
async function xSwitchLowBandwidth(){
  await xPost('/api/health/fix', {fix: 'low_bandwidth'});
  xEl('cutoutBanner').style.display = 'none';
  if (typeof loadStreamQuality === 'function') loadStreamQuality();
}

/* ---- settings, mute, calls ---- */
let xState = null;
async function xLoadState(first){
  try {
    const s = await (await fetch('/api/extras')).json();
    // The app was updated under this open page: load the new one, or the
    // "update available / installing" card stays up for good.
    if (xState && s.version !== xState.version) { location.reload(); return; }
    xState = s;
    const mute = xEl('muteBtn');
    mute.textContent = s.muted ? 'Sonos is muted - click to unmute' : 'Mute Sonos';
    mute.className = s.muted ? 'muted' : 'btn-ghost';
    if (document.activeElement !== xEl('syncMs')) xEl('syncMs').value = s.delay_ms;
    xEl('syncAuto').checked = s.delay_auto;
    xEl('syncPill').textContent = s.delay_auto ? 'Automatic' : 'Set by you';
    xEl('syncPill').className = 'x-pill ' + (s.delay_auto ? 'ok' : 'warn');
    xEl('syncAutoNote').textContent = s.delay_auto
      ? 'Using the usual delay for your streaming quality (' + s.delay_auto_ms + ' ms).'
      : 'Off: using your own setting. Switch on to go back to the usual delay (' + s.delay_auto_ms + ' ms).';
    xEl('xCalls').checked = s.pause_on_calls;
    xEl('xMediaKeys').checked = s.media_volume_keys;
    xEl('xHotkeys').checked = s.hotkeys_enabled;
    xEl('xAppWindow').checked = s.open_in_app_window;
    xEl('xHotkeyFields').style.display = s.hotkeys_enabled ? 'block' : 'none';
    xEl('callNote').textContent = s.in_call
      ? 'On a call in ' + s.in_call + ': Sonos is muted until it ends.'
      : 'Mutes Sonos while Teams, Zoom, Discord or a browser meeting is using your microphone. PC2Sonos never listens itself.';
    if (first) ['mute', 'take_over', 'volume_up', 'volume_down'].forEach(k => { xEl('hk_' + k).value = (s.hotkeys || {})[k] || ''; });
    if (s.hotkeys_failed && s.hotkeys_failed.length) {
      xEl('shortcutNote').textContent = 'Not available (another program uses it): ' + s.hotkeys_failed.join(', ');
    } else if (xEl('shortcutNote').textContent.startsWith('Not available')) {
      xEl('shortcutNote').textContent = '';
    }
    if (!s.windows) xEl('shortcutsCard').style.display = 'none';
    const banner = xEl('cutoutBanner');
    if (s.cutting_out && s.cutting_out.length && Date.now() > xCutoutHiddenUntil) {
      xEl('cutoutWho').textContent = s.cutting_out.join(', ');
      banner.style.display = 'block';
    } else {
      banner.style.display = 'none';
    }
    if (first) {
      if (s.wizard) xWizOpen();
      else if (s.whats_new) xOpenWelcome(s);
    }
  } catch (e) {}
}
/* ---- sync with PC speakers ---- */
async function xSetDelay(ms){
  ms = Math.max(0, Math.min(5000, Math.round(Number(ms) || 0)));
  await xPost('/api/delay', {delay_ms: ms});
  xLoadState(false);
}
function xNudgeDelay(step){ if (xState) xSetDelay(xState.delay_ms + step); }
async function xSetDelayAuto(on){
  await xPost('/api/delay', on ? {auto: true} : {delay_ms: xState ? xState.delay_ms : 0});
  xLoadState(false);
}

async function xMeasureSync(){
  const btn = xEl('syncMeasureBtn'), note = xEl('syncMeasureNote');
  btn.disabled = true;
  note.textContent = 'Starting...';
  await xPost('/api/sync/measure');
  const poll = setInterval(async () => {
    const s = await (await fetch('/api/sync/status')).json();
    if (s.state === 'running') { note.textContent = s.step; return; }
    clearInterval(poll);
    btn.disabled = false;
    note.textContent = s.message;
    xLoadState(false);
  }, 600);
}

async function xSet(key, value){
  const body = {}; body[key] = value;
  const d = await xPost('/api/extras', body);
  if (d.ok === false) xEl('shortcutNote').textContent = d.error;
  xLoadState(false);
}
async function xSaveHotkeys(){
  const hotkeys = {};
  ['mute', 'take_over', 'volume_up', 'volume_down'].forEach(k => { hotkeys[k] = xEl('hk_' + k).value; });
  const d = await xPost('/api/extras', {hotkeys});
  xEl('shortcutNote').textContent = d.ok === false ? d.error : 'Shortcuts saved.';
  xLoadState(false);
}
async function xToggleMute(){ await xPost('/api/mute'); xLoadState(false); }

/* ---- presets ---- */
async function xLoadPresets(){
  try {
    const d = await (await fetch('/api/presets')).json();
    const list = xEl('presetList');
    list.innerHTML = '';
    if (!d.presets.length) list.appendChild(xText('div', 'x-note', 'No presets yet.'));
    d.presets.forEach(p => {
      const row = xText('div', 'x-preset', '');
      const body = xText('div', 'x-grow', p.name + (p.active ? '  (on now)' : ''));
      body.appendChild(xText('small', '', p.speakers.join(', ') + (p.hotkey ? '  -  ' + p.hotkey : '')));
      row.appendChild(body);
      const use = xText('button', '', 'Use');
      use.onclick = async () => { use.disabled = true; await xPost('/api/presets/apply', {name: p.name}); xLoadPresets(); if (typeof refresh === 'function') refresh(); };
      row.appendChild(use);
      const del = xText('button', 'btn-ghost', 'Delete');
      del.onclick = async () => { await xPost('/api/presets/delete', {name: p.name}); xLoadPresets(); };
      row.appendChild(del);
      list.appendChild(row);
    });
  } catch (e) {}
}
async function xSavePreset(){
  const res = await fetch('/api/presets', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({name: xEl('presetName').value, hotkey: xEl('presetKey').value})});
  const d = await res.json();
  xEl('presetNote').textContent = d.ok ? 'Saved.' : d.error;
  if (d.ok) { xEl('presetName').value = ''; xEl('presetKey').value = ''; xLoadPresets(); }
}

/* ---- what plays on Sonos ---- */
async function xLoadSources(){
  try {
    const d = await (await fetch('/api/audio_sessions')).json();
    const apps = d.mode === 'apps';
    xEl('xSourceAll').checked = !apps;
    xEl('xSourceApps').checked = apps;
    const selected = new Set(apps ? d.targets : []);
    const names = d.sessions.map(s => s.name).filter(n => n.toLowerCase() !== 'pc2sonos.exe');
    d.targets.forEach(t => { if (apps && !names.includes(t)) names.push(t); });
    const list = xEl('xSourceList');
    list.innerHTML = '';
    names.forEach(n => {
      const row = document.createElement('label');
      row.className = 'x-row';
      row.style.padding = '3px 0';
      const cb = document.createElement('input');
      cb.type = 'checkbox'; cb.value = n; cb.checked = selected.has(n);
      cb.onchange = () => { xEl('xSourceApps').checked = true; xApplySources(); };
      row.appendChild(cb);
      row.appendChild(xText('span', 'x-grow', n.replace(/\\.exe$/i, '')));
      list.appendChild(row);
    });
    if (!names.length) list.appendChild(xText('div', 'x-note', 'No apps are playing sound yet.'));
    if (!d.sessions.length && !apps) xEl('sourcesCard').dataset.empty = '1';
  } catch (e) {}
}
async function xApplySources(){
  const note = xEl('xSourceNote');
  const picked = Array.from(xEl('xSourceList').querySelectorAll('input:checked')).map(c => c.value);
  const apps = xEl('xSourceApps').checked;
  if (apps && !picked.length) { note.textContent = 'Tick the apps you want on Sonos.'; return; }
  note.textContent = 'Switching...';
  const d = await xPost('/api/capture_source', {mode: apps ? 'apps' : 'system', targets: apps ? picked : []});
  note.textContent = d.ok ? (apps ? 'Only ' + picked.map(n => n.replace(/\\.exe$/i, '')).join(', ') + ' plays on Sonos now.' : 'Everything plays on Sonos.')
                          : ('Failed: ' + d.error);
  if (typeof loadAudioSessions === 'function') loadAudioSessions();
}

/* ---- welcome ---- */
function xOpenWelcome(s){
  xEl('welcomeVersion').textContent = s.whats_new_version;
  const list = xEl('welcomeList');
  list.innerHTML = '';
  s.whats_new_items.forEach(i => { const li = document.createElement('li'); li.appendChild(xText('b', '', i.title)); li.appendChild(document.createTextNode(i.text)); list.appendChild(li); });
  xEl('welcomeModal').classList.add('show');
  xWelcomeSound();
}
function xWelcomeSound(){ xPost('/api/welcome_sound'); }
async function xCloseWelcome(){ xEl('welcomeModal').classList.remove('show'); await xPost('/api/whats_new/seen'); }

/* ---- first-run setup ---- */
let xWizTimer = null;
function xWizOpen(){ xEl('wizardModal').classList.add('show'); xWizSpeakers(); xWizTimer = setInterval(xWizSpeakers, 3000); }
async function xWizSpeakers(){
  try {
    const speakers = await (await fetch('/api/speakers')).json();
    const box = xEl('wizSpeakers');
    box.innerHTML = '';
    if (!speakers.length) {
      box.appendChild(xText('div', 'x-note', 'Looking for Sonos speakers on your network...'));
    }
    speakers.forEach(s => {
      const row = document.createElement('label');
      row.className = 'x-wiz-speaker';
      const cb = document.createElement('input');
      cb.type = 'checkbox'; cb.checked = s.enabled;
      cb.onchange = () => xPost('/api/speaker/' + s.uid + '/enabled', {enabled: cb.checked});
      row.appendChild(cb);
      row.appendChild(document.createTextNode(s.name));
      box.appendChild(row);
    });
  } catch (e) {}
}
async function xWizRescan(){ await xPost('/api/rescan'); xWizSpeakers(); }
function xWizGo(step){
  [1, 2, 3].forEach(n => { xEl('wizStep' + n).style.display = n === step ? 'block' : 'none'; xEl('wizDot' + n).className = n <= step ? 'on' : ''; });
  if (step !== 1 && xWizTimer) { clearInterval(xWizTimer); xWizTimer = null; }
}
async function xWizTest(){
  xEl('wizTestNote').textContent = 'Playing... it takes a second or two to reach the speaker.';
  await xPost('/api/welcome_sound');
}
async function xWizNoSound(){
  const note = xEl('wizTestNote');
  note.textContent = 'Checking your setup...';
  const d = await (await fetch('/api/health?deep=1')).json();
  const problems = d.items.filter(i => i.status !== 'ok');
  if (!problems.length) {
    note.textContent = 'Everything checks out here. Make sure the speaker is switched on in step 1 and its volume is up, then try again.';
    return;
  }
  const first = problems[0];
  note.textContent = first.title + '. ' + first.detail;
  if (first.fix) { const r = await xPost('/api/health/fix', {fix: first.fix}); note.textContent += ' ' + (r.message || '') + ' Try the test sound again.'; }
}
async function xWizFinish(){
  xEl('wizardModal').classList.remove('show');
  await xPost('/api/wizard/done');
  if (typeof refresh === 'function') refresh();
}

/* ---- one-click update: "Download" becomes "Update now" where the app can do it ---- */
const xOpenDownloadPage = window.downloadUpdate;
window.downloadUpdate = async function(){
  if (!(xState && xState.can_install_update)) { if (xOpenDownloadPage) xOpenDownloadPage(); return; }
  const text = xEl('updateText');
  await xPost('/api/update/install');
  const poll = setInterval(async () => {
    const s = await (await fetch('/api/update_status')).json();
    if (s.install_state === 'downloading') text.textContent = 'Downloading the update... ' + s.install_percent + '%';
    else if (s.install_state === 'starting' || s.install_state === 'started') text.textContent = 'Installing. Windows will ask for permission, then PC2Sonos restarts by itself.';
    else if (s.install_state === 'error') { text.textContent = 'The update didn\\'t work (' + s.install_error + '). Opening the download page instead.'; clearInterval(poll); if (xOpenDownloadPage) xOpenDownloadPage(); }
  }, 700);
};
function xUpdateButtonLabel(){
  const b = document.querySelector('#updateBanner button');
  if (b && xState && xState.can_install_update) b.textContent = 'Update now';
}

xLoadState(true).then(xUpdateButtonLabel);
xRunHealth(false);
xLoadPresets();
xLoadSources();
setInterval(() => xLoadState(false).then(xUpdateButtonLabel), 4000);
setInterval(() => { if (!xEl('healthBtn').disabled) xRunHealth(false); }, 20000);
setInterval(xLoadPresets, 8000);
</script>
"""

from astral_ui import ASTRAL

_PIECES = {"takeback": TAKEBACK, "top": TOP, "row": ROW, "col": COL, "quality": "", "end": END + ASTRAL}


def inject(html):
    for name, piece in _PIECES.items():
        marker = f"<!--X16:{name}-->"
        if marker not in html:
            raise ValueError(f"the dashboard has no {marker} marker")
        html = html.replace(marker, piece)
    return html.replace("</head>", STYLE + "</head>", 1)
