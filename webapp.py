"""Flask app: control dashboard + the WAV endpoints Sonos speakers pull from."""

import audioop
import io
import os
import ipaddress
import queue
import re
import secrets
import socket
import struct
import sys
import threading
import time
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, render_template_string, request, send_file
from werkzeug.utils import secure_filename

from audio_engine import (CHUNK, broadcaster, list_output_devices, list_input_devices,
                          restart_render, restart_capture, get_current_render_device_names,
                          get_lan_ip, start_external_input, stop_external_input,
                          get_external_input_status, _StreamBacklogGuard)
from config import config, save_config, is_device_list, PASSWORD_PATH, APP_DIR
from sonos_ctl import speaker_mgr
from version import VERSION
import file_playback

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024  # generous cap on an uploaded audio file

UPLOAD_DIR = APP_DIR / "uploads"

# Streaming quality (config.sonos_stream_quality): "full", the default, and
# "reduced" send uncompressed audio; "compressed" sends Sonos MP3 (see
# STREAM_FORMATS and stream_wav). "Reduced" sends Sonos
# MONO at the normal capture rate: half the bandwidth of stereo, in a
# format Sonos plays natively. It used to halve the sample rate instead
# (to 22050Hz), which a real Sonos cut in and out on -- the very thing the
# option exists to stop -- while PC2Sonos was verifiably sending that
# stream at a steady, exact rate. The local PC-speaker path is untouched;
# only what's sent to Sonos changes.

# (password_text, mtime_ns) cache so we re-read dashboard_password.txt only
# when it actually changes -- create/edit the file and the next request
# picks it up, no restart.
_pw_cache = (None, None)

# In-memory snapshot of what "100%" means for the master volume slider --
# each enabled speaker's volume + the local boost, captured the moment the
# slider first moves away from 100. Deliberately NOT in config.json: this
# is a live-session convenience (temporarily duck everything, then bring
# it back), not a setting to persist across restarts. Cleared whenever the
# slider returns to exactly 100, so whatever is sitting there at that
# moment becomes the new baseline for the next press, instead of scaling
# relative to itself and drifting further from the real values every time.
_master_volume_baseline = None
# Flask's dev server runs threaded=True (real OS threads), so two
# requests to /api/master_volume close together -- e.g. a slider firing
# on release right as a previous drag's request is still in flight --
# can otherwise both see baseline as None and each capture their own
# snapshot, or one can clear it while the other is still mid-calculation.
# Observed directly while testing: two quick presses left the PC boost
# scaled from the wrong baseline. Guards the whole read-baseline/scale/
# maybe-clear sequence in api_master_volume as one atomic step.
_master_volume_lock = threading.Lock()

# Sleep timer: {"deadline": monotonic_time, "timer": threading.Timer} while
# armed, None otherwise. Session-only like the baseline above -- a timer
# that outlived an app restart would be surprising, not helpful.
_sleep_timer = None
_sleep_timer_lock = threading.Lock()


def _fire_sleep_timer():
    """Runs on the threading.Timer's own thread when the countdown reaches
    zero: turns off every currently-enabled speaker the same way the
    dashboard's own toggle would, so the watchdog respects it (an enabled
    speaker that merely stopped gets auto-restarted -- see
    sonos_ctl.watchdog_tick -- so this has to actually disable them, not
    just call stop())."""
    global _sleep_timer
    with _sleep_timer_lock:
        _sleep_timer = None
    base_url = f"http://{get_lan_ip()}:{config['http_port']}"
    for s in speaker_mgr.list():
        if s["enabled"]:
            speaker_mgr.set_enabled(s["uid"], False, base_url)
    print("[sleep timer] fired -- turned off every enabled speaker")


def _dashboard_password():
    """The current dashboard password, or None if the dashboard is open.

    Open (None) when PASSWORD_PATH doesn't exist or is blank -- this is
    the default: the app works on a trusted LAN with no setup, and
    someone who wants a password just drops one line of text in that
    file (path logged at startup)."""
    global _pw_cache
    try:
        mtime = PASSWORD_PATH.stat().st_mtime_ns
    except OSError:
        _pw_cache = (None, None)
        return None
    if mtime != _pw_cache[1]:
        try:
            _pw_cache = (PASSWORD_PATH.read_text(encoding="utf-8").strip() or None, mtime)
        except OSError:
            _pw_cache = (None, None)
    return _pw_cache[0]


# Names that only ever resolve on a local network -- no outside website can
# register one and point it at this PC.
_LOCAL_NAME_SUFFIXES = (".local", ".localhost", ".lan", ".home.arpa")


def _own_hostnames():
    """This PC's own names, including the full one a router or a VPN's DNS
    may give it (which can end in any domain)."""
    names = set()
    for lookup in (socket.gethostname, socket.getfqdn):
        try:
            names.add(lookup().lower().rstrip("."))
        except OSError:
            pass
    return names


_OWN_HOSTNAMES = _own_hostnames()


def _host_allowed(host_header):
    """True if the Host header is an address this PC is really reached by:
    an IP address, a local-network name, this PC's own name, or a name
    listed in config['dashboard_hostnames']."""
    try:
        name = (urlsplit("//" + host_header).hostname or "").rstrip(".")
    except ValueError:
        return False
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if "." not in name or name.endswith(_LOCAL_NAME_SUFFIXES) or name in _OWN_HOSTNAMES:
        return True
    return name in {str(h).strip().lower() for h in config.get("dashboard_hostnames") or []}


@app.before_request
def block_foreign_requests():
    """Keeps other websites open in the same browser away from the app. The
    dashboard is usually open with no password, so without this any page
    could post to it.

    * Host: a website can point its own domain at this PC (DNS rebinding)
      and then read the dashboard, or the audio stream, as if it were its
      own. The browser still sends that domain as the Host.
    * Origin: browsers name the page behind every POST, so anything that
      changes something must come from the dashboard itself. Requests with
      neither header are not from a web page (scripts, curl)."""
    if not _host_allowed(request.host):
        return Response(
            "PC2Sonos doesn't answer to this host name. Open the dashboard by "
            "IP address, or add the name to \"dashboard_hostnames\" in config.json.",
            403, mimetype="text/plain")
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("Origin")
    if origin is not None:
        if urlsplit(origin).netloc.lower() != request.host.lower():
            return Response("Cross-site request refused", 403, mimetype="text/plain")
    elif request.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
        return Response("Cross-site request refused", 403, mimetype="text/plain")


@app.before_request
def require_auth():
    # The stream endpoint is fetched directly by Sonos speakers, which
    # can't respond to an HTTP auth challenge -- leave it open, same as
    # every other PC->Sonos streamer. Everything else (the dashboard +
    # /api/*) requires the password IF one has been configured.
    if request.path.startswith("/stream/"):
        return
    password = _dashboard_password()
    if password is None:
        return
    auth = request.authorization
    given = auth.password if auth and auth.password is not None else ""
    # compare as bytes -- str compare_digest raises on non-ASCII input
    if not secrets.compare_digest(given.encode("utf-8"), password.encode("utf-8")):
        return Response(
            "Authentication required", 401,
            {"WWW-Authenticate": 'Basic realm="PC2Sonos"'}
        )

# PC2Sonos is free. This is a "pay what you want" link for anyone who
# finds it useful and wants to support development -- nothing in the app
# is gated behind it. See the /api/donate/* routes below for the once-a-
# week reminder popup, which stops permanently once someone says they've
# already donated (honor system -- there's nothing to verify, and nothing
# at stake if someone just dismisses it forever without paying).
DONATE_URL = "https://buy.stripe.com/eVq7sF9Iv4LjfeM4JScbC01"

DONATE_PROMPT_INTERVAL_SECONDS = 7 * 24 * 3600


STYLE_BLOCK = """
<style>
  * { box-sizing:border-box; }
  body {
    font-family: -apple-system, "Segoe UI", sans-serif;
    background:#0e0e0e; color:#eee; padding:28px 24px; max-width:1080px; margin:0 auto;
    -webkit-font-smoothing:antialiased;
  }
  h1 { font-size:20px; font-weight:700; letter-spacing:-0.02em; margin:0 0 2px; }
  .sub { color:#888; font-size:13px; }
  .sub a { text-decoration:none; }
  .sub a:hover { text-decoration:underline; }

  /* top identity bar: icon + name/tagline on the left, support link on
     the right -- replaces the old bare <h1> so the page reads as an app
     with a header, not a scrolling settings form */
  .topbar {
    display:flex; align-items:center; justify-content:space-between;
    gap:16px; flex-wrap:wrap; margin-bottom:20px;
  }
  .brand { display:flex; align-items:center; gap:12px; }
  .brand-icon {
    width:40px; height:40px; border-radius:11px; background:#132a1c;
    border:1px solid #1f4d2e; display:flex; align-items:center; justify-content:center;
    flex-shrink:0; color:#1db954;
  }
  .brand-icon svg { width:22px; height:22px; }
  .donate-link { color:#1db954; font-size:13px; text-decoration:none; white-space:nowrap; }
  .donate-link:hover { text-decoration:underline; }

  /* at-a-glance status strip -- the "dashboard" part of the dashboard:
     the handful of numbers you'd otherwise have to read the whole page
     to piece together, up front and large */
  .stat-row {
    display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr));
    gap:12px; margin-bottom:16px;
  }
  .stat-tile {
    background:#1a1a1a; border:1px solid #262626; border-radius:12px;
    padding:13px 16px;
  }
  .stat-label {
    font-size:10.5px; color:#888; text-transform:uppercase; letter-spacing:.06em;
    margin-bottom:5px; font-weight:600;
  }
  .stat-value {
    font-size:19px; font-weight:700; color:#eee;
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
  }
  .stat-value.good { color:#4caf50; }
  .stat-value.warn { color:#e0a030; }

  #takeBack { display:block; width:100%; padding:18px; font-size:20px; font-weight:700;
    background:#1db954; color:#04210f; border:0; border-radius:12px; cursor:pointer; }
  #takeBack:hover { background:#21d160; }
  #takeBack:disabled { opacity:.6; cursor:wait; }
  #platformBanner.banner-warn { background:#3a2a10; border:1px solid #6b4a12; }

  /* update banner: one compact row (text + Download) with the release notes
     tucked behind a "What's new" toggle, so it stays a single line until
     asked. Reading them never needs a download, and the notes scroll inside
     a capped height so a long changelog can't push the rest of the dashboard
     off a standard-height screen. */
  #updateBanner .update-row { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
  #updateBanner .update-notes summary { cursor:pointer; color:#8fd3a5; font-size:12px; margin-top:8px; }
  #updateNotesBody { margin-top:8px; max-height:min(45vh, 340px); overflow-y:auto; padding-right:8px; font-size:12px; line-height:1.55; color:#cfd8d2; }
  #updateNotesBody p { margin:0 0 8px; }
  #updateNotesBody ul { margin:0 0 8px; padding-left:18px; }
  #updateNotesBody li { margin-bottom:4px; }
  #updateNotesBody code { background:#0d1a12; padding:1px 4px; border-radius:4px; font-size:11px; }
  #updateNotesBody a { color:#8fd3a5; }

  /* live input level meter, in the stat-row's 4th tile -- a bar instead
     of a number since "how loud" is more legible as a glance-length than
     a percentage would be. Width is set inline per-reading by JS. */
  .level-track { background:#333; border-radius:99px; height:10px; margin-top:3px; overflow:hidden; }
  .level-fill { background:#1db954; height:100%; width:0%; border-radius:99px; transition:width .12s linear; }

  /* Two balanced columns, grouped by what the cards are about: the PC-speaker
     cards (output + volume) on the left and the Sonos/session
     cards (streaming quality, sleep timer, troubleshooting) on the right come
     out within ~25px of each other's height, so nothing is left with a void
     beneath it. The earlier auto-fit grid sized each ROW to its tallest
     card, which stranded the shorter ones with a gap below them, and made
     the tall Advanced card leave a hole beside it whenever it was open --
     so Advanced now stands on its own below the columns, full width.
     Speakers stays above, on its own, for the same reason (variable-length
     list). Stacks to one column below the media query at the bottom. */
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:14px; align-items:stretch; margin-bottom:14px; }
  .grid-col { display:flex; flex-direction:column; gap:14px; min-width:0; }
  /* the two columns stretch to the same height, and the last card in the
     shorter one takes up the (small) difference -- the bottoms line up flush */
  .grid-col > .card:last-child { flex:1 1 auto; }

  .card {
    background:#1a1a1a; border:1px solid #262626; border-radius:12px;
    padding:16px 18px; margin-bottom:0;
  }
  .card-header { display:flex; align-items:center; gap:10px; margin-bottom:10px; }
  .card-icon {
    width:26px; height:26px; border-radius:8px; background:#132a1c;
    color:#1db954; display:flex; align-items:center; justify-content:center; flex-shrink:0;
  }
  .card-icon svg { width:15px; height:15px; }
  .card-title { font-size:14px; font-weight:700; color:#eee; }
  .card-desc { font-size:12px; color:#999; line-height:1.5; margin:0; }
  details.card .card-header { margin-bottom:0; }
  details.card { padding:0; }
  /* the summary is a flex row -- arrow, then icon + title -- rather than
     inline content: with a long title the inline version wrapped the whole
     header below the arrow, leaving the arrow stranded on a line of its own */
  details.card > summary {
    list-style:none; cursor:pointer; padding:16px 18px;
    display:flex; align-items:center; gap:8px;
  }
  details.card > summary::-webkit-details-marker { display:none; }
  details.card > summary::before {
    content:"\\25B8"; flex-shrink:0; width:12px; text-align:center; color:#777;
    transition:transform .15s ease;
  }
  details.card[open] > summary::before { transform:rotate(90deg); }
  details.card > summary .card-header { flex:1; min-width:0; }

  /* small "what's this?" disclosure for the longer explanatory copy --
     collapsed by default so a tile shows its controls first and the
     paragraph explaining them only when asked for, instead of every
     card being a wall of text before you reach anything clickable. */
  .info-toggle { margin:-4px 0 12px; }
  .info-toggle > summary {
    cursor:pointer; list-style:none; font-size:11px; color:#777;
    display:inline-flex; align-items:center; gap:4px; user-select:none;
  }
  .info-toggle > summary::-webkit-details-marker { display:none; }
  .info-toggle > summary:hover { color:#aaa; }
  .info-toggle[open] > summary { color:#999; margin-bottom:6px; }
  .info-toggle .card-desc { padding-left:1px; }

  /* Advanced: a full-width card whose sections sit side by side instead of
     one long narrow column -- two across on a normal window, one on a phone */
  .adv-body { padding:0 18px 18px; }
  .adv-note { font-size:11px; color:#999; line-height:1.5; }
  .adv-grid { display:grid; grid-template-columns:repeat(auto-fit, minmax(340px, 1fr)); gap:0 36px; align-items:start; }
  .adv-section { margin-top:14px; padding-top:12px; border-top:1px solid #2a2a2a; min-width:0; }

  label { font-size:13px; color:#aaa; display:block; margin-bottom:8px; line-height:1.4; }

  button {
    background:#1db954; border:none; color:#000; font-weight:600;
    font-size:13px; padding:7px 15px; border-radius:8px; cursor:pointer;
    transition:filter .12s ease, transform .08s ease;
  }
  .btn-report { display:block; width:100%; box-sizing:border-box; padding:22px 16px; font-size:20px; font-weight:700; border-radius:12px; letter-spacing:.2px; }
  .btn-report-gh { display:block; width:100%; box-sizing:border-box; margin-top:10px; padding:13px 16px; text-align:center; font-size:14px; font-weight:600; color:#ddd; text-decoration:none; background:#222; border:1px solid #3a3a3a; border-radius:10px; }
  .btn-report-gh:hover { background:#2a2a2a; }
  /* Party Mode: floats in the empty space to the right of the page on wide
     screens, so it never crowds the rest; sits at the bottom otherwise. */
  .party-panel { margin-top:16px; }
  @media (min-width:1700px) {
    .party-panel { position:fixed; right:20px; top:96px; width:270px; margin:0; max-height:calc(100vh - 120px); overflow:auto; z-index:50; }
  }
  .party-row { display:flex; justify-content:space-between; align-items:center; font-size:14px; color:#ddd; margin-top:6px; }
  .party-meter { position:relative; height:12px; background:#222; border-radius:99px; overflow:hidden; margin-top:4px; }
  #partyFill { height:100%; width:0; background:#1db954; transition:width .3s ease; }
  #partyMark { position:absolute; top:0; bottom:0; width:2px; background:#fff; opacity:.7; }
  .party-help { margin-top:10px; font-size:12px; color:#bbb; line-height:1.5; }
  .party-help summary { cursor:pointer; color:#1db954; font-weight:600; }
  .party-help div { margin-top:8px; }
  .party-lbl { font-size:12px; color:#ccc; margin:8px 0 2px 0; }
  button:hover { filter:brightness(1.12); }
  button:active { transform:scale(0.97); }
  button:disabled { filter:grayscale(0.6) brightness(0.8); cursor:default; }

  /* range sliders: flat, custom-styled track + thumb instead of the
     browser's raw OS-default control. Horizontal ones (delay, boost,
     per-speaker volume) get a green fill up to the current value via
     paintRange() in the page script; the vertical EQ faders below skip
     the fill since they're bidirectional around a 0dB center. */
  input[type=range] {
    width:150px; height:20px; -webkit-appearance:none; appearance:none;
    background:#333; border-radius:99px; outline:none; cursor:pointer;
  }
  input[type=range]::-webkit-slider-runnable-track { height:6px; border-radius:99px; background:transparent; }
  input[type=range]::-webkit-slider-thumb {
    -webkit-appearance:none; appearance:none; width:16px; height:16px;
    margin-top:-5px; border-radius:50%; background:#fff;
    box-shadow:0 1px 3px rgba(0,0,0,0.5); border:none;
    transition:transform .1s ease;
  }
  input[type=range]:hover::-webkit-slider-thumb { transform:scale(1.15); }
  input[type=range]:active::-webkit-slider-thumb { transform:scale(1.25); }

  input[type=number], input[type=text], select {
    background:#111; color:#eee; border:1px solid #333; border-radius:8px;
    padding:6px 8px; font-size:13px; transition:border-color .12s ease;
  }
  input[type=number]:focus, input[type=text]:focus, select:focus {
    outline:none; border-color:#1db954;
  }

  .speaker { display:flex; align-items:center; gap:14px; flex-wrap:wrap; padding:11px 0; border-bottom:1px solid #232323; }
  .speaker:last-child { border-bottom:none; }
  .name { font-weight:600; min-width:150px; }

  /* toggle switch, replacing a bare scaled-up checkbox */
  .switch { position:relative; display:inline-block; width:38px; height:22px; flex-shrink:0; }
  .switch input { position:absolute; opacity:0; width:100%; height:100%; margin:0; cursor:pointer; }
  .switch-track {
    position:absolute; inset:0; background:#333; border-radius:22px;
    transition:background-color .15s ease; pointer-events:none;
  }
  .switch-track::before {
    content:""; position:absolute; width:16px; height:16px; left:3px; top:3px;
    background:#eee; border-radius:50%; transition:transform .15s ease;
    box-shadow:0 1px 2px rgba(0,0,0,0.4);
  }
  .switch input:checked + .switch-track { background:#1db954; }
  .switch input:checked + .switch-track::before { transform:translateX(16px); background:#0a2914; }
  .switch input:focus-visible + .switch-track { outline:2px solid #1db954; outline-offset:2px; }

  .status { font-size:11px; padding:3px 9px; border-radius:99px; font-weight:600; letter-spacing:.02em; }
  .on { background:#0f3d1f; color:#4caf50; }
  .off { background:#2a2a2a; color:#888; }

  .modal-overlay { display:none; position:fixed; inset:0; background:rgba(0,0,0,0.7); align-items:center; justify-content:center; z-index:1000; }
  .modal-overlay.show { display:flex; }
  .modal-box { background:#1a1a1a; border:1px solid #2a2a2a; border-radius:14px; padding:22px; max-width:380px; width:90%; box-shadow:0 20px 60px rgba(0,0,0,0.6); }
  .modal-box textarea, .modal-box input[type=text] { width:100%; box-sizing:border-box; margin:0 0 10px 0; padding:9px 10px; background:#111; color:#eee; border:1px solid #333; border-radius:8px; font-size:13px; font-family:inherit; }
  .modal-box textarea { resize:vertical; }
  .modal-box h3 { margin:0 0 10px 0; font-size:16px; }
  .modal-box p { font-size:13px; color:#ccc; line-height:1.5; margin:0 0 18px 0; }
  .modal-actions { display:flex; justify-content:flex-end; gap:10px; }
  .btn-cancel { background:#2a2a2a; color:#eee; }

  .btn-ghost { background:#333; color:#eee; font-weight:400; padding:4px 10px; font-size:12px; }
  .btn-blue { background:#2b6cb0; color:#fff; }

  @media (max-width:860px) {
    body { max-width:640px; }
    .grid { grid-template-columns:1fr; }
  }
</style>
"""

VB_CREDIT_LINE = """
<div style="font-size:11px; color:#666; text-align:center; margin-top:4px;">
  Uses <a href="https://vb-audio.com/Cable/" target="_blank" style="color:#888;">VB-CABLE</a>
  by VB-Audio Software (Vincent Burel) &mdash; free donationware, not affiliated with
  PC2Sonos. If it's useful to you, consider
  <a href="https://vb-audio.com/Cable/" target="_blank" style="color:#888;">donating to VB-Audio</a>.
</div>
"""

LINUX_CREDIT_LINE = """
<div style="font-size:11px; color:#666; text-align:center; margin-top:4px;">
  Uses the PulseAudio/PipeWire sound server already on your computer.
</div>
"""

DASHBOARD_HTML = """
<!doctype html>
<html>
<head>
<title>PC2Sonos</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2032%2032'%3E%3Crect%20width='32'%20height='32'%20rx='7'%20fill='%230e0e0e'/%3E%3Cg%20transform='translate(3,4)'%3E%3Cpolygon%20points='2,9%206,9%2011,4%2011,20%206,15%202,15'%20fill='%231db954'/%3E%3Cpath%20d='M15%208%20A%206%206%200%200%201%2015%2016'%20stroke='%231db954'%20stroke-width='2.2'%20fill='none'%20stroke-linecap='round'/%3E%3Cpath%20d='M18.5%204.5%20A%2011%2011%200%200%201%2018.5%2019.5'%20stroke='%231db954'%20stroke-width='2.2'%20fill='none'%20stroke-linecap='round'%20opacity='.55'/%3E%3C/g%3E%3C/svg%3E">
""" + STYLE_BLOCK + """
</head>
<body>
<div class="topbar">
  <div class="brand">
    <div class="brand-icon">
      <svg viewBox="0 0 24 24" fill="currentColor"><polygon points="2,9 6,9 11,4 11,20 6,15 2,15"/><path d="M15 8 A 6 6 0 0 1 15 16" stroke="currentColor" stroke-width="2.2" fill="none" stroke-linecap="round"/><path d="M18.5 4.5 A 11 11 0 0 1 18.5 19.5" stroke="currentColor" stroke-width="2.2" fill="none" stroke-linecap="round" opacity=".55"/></svg>
    </div>
    <div>
      <h1>PC2Sonos</h1>
      <div class="sub">Free. Local, no account. Runs at startup.</div>
      <div id="nowPlayingText" style="display:none; font-size:12px; color:#1db954; margin-top:2px; max-width:420px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;"></div>
    </div>
  </div>
  <a href="{{donate_url}}" target="_blank" class="donate-link">&hearts; Support this project</a>
</div>

<div class="card">
  <button id="takeBack" onclick="takeBack()">Play PC audio on Sonos</button>
  <div id="takeBackStatus" style="font-size:13px; color:#888; margin-top:8px; text-align:center;">Takes your speakers back if a TV or another app has taken them over.</div>
  <!--X16:takeback-->
</div>

<div class="card" id="platformBanner" style="display:none;">
  <span id="platformText" style="color:#ddd; font-size:13px;"></span>
  <button id="platformButton" onclick="platformAction()" class="btn-ghost" style="margin-top:8px;"></button>
</div>

<div class="card" id="updateBanner" style="display:none; background:#132a1c; border:1px solid #1f4d2e;">
  <div class="update-row">
    <span id="updateText" style="color:#ddd; font-size:13px;"></span>
    <button onclick="downloadUpdate()">Download</button>
  </div>
  <details class="update-notes" id="updateNotes" style="display:none;">
    <summary>What's new in <span id="updateNotesVersion"></span></summary>
    <div id="updateNotesBody"></div>
  </details>
</div>

<!--X16:top-->
<div class="stat-row">
  <div class="stat-tile">
    <div class="stat-label">Streaming</div>
    <div class="stat-value" id="statStreaming">&mdash;</div>
  </div>
  <div class="stat-tile">
    <div class="stat-label">PC output device</div>
    <div class="stat-value" id="statDevice">&mdash;</div>
  </div>
  <div class="stat-tile">
    <div class="stat-label">Input level</div>
    <div class="level-track"><div class="level-fill" id="levelFill"></div></div>
  </div>
</div>

<div class="card" style="margin-bottom:14px;">
  <div class="card-header">
    <span class="card-icon"><svg viewBox="0 0 24 24" fill="currentColor"><polygon points="2,9 6,9 11,4 11,20 6,15 2,15"/><path d="M15 8 A 6 6 0 0 1 15 16" stroke="currentColor" stroke-width="2.2" fill="none" stroke-linecap="round"/><path d="M18.5 4.5 A 11 11 0 0 1 18.5 19.5" stroke="currentColor" stroke-width="2.2" fill="none" stroke-linecap="round" opacity=".55"/></svg></span>
    <span class="card-title">Sonos speakers</span>
    <button onclick="rescan()" class="btn-ghost" style="margin-left:auto;">Rescan</button>
  </div>
  <details class="info-toggle">
    <summary>&#9432; What does &#9733; mean?</summary>
    <div class="card-desc">&#9733; = default speaker: streamed to the instant PC2Sonos starts, before
    a network scan finishes. Click a star to set it.</div>
  </details>
  <div style="padding:10px 0 12px; border-bottom:1px solid #232323; margin-bottom:4px;">
    <label style="margin-bottom:6px;">Scale everything together</label>
    <details class="info-toggle">
      <summary>&#9432; How does this work?</summary>
      <div class="card-desc">Scales every enabled Sonos speaker and the PC speaker volume from wherever they're each set right now (individual volumes below stay fully adjustable afterward). 100% is a no-op. Below 100% turns everything down together, including the PC speaker volume. Above 100% turns everything up together, each speaker up to its 100% maximum. The PC boost under Advanced is never touched by this control, since it carries its own hardware-risk warning that this control shouldn't be able to trigger as a side effect.</div>
    </details>
    <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
      <input type="range" min="0" max="500" step="1" id="masterVolume" value="100"
             oninput="document.getElementById('masterVolumeNum').value = this.value; paintRange(this)"
             onchange="applyMasterVolume()" style="flex:1; min-width:150px;">
      <input type="number" min="0" max="500" step="1" id="masterVolumeNum" value="100"
             oninput="const s=document.getElementById('masterVolume'); s.value=this.value; paintRange(s)"
             onchange="applyMasterVolume()"
             style="width:60px; padding:4px; background:#111; color:#eee; border:1px solid #333; border-radius:8px;">
      <span>%</span>
    </div>
    <div id="masterVolumeResult" style="margin-top:6px; font-size:12px; color:#888;"></div>
  </div>
  <div id="speakers"></div>
  <div id="rescanResult" style="margin-top:6px; font-size:12px; color:#888;"></div>
  <details style="margin-top:12px; font-size:12px; color:#aaa;">
    <summary style="cursor:pointer; color:#ccc;">Speakers not showing up? (different subnet / IoT VLAN)</summary>
    <div style="margin-top:10px; line-height:1.5;">
      Automatic discovery uses network multicast, which most routers don't
      pass between VLANs. If your Sonos speakers are on a separate (e.g.
      IoT) network, type <strong>one speaker's IP address</strong> below &mdash;
      the app will reach it directly and find the rest from it. Give that
      speaker a DHCP reservation so its IP doesn't change. Comma-separate
      to list more than one.
      <div style="display:flex; gap:8px; margin-top:8px; flex-wrap:wrap;">
        <input type="text" id="seedIps" placeholder="10.0.20.41, 10.0.20.42"
               style="flex:1; min-width:180px; padding:6px; background:#111; color:#eee; border:1px solid #333; border-radius:6px;">
        <button onclick="saveSeedIps()">Save &amp; scan</button>
      </div>
      <div id="seedResult" style="margin-top:8px; color:#888;"></div>
    </div>
  </details>
</div>

<!--X16:row-->
<div class="grid">
<div class="grid-col">

<div class="card">
  <div class="card-header">
    <span class="card-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 14v-2a8 8 0 0 1 16 0v2"/><rect x="2.5" y="14" width="5" height="7" rx="2"/><rect x="16.5" y="14" width="5" height="7" rx="2"/></svg></span>
    <span class="card-title">PC speaker output</span>
  </div>
  <details class="info-toggle">
    <summary>&#9432; What does this do?</summary>
    <div class="card-desc">This is the key setting for keeping your PC's own speakers in sync with Sonos: it's WHICH physical speaker(s)/headphones PC2Sonos plays the delayed audio to. Leave everything unchecked to auto-pick the first real output found, which is usually right -- but if your PC speakers don't seem to be playing the delayed feed at all, or you have more than one output connected (headphones + speakers, a monitor's speakers, etc.), check this first before touching anything else below. Check more than one to play the delayed audio out of several local outputs at once, all held to the same delay. (Virtual/software outputs, including PC2Sonos's own VB-Cable, are left out of this list -- they're never a real speaker.)</div>
  </details>
  <div id="renderDeviceList" style="display:flex; flex-direction:column; gap:2px; max-height:180px; overflow-y:auto; padding:6px; background:#111; border:1px solid #333; border-radius:6px;"></div>
  <div style="margin-top:14px; padding-top:12px; border-top:1px solid #2a2a2a;">
    <label style="margin-bottom:2px;">Volume</label>
    <details class="info-toggle">
      <summary>&#9432; What does this do?</summary>
      <div class="card-desc">{% if direct_speaker_volume %}This is your PC speakers' own Windows volume: the same setting as your speakers' entry under Settings &gt; System &gt; Sound, so what you see here is exactly what they're set to. Windows' volume keys and taskbar slider can't reach it while PC2Sonos runs, because they control the virtual cable instead. With more than one PC speaker ticked above, each one gets its own slider, because headphones and speakers need very different settings. This only affects your PC speakers &mdash; each Sonos speaker has its own volume in the Sonos speakers card at the top. (If an aux/line-out speaker is still too quiet at 100%, there's a separate boost under Advanced.){% else %}How loud PC2Sonos plays the delayed audio through the device above, on top of the computer's own volume for it. 100% is the original level and lower turns it down. This only affects your PC speakers &mdash; each Sonos speaker has its own volume in the Sonos speakers card at the top. (If an aux/line-out speaker is still too quiet with that turned up, there's a separate boost under Advanced.){% endif %}</div>
    </details>
    {% if direct_speaker_volume %}<div id="speakerVolumes" style="display:flex; flex-direction:column; gap:8px;"></div>{% endif %}
    <div style="display:{% if direct_speaker_volume %}none{% else %}flex{% endif %}; align-items:center; gap:10px; flex-wrap:wrap;">
      <input type="range" min="0" max="100" step="1" id="localVolume" value="{{local_volume_percent}}"
             oninput="localVolumeBusy = true; syncLocalVolume('slider')" onchange="setLocalVolume()" style="flex:1; min-width:150px;">
      <input type="number" min="0" max="100" step="1" id="localVolumeNum" value="{{local_volume_percent}}"
             oninput="localVolumeBusy = true; syncLocalVolume('number')" onchange="setLocalVolume()"
             style="width:70px; padding:4px; background:#111; color:#eee; border:1px solid #333; border-radius:6px;">
      <span>%</span>
    </div>
    <div id="localVolumeNote" style="display:none; margin-top:8px; font-size:12px; color:#e0b050;"></div>
  </div>
</div>

<!--X16:col-->
</div>
<div class="grid-col">

<div class="card">
  <div class="card-header">
    <span class="card-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.55a11 11 0 0 1 14 0"/><path d="M8.5 16a6 6 0 0 1 7 0"/><circle cx="12" cy="19" r="1" fill="currentColor" stroke="none"/></svg></span>
    <span class="card-title">Sonos streaming quality</span>
  </div>
  <details class="info-toggle">
    <summary>&#9432; What does this do?</summary>
    <div class="card-desc">Low bandwidth, the default, sends compressed stereo (MP3, 256 kbps). It is the least likely to cut out, and Sonos plays about 1.5 seconds behind the PC; your PC speakers are held back to match. Uncompressed sends the exact captured audio (1.5 Mbps) with a much shorter delay, closer to video, for a speaker with a strong connection. Uncompressed mono is half the data of Uncompressed. Your PC speakers always get full-quality sound.</div>
  </details>
  <select id="streamQuality" onchange="setStreamQuality()" style="width:100%; padding:6px; background:#111; color:#eee; border:1px solid #333; border-radius:6px;">
    <option value="compressed">Low bandwidth (default)</option>
    <option value="full">Uncompressed (less delay, needs strong Wi-Fi)</option>
    <option value="reduced">Uncompressed mono</option>
  </select>
  <div id="streamQualityResult" style="margin-top:8px; font-size:12px; color:#888;"></div>
  <!--X16:quality-->
</div>

<div class="card">
  <div class="card-header">
    <span class="card-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 10v4h4l5 4V6L7 10z"/><path d="M16 9a4 4 0 0 1 0 6"/></svg></span>
    <span class="card-title">Windows sound output</span>
  </div>
  <div class="card-desc" style="margin-bottom:8px;">PC2Sonos needs Windows' default output set to its virtual cable. If plugging in headphones or a monitor (or a sleep/wake) switched your output elsewhere and the Sonos went quiet, put it back here.</div>
  <div id="defaultOutputNow" style="font-size:13px; color:#ccc; margin-bottom:8px;">Checking...</div>
  <button onclick="revertDefaultOutput()">Revert to PC2Sonos</button>
  <label style="display:flex; align-items:center; gap:8px; font-weight:400; font-size:13px; padding:10px 0 0 0;">
    <input type="checkbox" id="manageDefaultOutput" onchange="setManageDefaultOutput()">
    Set PC2Sonos as the default output every time it starts
  </label>
  <div id="defaultOutputResult" style="margin-top:8px; font-size:12px; color:#888;"></div>
</div>

<div class="card">
  <div class="card-header">
    <span class="card-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a7 7 0 0 0 10.5 10.5z"/></svg></span>
    <span class="card-title">Sleep timer</span>
  </div>
  <div class="card-desc" style="margin-bottom:8px;">Stops every currently-streaming Sonos speaker after the chosen time (your PC speakers, and any speaker you turn on afterward, are unaffected).</div>
  <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
    <select id="sleepMinutes" style="padding:6px; background:#111; color:#eee; border:1px solid #333; border-radius:6px;">
      <option value="15">15 min</option>
      <option value="30">30 min</option>
      <option value="45">45 min</option>
      <option value="60" selected>60 min</option>
      <option value="90">90 min</option>
    </select>
    <button onclick="startSleepTimer()">Start</button>
    <button id="cancelSleepBtn" onclick="cancelSleepTimer()" class="btn-ghost" style="display:none;">Cancel</button>
  </div>
  <div id="sleepTimerStatus" style="margin-top:8px; font-size:12px; color:#888;"></div>
</div>

<div class="card">
  <div class="card-header">
    <span class="card-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="3" width="16" height="18" rx="2"/><line x1="8" y1="8" x2="16" y2="8"/><line x1="8" y1="12" x2="16" y2="12"/><line x1="8" y1="16" x2="12" y2="16"/></svg></span>
    <span class="card-title">Troubleshooting</span>
  </div>
  <div style="color:#ccc; font-size:14px; margin:2px 0 14px 0;">Something not working right? Tell the developer what's happening and it gets sent straight to them, so they can help you.</div>
  <button class="btn-report" onclick="exportDiag()">Report a Problem</button>
  <a class="btn-report-gh" href="https://github.com/Austinshu/PC2Sonos/issues/new" target="_blank" rel="noopener">Or report it publicly on GitHub</a>
  <div id="diagResult" style="margin-top:8px; font-size:12px; color:#888;"></div>
</div>

<div class="card party-panel" id="partyPanel">
  <div class="card-header">
    <span class="card-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><line x1="12" y1="18" x2="12" y2="22"/></svg></span>
    <span class="card-title">Party Mode</span>
  </div>
  <div class="card-desc">Listens to a microphone and turns the music up when the room gets loud, down when it quiets. 10 people stays gentle, 50 gets louder. The mic is only measured, never recorded or sent anywhere.</div>
  <label class="party-row"><span>Use the microphone</span>
    <span class="switch"><input type="checkbox" id="partyOn" onchange="toggleParty()"><span class="switch-track"></span></span></label>
  <select id="partyMic" onchange="saveParty()" style="width:100%; margin:8px 0;"></select>
  <div style="font-size:12px; color:#888;">Room loudness</div>
  <div class="party-meter"><div id="partyFill"></div><div id="partyMark"></div></div>
  <div id="partyStatus" style="font-size:12px; color:#aaa; margin:6px 0 10px 0;">Off</div>
  <div class="party-lbl">Quietest room: <b id="partyMinVal">70</b>% volume</div>
  <input type="range" min="20" max="200" id="partyMin" oninput="partyLbl(); paintRange(this)" onchange="saveParty()">
  <div class="party-lbl">Full party: <b id="partyMaxVal">140</b>% volume</div>
  <input type="range" min="50" max="300" id="partyMax" oninput="partyLbl(); paintRange(this)" onchange="saveParty()">
  <div class="party-lbl">Counts as a full party at: <b id="partyFullVal">60</b></div>
  <input type="range" min="10" max="95" id="partyFull" oninput="partyLbl(); paintRange(this)" onchange="saveParty()">
  <div class="party-lbl">How far is the mic from the crowd?
    <input type="number" id="partyDist" min="1" max="100" value="3" style="width:64px;" onchange="saveParty()"> feet
    <span id="partyDistNote" style="color:#888;"></span></div>
  <div class="party-lbl">Extra mic boost: <b id="partyBoostVal">0</b> dB</div>
  <input type="range" min="0" max="30" id="partyBoost" oninput="partyLbl(); paintRange(this)" onchange="saveParty()">
  <details class="party-help">
    <summary>Where to put the mic, and making a far-away mic work</summary>
    <div>
      <b>Best spot:</b> in the middle of the crowd, about head height (a shelf, a stand, or a stair rail), 3 to 4 steps from the nearest speaker, and <b>not pointing at any speaker</b>. Point it toward where people stand or talk.<br>
      <b>Avoid:</b> right next to a speaker (it will only hear the music and keep turning it up), inside a cupboard or pocket, or against a wall corner where sound builds up.<br>
      <b>The mic has to sit far from the crowd?</b> Measure the distance in feet and type it into the box above. The app boosts the mic to make up for it (about +6 dB each time the distance doubles). Use <b>Extra mic boost</b> to fine-tune. It is a software boost up to +30 dB and only makes the app more sensitive; it never touches the music. Then watch Room loudness: with people talking it should reach about the white line, and in a quiet room it should sit near the bottom. If the bar is always full even when quiet, lower the boost.<br>
      <b>Still too faint?</b> In Windows, open Settings &gt; System &gt; Sound &gt; your microphone &gt; Properties and raise <b>Input volume</b> to 100, and turn on <b>Microphone Boost</b> under Additional device properties &gt; Levels if it's there. A cheap USB or lavalier mic on a long cable, or a phone-style headset mic hung up in the room, also works far better than a laptop mic at the back.
    </div>
  </details>
  <div style="font-size:11px; color:#777; margin-top:8px;">Turning this off puts the volume back where it was.</div>
</div>

</div>
</div>

<details class="card advanced">
  <summary>
    <span class="card-header">
      <span class="card-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="4" x2="5" y2="20"/><circle cx="5" cy="9" r="2" fill="currentColor" stroke="none"/><line x1="12" y1="4" x2="12" y2="20"/><circle cx="12" cy="15" r="2" fill="currentColor" stroke="none"/><line x1="19" y1="4" x2="19" y2="20"/><circle cx="19" cy="7" r="2" fill="currentColor" stroke="none"/></svg></span>
      <span class="card-title">Advanced: EQ, audio source &amp; capture method</span>
    </span>
  </summary>
  <div class="adv-body">
    <div class="adv-note">
      The boost and EQ below can push your speakers harder than their
      intended level, and pushing either far enough can stress or damage
      underpowered speakers/amps over time. <strong>The defaults (100%
      boost, 0dB EQ) are what we recommend</strong> -- adjusting past them
      is at your own risk to your hardware, not just audio quality.
    </div>
    <div class="adv-grid">
    <div class="adv-section">
      <label style="margin-bottom:2px;">PC speaker boost</label>
      <details class="info-toggle">
        <summary>&#9432; What does this do?</summary>
        <div class="card-desc">For an aux/line-out speaker that's too quiet even with the PC speaker Volume at 100% and Windows' volume up: amplifies the signal with a soft limiter, so loud peaks compress gradually instead of clipping. It is applied first, and the Volume slider then turns the boosted sound down, so Volume does exactly what it says at any boost setting. Nothing else changes the boost &mdash; not even the master volume slider.</div>
      </details>
      <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
        <input type="range" min="100" max="500" step="1" id="localGain" value="{{local_gain_percent}}"
               oninput="syncLocalGain('slider')" onchange="setLocalGain()" style="flex:1; min-width:150px;">
        <input type="number" min="100" max="500" step="1" id="localGainNum" value="{{local_gain_percent}}"
               oninput="syncLocalGain('number')" onchange="setLocalGain()"
               style="width:70px; padding:4px; background:#111; color:#eee; border:1px solid #333; border-radius:6px;">
        <span>%</span>
      </div>
      <div style="font-size:11px; color:#777; margin-top:6px;">
        100% = no boost (the default). Above that amplifies the signal &mdash; loud peaks compress gradually instead of clipping, so it stays clean well past 100%.
      </div>
      <div id="localGainWarning" style="display:none; font-size:11px; color:#e0a030; margin-top:4px;">
        &#9888; The boost is on. The higher you go, the more the limiter has to compress to stay clean, and the harder your speakers are pushed.
      </div>
    </div>
    <div class="adv-section">
      <label style="margin-bottom:2px;">PC speaker EQ</label>
      <details class="info-toggle">
        <summary>&#9432; What does this do?</summary>
        <div class="card-desc">Bass/mid/treble for the local speaker path only (Sonos speakers keep their own EQ in the Sonos app).</div>
      </details>
      <div id="eqSliders" style="display:flex; gap:16px; flex-wrap:wrap; margin-top:6px;">
        <div style="display:flex; flex-direction:column; align-items:center; gap:4px;">
          <input type="range" class="eq-fader" min="-24" max="24" step="1" id="eqBass" value="{{eq_bass_db}}"
                 oninput="setLocalEq()" orient="vertical"
                 style="writing-mode: vertical-lr; direction: rtl; width:24px; height:100px;">
          <span id="eqBassVal" style="font-size:11px; color:#aaa;">{{eq_bass_db}} dB</span>
          <span style="font-size:11px; color:#777;">Bass</span>
        </div>
        <div style="display:flex; flex-direction:column; align-items:center; gap:4px;">
          <input type="range" class="eq-fader" min="-24" max="24" step="1" id="eqMid" value="{{eq_mid_db}}"
                 oninput="setLocalEq()" orient="vertical"
                 style="writing-mode: vertical-lr; direction: rtl; width:24px; height:100px;">
          <span id="eqMidVal" style="font-size:11px; color:#aaa;">{{eq_mid_db}} dB</span>
          <span style="font-size:11px; color:#777;">Mid</span>
        </div>
        <div style="display:flex; flex-direction:column; align-items:center; gap:4px;">
          <input type="range" class="eq-fader" min="-24" max="24" step="1" id="eqTreble" value="{{eq_treble_db}}"
                 oninput="setLocalEq()" orient="vertical"
                 style="writing-mode: vertical-lr; direction: rtl; width:24px; height:100px;">
          <span id="eqTrebleVal" style="font-size:11px; color:#aaa;">{{eq_treble_db}} dB</span>
          <span style="font-size:11px; color:#777;">Treble</span>
        </div>
        <button onclick="resetLocalEq()" class="btn-ghost" style="align-self:flex-start;">Reset</button>
      </div>
      <div id="eqWarning" style="display:none; font-size:11px; color:#e0a030; margin-top:6px;">
        &#9888; Past &plusmn;6dB starts sounding less like "more/less bass" and more like a different speaker -- large boosts can also introduce noise.
      </div>
    </div>
    <div class="adv-section">
      <div style="display:flex; align-items:center; justify-content:space-between;">
        <label style="margin-bottom:0;">Audio source &mdash; what PC2Sonos sends to Sonos</label>
        <button onclick="loadAudioSessions()" class="btn-ghost">Refresh</button>
      </div>
      <details class="info-toggle">
        <summary>&#9432; How does this work?</summary>
        <div class="card-desc">An app only shows up here once it's made some sound since PC2Sonos started (or since the last Refresh). Windows can't always capture a specific app this way &mdash; copy-protected playback and some elevated apps aren't capturable regardless. Tick one or more apps to mix just those into the Sonos stream (that turns off "Whole system"), or tick "Whole system" to send everything again. Press Refresh after opening an app.</div>
      </details>
      <label style="display:flex; align-items:center; gap:8px; font-weight:400; font-size:13px; padding:4px 0;">
        <input type="checkbox" id="captureWholeSystem" onchange="onWholeSystemToggle()">
        Whole system (default)
      </label>
      <div id="captureAppList" style="display:flex; flex-direction:column; gap:2px; max-height:180px; overflow-y:auto; margin-top:4px; padding:6px; background:#111; border:1px solid #333; border-radius:6px;"></div>
      <div id="captureSourceResult" style="margin-top:8px; font-size:12px; color:#888;"></div>
    </div>
    <div class="adv-section">
      <label style="margin-bottom:2px;">Play a file or an external device instead</label>
      <details class="info-toggle">
        <summary>&#9432; What does this do?</summary>
        <div class="card-desc">Temporarily replaces the audio above with either an uploaded file or a real input device plugged into this PC (a USB audio interface, mixer, turntable, etc.) &mdash; sent through the exact same delayed PC speakers and Sonos speakers as everything else. A file stops on its own when it ends; either one stops with its Stop button, handing things back to Audio source above.</div>
      </details>
      <div style="margin-top:6px;">
        <label style="font-weight:400; font-size:12px; color:#aaa; margin-bottom:4px; display:block;">From a file</label>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <input type="file" id="fileUploadInput" accept="audio/*" style="flex:1; min-width:140px; color:#eee; font-size:12px;">
          <button onclick="uploadAndPlayFile()" class="btn-blue">Play</button>
          <button onclick="stopFilePlayback()" class="btn-ghost">Stop</button>
        </div>
        <div id="filePlaybackStatus" style="margin-top:6px; font-size:12px; color:#888;"></div>
      </div>
      <div style="margin-top:14px; padding-top:10px; border-top:1px solid #2a2a2a;">
        <label style="font-weight:400; font-size:12px; color:#aaa; margin-bottom:4px; display:block;">From a device</label>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <select id="externalInputDevice" style="flex:1; min-width:140px; padding:6px; background:#111; color:#eee; border:1px solid #333; border-radius:6px;"></select>
          <button onclick="startExternalInput()" class="btn-blue">Start</button>
          <button onclick="stopExternalInput()" class="btn-ghost">Stop</button>
        </div>
        <div id="externalInputStatus" style="margin-top:6px; font-size:12px; color:#888;"></div>
      </div>
    </div>
    <div id="captureMethodBlock" class="adv-section" style="display:none;">
      <label style="margin-bottom:2px;">Capture method &mdash; how PC2Sonos reads your PC's audio</label>
      <details class="info-toggle">
        <summary>&#9432; What's the difference?</summary>
        <div class="card-desc"><strong>Loopback</strong> listens to what Windows is already playing into the virtual cable. Windows doesn't count that as microphone access, so PC2Sonos isn't listed under Privacy &amp; security &gt; Microphone and the mic never shows as in use. The <strong>recording device</strong> method opens the cable as if it were a microphone: it carries the identical audio, but Windows treats it as mic access the whole time PC2Sonos runs. Switch to it only if loopback ever gives you silence &mdash; PC2Sonos also falls back to it by itself if loopback can't be used. Switching may reconnect your Sonos speakers for a few seconds.</div>
      </details>
      <select id="captureMethod" onchange="setCaptureMethod()" style="padding:6px; background:#111; color:#eee; border:1px solid #333; border-radius:6px; max-width:100%;">
        <option value="loopback">Loopback &mdash; no microphone access (recommended)</option>
        <option value="recording">Recording device &mdash; Windows shows the mic in use</option>
      </select>
      <div id="captureMethodStatus" style="margin-top:8px; font-size:12px; color:#888;"></div>
    </div>
    </div>
  </div>
</details>
""" + (LINUX_CREDIT_LINE if sys.platform.startswith("linux") else VB_CREDIT_LINE) + """

<div class="modal-overlay" id="diagModal">
  <div class="modal-box">
    <h3>Report a problem</h3>
    <p>Tell the developer what's going wrong. Clicking Send saves a diagnostics
       file (system info, the app log, and your settings &mdash; no personal
       files, no browsing history) to your Desktop and
       <strong>sends it with your message to the PC2Sonos developer</strong>.
       It includes your PC's LAN IP and Sonos speaker names. Nothing is sent
       until you click Send.</p>
    <textarea id="diagNote" rows="5" maxlength="1500" placeholder="What's happening? e.g. audio plays for 2 seconds, then stutters and stops"></textarea>
    <input type="text" id="diagEmail" placeholder="Your email, so I can reply (optional)" autocomplete="email">
    <div class="modal-actions">
      <button class="btn-cancel" onclick="cancelExportDiag()">Cancel</button>
      <button onclick="confirmExportDiag()">Send</button>
    </div>
  </div>
</div>

<div style="text-align:center; color:#555; font-size:11px; margin-top:24px; padding-bottom:8px;">PC2Sonos v{{version}}</div>

<div class="modal-overlay" id="donateModal">
  <div class="modal-box">
    <h3>Enjoying PC2Sonos?</h3>
    <p>It's free and always will be. If it's useful to you, consider
       chipping in whatever it's worth to you &mdash; totally optional.
       This won't ask again for a week, and never again if you've
       already donated.</p>
    <div class="modal-actions">
      <button class="btn-cancel" onclick="dismissDonate(false)">Maybe later</button>
      <button class="btn-cancel" onclick="dismissDonate(true)">I've already donated</button>
      <button onclick="goDonate()">Donate</button>
    </div>
  </div>
</div>

<script>
function formatAgo(seconds){
  if (seconds === null || seconds === undefined) return 'unknown';
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return Math.floor(seconds / 60) + 'm ago';
  return Math.floor(seconds / 3600) + 'h ago';
}
function paintRange(el){
  // colors the track up to the current value, so the slider shows
  // progress at a glance instead of a bare thumb on a flat bar -- only
  // makes sense for one-directional 0-at-the-low-end sliders (delay,
  // boost, per-speaker volume); the bidirectional EQ faders skip this
  const min = parseFloat(el.min) || 0, max = parseFloat(el.max) || 100;
  const pct = max > min ? 100 * (parseFloat(el.value) - min) / (max - min) : 0;
  el.style.background = `linear-gradient(to right, #1db954 0%, #1db954 ${pct}%, #333 ${pct}%, #333 100%)`;
}
function paintAllRanges(){
  document.querySelectorAll('input[type=range]:not(.eq-fader)').forEach(paintRange);
}
async function refresh(){
  const res = await fetch('/api/speakers');
  const data = await res.json();
  const el = document.getElementById('speakers');
  el.innerHTML = '';
  const statStreaming = document.getElementById('statStreaming');
  if (data.length === 0) {
    el.innerHTML = '<div style="color:#888; padding:10px 0;">Searching for Sonos speakers...</div>';
    statStreaming.textContent = '—';
    statStreaming.className = 'stat-value';
    return;
  }
  const streaming = data.filter(s => s.streaming).length;
  const taken = data.filter(s => s.enabled && s.other_source);
  if (Date.now() > takeBackQuietUntil) {
    const note = document.getElementById('takeBackStatus');
    note.style.color = taken.length ? '#f0b050' : '#888';
    note.textContent = taken.length
      ? taken.map(s => s.name + ' is on ' + s.other_source).join(', ') + '. Press to switch back.'
      : 'Takes your speakers back if a TV or another app has taken them over.';
  }
  statStreaming.textContent = streaming + ' / ' + data.length;
  statStreaming.className = 'stat-value ' + (streaming > 0 ? 'good' : 'warn');
  data.forEach(s => {
    const div = document.createElement('div');
    div.className = 'speaker';
    const grouped = s.grouped_with && s.grouped_with.length;
    const star = s.is_default ? '&#9733;' : '&#9734;';
    const starTitle = s.is_default ? 'Default speaker (click to unset)' : 'Set as default speaker';
    const health = s.dropout_count > 0
      ? `<span style="flex-basis:100%; font-size:11px; color:#888;">&#9888; ${s.dropout_count} dropout${s.dropout_count === 1 ? '' : 's'} this session &mdash; last ${formatAgo(s.last_dropout_seconds_ago)}${(s.dropout_count >= 3 && _streamQuality !== 'compressed') ? ' &mdash; <b style="color:#f0b050;">cutting out? Try &ldquo;Low bandwidth&rdquo; under Sonos streaming quality.</b>' : ''}</span>`
      : '';
    div.innerHTML = `
      <span onclick="setDefault('${s.uid}', ${s.is_default})" title="${starTitle}"
            style="cursor:pointer; font-size:16px; color:${s.is_default ? '#f5c518' : '#666'};">${star}</span>
      <label class="switch">
        <input type="checkbox" ${s.enabled ? 'checked' : ''} onchange="toggle('${s.uid}', this.checked)">
        <span class="switch-track"></span>
      </label>
      <span class="name">${s.name}${grouped ? ` <span style="font-weight:400; color:#888; font-size:12px;">(grouped with ${s.grouped_with.join(', ')} &mdash; this also controls them)</span>` : ''}</span>
      <input type="range" min="0" max="100" value="${s.volume}"
             oninput="paintRange(this); this.nextElementSibling.textContent = this.value + '%'"
             onchange="setVol('${s.uid}', this.value)">
      <span style="width:36px; display:inline-block;">${s.volume}%</span>
      <span class="status ${s.streaming ? 'on' : 'off'}">${s.streaming ? 'streaming' : (s.other_source ? 'on ' + s.other_source : 'idle')}</span>
      ${s.other_source ? `<span style="flex-basis:100%; font-size:12px; color:#f0b050;">This speaker switched to ${s.other_source} by itself (a soundbar does this when the TV makes sound). <button class="btn-ghost" onclick="reclaim('${s.uid}')">Switch back to PC audio</button></span>` : ''}
      ${health}
    `;
    el.appendChild(div);
  });
  paintAllRanges();
}
let takeBackQuietUntil = 0;  // leave the button's answer on screen for a moment
async function takeBack(){
  const button = document.getElementById('takeBack');
  const note = document.getElementById('takeBackStatus');
  button.disabled = true;
  takeBackQuietUntil = Date.now() + 6000;
  note.style.color = '#888';
  note.textContent = 'Switching...';
  try {
    const d = await (await fetch('/api/take_over', {method:'POST'})).json();
    note.textContent = d.ok ? 'PC audio is back on ' + d.speakers.join(', ') + '.'
      : 'No speaker could be switched. Check that one is turned on below.';
  } catch (e) {
    note.textContent = 'Could not reach PC2Sonos.';
  }
  button.disabled = false;
  refresh();
}
async function reclaim(uid){
  await fetch('/api/speaker/' + uid + '/reclaim', {method:'POST'});
  refresh();
}
async function rescan(){
  const el = document.getElementById('rescanResult');
  el.textContent = 'Scanning the network...';
  try {
    const res = await fetch('/api/rescan', {method:'POST'});
    const data = await res.json();
    el.textContent = 'Found ' + data.found + ' speaker' + (data.found === 1 ? '' : 's') + '.'
      + (data.ok ? '' : ' (a scan step hit an error -- see the log)');
  } catch (e) {
    el.textContent = 'Scan failed: ' + e;
  }
  refresh();
}
async function setDefault(uid, isDefault){
  await fetch('/api/default_speaker', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({uid: isDefault ? null : uid})});
  refresh();
}
async function loadSeedIps(){
  const res = await fetch('/api/sonos_seed');
  const data = await res.json();
  const el = document.getElementById('seedIps');
  if (document.activeElement !== el) el.value = (data.seed_ips || []).join(', ');
}
async function saveSeedIps(){
  const el = document.getElementById('seedResult');
  el.textContent = 'Saving and looking for speakers...';
  const raw = document.getElementById('seedIps').value;
  const ips = raw.split(',').map(s => s.trim()).filter(Boolean);
  const res = await fetch('/api/sonos_seed', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({seed_ips: ips})});
  const data = await res.json();
  if (data.error) {
    el.textContent = 'Failed: ' + data.error;
  } else {
    el.textContent = 'Saved. Speakers found so far: ' + data.found
      + (data.ok ? '' : ' (a scan step hit an error -- see the log)');
  }
  refresh();
}
async function toggle(uid, enabled){
  await fetch('/api/speaker/' + uid + '/enabled', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({enabled})});
  refresh();
}
async function setVol(uid, volume){
  await fetch('/api/speaker/' + uid + '/volume', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({volume: parseInt(volume)})});
}
async function applyMasterVolume(){
  const el = document.getElementById('masterVolumeResult');
  const percent = parseInt(document.getElementById('masterVolume').value);
  el.textContent = 'Scaling everything to ' + percent + '%...';
  const res = await fetch('/api/master_volume', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({percent})});
  const data = await res.json();
  if (!data.ok) { el.textContent = 'Failed.'; return; }
  // slider deliberately stays put -- drag it back toward 100 to bring
  // everything back to where it was before you started turning it down
  // (the backend scales from a fixed baseline, not from whatever the
  // last press left things at, so this is always reversible)
  if (data.local_volume_percent !== undefined && data.local_volume_percent !== null && !document.getElementById('speakerVolumes')) {
    document.getElementById('localVolume').value = data.local_volume_percent;
    syncLocalVolume('slider');
  }
  el.textContent = 'Set to ' + percent + '% -- individual volumes below are updated.';
  refresh();
  loadLocalVolume();
}
function syncLocalGain(source){
  const slider = document.getElementById('localGain');
  const num = document.getElementById('localGainNum');
  if (source === 'slider') {
    num.value = slider.value;
  } else {
    let v = parseInt(num.value);
    if (isNaN(v)) return;
    v = Math.max(100, Math.min(500, v));
    slider.value = v;
  }
  document.getElementById('localGainWarning').style.display = (parseInt(slider.value) > 100) ? 'block' : 'none';
  paintRange(slider);
}
function syncLocalVolume(source){
  const slider = document.getElementById('localVolume');
  const num = document.getElementById('localVolumeNum');
  if (source === 'slider') {
    num.value = slider.value;
  } else {
    let v = parseInt(num.value);
    if (isNaN(v)) return;
    v = Math.max(0, Math.min(100, v));
    slider.value = v;
  }
  paintRange(slider);
}
async function setLocalVolume(){
  const v = document.getElementById('localVolume').value;
  let data = {};
  try {
    const res = await fetch('/api/local_volume', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({percent: parseInt(v)})});
    data = await res.json();
  } catch (e) {}
  localVolumeBusy = false;
  showLocalVolume(data);
}
async function setLocalGain(){
  const v = document.getElementById('localGain').value;
  await fetch('/api/local_gain', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({percent: parseInt(v)})});
}
let eqDebounce = null;
function setLocalEq(){
  const bass = parseInt(document.getElementById('eqBass').value);
  const mid = parseInt(document.getElementById('eqMid').value);
  const treble = parseInt(document.getElementById('eqTreble').value);
  document.getElementById('eqBassVal').textContent = bass + ' dB';
  document.getElementById('eqMidVal').textContent = mid + ' dB';
  document.getElementById('eqTrebleVal').textContent = treble + ' dB';
  const extreme = Math.max(Math.abs(bass), Math.abs(mid), Math.abs(treble)) > 6;
  document.getElementById('eqWarning').style.display = extreme ? 'block' : 'none';
  // debounce -- dragging a slider fires oninput continuously, no need
  // to POST every single intermediate value
  if (eqDebounce) clearTimeout(eqDebounce);
  eqDebounce = setTimeout(() => {
    fetch('/api/local_eq', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({bass, mid, treble})});
  }, 200);
}
function resetLocalEq(){
  document.getElementById('eqBass').value = 0;
  document.getElementById('eqMid').value = 0;
  document.getElementById('eqTreble').value = 0;
  setLocalEq();
}
async function loadDevices(){
  const res = await fetch('/api/devices');
  const data = await res.json();
  const list = document.getElementById('renderDeviceList');
  list.innerHTML = '';
  const configured = new Set(data.configured);
  data.devices.forEach(d => {
    const row = document.createElement('label');
    row.style.cssText = 'display:flex; align-items:center; gap:8px; font-weight:400; font-size:13px; padding:2px 0;';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.value = d.name;
    cb.checked = configured.has(d.name);
    cb.onchange = setDevice;
    row.appendChild(cb);
    row.appendChild(document.createTextNode(d.name));
    list.appendChild(row);
  });
  document.getElementById('statDevice').textContent = data.current.join(', ') || '—';
}
let localVolumeBusy = false;  // true while the slider is being dragged/typed in
async function loadLocalVolume(){
  // On Windows the slider is the speakers' own Windows volume, which can
  // also be changed in Windows' Sound settings -- keep it in step.
  if (localVolumeBusy) return;
  let data;
  try { data = await (await fetch('/api/local_volume')).json(); } catch (e) { return; }
  showLocalVolume(data);
}
function showLocalVolume(data){
  const note = document.getElementById('localVolumeNote');
  if (data.direct) {
    showSpeakerVolumes(data.speakers || []);
  } else if (data.percent !== null && data.percent !== undefined && !localVolumeBusy) {
    document.getElementById('localVolume').value = data.percent;
    syncLocalVolume('slider');
  }
  const muted = (data.speakers || []).filter(s => s.muted).map(s => s.name);
  let msg = '';
  if (data.error) msg = "Couldn't set it: " + data.error + '.';
  else if (data.direct && !(data.speakers || []).length) msg = 'Waiting for a PC speaker to start playing.';
  else if (muted.length) msg = muted.join(', ') + (muted.length > 1 ? ' are' : ' is') + ' muted in Windows. Moving its slider unmutes it.';
  note.textContent = msg;
  note.style.display = msg ? 'block' : 'none';
}
// Windows: one row per PC speaker in use, each its own Windows volume
function showSpeakerVolumes(speakers){
  const box = document.getElementById('speakerVolumes');
  if (!box) return;
  const names = speakers.map(s => s.name).join('|');
  if (box.dataset.names !== names) {
    box.dataset.names = names;
    box.innerHTML = '';
    speakers.forEach(s => {
      const row = document.createElement('div');
      const label = document.createElement('div');
      label.style.cssText = 'font-size:13px; color:#aaa; margin-bottom:2px;';
      label.textContent = s.name + (s.adjustable === false
        ? " (Windows can't change this one's volume, so PC2Sonos does; the device's own knob still works too)" : '');
      const line = document.createElement('div');
      line.style.cssText = 'display:flex; align-items:center; gap:10px; flex-wrap:wrap;';
      const slider = document.createElement('input');
      slider.type = 'range'; slider.min = 0; slider.max = 100; slider.step = 1;
      slider.style.cssText = 'flex:1; min-width:150px;';
      const num = document.createElement('input');
      num.type = 'number'; num.min = 0; num.max = 100; num.step = 1;
      num.style.cssText = 'width:70px; padding:4px; background:#111; color:#eee; border:1px solid #333; border-radius:6px;';
      const pct = document.createElement('span'); pct.textContent = '%';
      slider.oninput = () => { row.dataset.busy = '1'; num.value = slider.value; paintRange(slider); };
      num.oninput = () => {
        row.dataset.busy = '1';
        let v = parseInt(num.value); if (isNaN(v)) return;
        slider.value = Math.max(0, Math.min(100, v)); paintRange(slider);
      };
      const send = async () => {
        let data = {};
        try {
          const res = await fetch('/api/local_volume', {method:'POST', headers:{'Content-Type':'application/json'},
            body: JSON.stringify({name: s.name, percent: parseInt(slider.value)})});
          data = await res.json();
        } catch (e) {}
        delete row.dataset.busy;
        showLocalVolume(data);
      };
      slider.onchange = send; num.onchange = send;
      line.append(slider, num, pct);
      row.append(label, line);
      row.dataset.name = s.name;
      box.appendChild(row);
    });
  }
  speakers.forEach(s => {
    const row = Array.from(box.children).find(r => r.dataset.name === s.name);
    if (!row || row.dataset.busy) return;
    const [slider, num] = row.querySelectorAll('input');
    slider.value = s.percent; num.value = s.percent; paintRange(slider);
  });
}
async function setDevice(){
  const list = document.getElementById('renderDeviceList');
  const devices = Array.from(list.querySelectorAll('input[type=checkbox]:checked')).map(cb => cb.value);
  await fetch('/api/render_device', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({devices})});
  setTimeout(loadDevices, 300);  // pick up the resolved name(s) once the new session(s) open
}
async function loadAudioSessions(){
  const res = await fetch('/api/audio_sessions');
  const data = await res.json();
  const selected = new Set(data.mode === 'apps' ? data.targets : []);
  const list = document.getElementById('captureAppList');
  list.innerHTML = '';
  // PC2Sonos's own session is its PC speaker output, never a source
  const sessions = data.sessions.filter(s => s.name.toLowerCase() !== 'pc2sonos.exe');
  if (!sessions.length) {
    const empty = document.createElement('div');
    empty.style.cssText = 'font-size:12px; color:#888; padding:2px 0;';
    empty.textContent = 'No apps have played sound yet. Play something, then press Refresh.';
    list.appendChild(empty);
  }
  sessions.forEach(s => {
    const row = document.createElement('label');
    row.style.cssText = 'display:flex; align-items:center; gap:8px; font-weight:400; font-size:13px; padding:2px 0;';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.value = s.name;
    cb.checked = selected.has(s.name);
    cb.onchange = setCaptureSource;
    row.appendChild(cb);
    row.appendChild(document.createTextNode(s.name));
    list.appendChild(row);
  });
  const wholeCb = document.getElementById('captureWholeSystem');
  wholeCb.checked = selected.size === 0;
}
function onWholeSystemToggle(){
  const wholeCb = document.getElementById('captureWholeSystem');
  const list = document.getElementById('captureAppList');
  const anyApp = list.querySelector('input[type=checkbox]:checked');
  if (!wholeCb.checked && !anyApp) {
    // unticking it with no app picked would send nothing: stay on whole
    // system and point at the list instead
    wholeCb.checked = true;
    document.getElementById('captureSourceResult').textContent = 'Tick one or more apps below to send only those.';
    return;
  }
  if (wholeCb.checked) {
    list.querySelectorAll('input[type=checkbox]').forEach(cb => cb.checked = false);
  }
  setCaptureSource();
}
async function setCaptureSource(){
  const el = document.getElementById('captureSourceResult');
  const wholeCb = document.getElementById('captureWholeSystem');
  const list = document.getElementById('captureAppList');
  const checked = Array.from(list.querySelectorAll('input[type=checkbox]:checked')).map(cb => cb.value);
  wholeCb.checked = checked.length === 0;  // picking an app turns off "whole system"; unpicking the last turns it back on
  const targets = checked;
  el.textContent = 'Switching...';
  const res = await fetch('/api/capture_source', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({mode: targets.length ? 'apps' : 'system', targets})});
  const data = await res.json();
  el.textContent = data.ok
    ? (targets.length ? ('Now mixing ' + targets.join(', ') + ' into the Sonos stream.') : 'Now capturing the whole system again.')
    : ('Failed: ' + data.error);
}
async function loadExternalInputDevices(){
  const res = await fetch('/api/external_input_devices');
  const data = await res.json();
  const sel = document.getElementById('externalInputDevice');
  const previous = sel.value;
  sel.innerHTML = '';
  data.devices.forEach(d => {
    const opt = document.createElement('option');
    opt.value = d.name;
    opt.textContent = d.name;
    sel.appendChild(opt);
  });
  if (previous) sel.value = previous;
}
async function uploadAndPlayFile(){
  const input = document.getElementById('fileUploadInput');
  const el = document.getElementById('filePlaybackStatus');
  if (!input.files.length) { el.textContent = 'Choose a file first.'; return; }
  el.textContent = 'Uploading...';
  const fd = new FormData();
  fd.append('file', input.files[0]);
  const upRes = await fetch('/api/upload_file', {method:'POST', body: fd});
  const upData = await upRes.json();
  if (!upData.ok) { el.textContent = 'Upload failed: ' + upData.error; return; }
  el.textContent = 'Starting playback...';
  const playRes = await fetch('/api/play_file', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({filename: upData.filename})});
  const playData = await playRes.json();
  if (!playData.ok) el.textContent = 'Failed: ' + playData.error;
}
async function stopFilePlayback(){
  await fetch('/api/stop_file', {method:'POST'});
}
async function startExternalInput(){
  const sel = document.getElementById('externalInputDevice');
  const el = document.getElementById('externalInputStatus');
  if (!sel.value) { el.textContent = 'No real input device found.'; return; }
  const res = await fetch('/api/external_input', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({device: sel.value})});
  const data = await res.json();
  if (!data.ok) el.textContent = 'Failed: ' + data.error;
}
async function stopExternalInput(){
  await fetch('/api/external_input/stop', {method:'POST'});
}
function _fmtPlaybackTime(s){
  s = Math.max(0, Math.round(s || 0));
  return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
}
async function pollAltSourceStatus(){
  try {
    const res = await fetch('/api/alt_source_status');
    const data = await res.json();
    const fEl = document.getElementById('filePlaybackStatus');
    if (data.file.playing) {
      fEl.textContent = 'Playing: ' + data.file.filename + ' (' +
        _fmtPlaybackTime(data.file.position_s) + ' / ' + _fmtPlaybackTime(data.file.duration_s) + ')';
    } else if (fEl.textContent.startsWith('Playing:') || fEl.textContent === 'Starting playback...') {
      fEl.textContent = 'Stopped.';
    }
    document.getElementById('externalInputStatus').textContent =
      data.external.active ? ('Capturing: ' + data.external.device) : '';
  } catch (e) {}
}
let _captureMethodBusy = false;
function showCaptureMethodStatus(d){
  const el = document.getElementById('captureMethodStatus');
  const c = d.capture || {};
  const rate = c.rate ? (' at ' + (c.rate / 1000) + ' kHz') : '';
  el.style.color = '#888';
  if (!c.method) {
    el.textContent = 'Not capturing yet (waiting for the virtual cable).';
  } else if (c.method === 'apps') {
    el.textContent = 'Currently mixing selected apps (see Audio source above), which is separate from this setting.';
  } else if (c.method === 'loopback') {
    el.textContent = 'In use: loopback capture' + rate + '.';
  } else if (c.method === 'process') {
    el.textContent = 'Windows returned silence from the virtual cable, so all programs are being captured directly instead' + rate + '. The microphone is not used.';
  } else if (c.fallback_reason) {
    el.style.color = '#e0a030';
    el.textContent = 'Loopback could not be used (' + c.fallback_reason + '), so the recording device is in use instead' + rate + '. Windows will show the mic as in use.';
  } else {
    el.textContent = 'In use: recording device' + rate + '. Windows will show the mic as in use.';
  }
}
async function loadCaptureMethod(){
  try {
    const res = await fetch('/api/capture_method');
    const d = await res.json();
    const block = document.getElementById('captureMethodBlock');
    if (!d.supported) { block.style.display = 'none'; return; }
    block.style.display = 'block';
    if (!_captureMethodBusy) document.getElementById('captureMethod').value = d.configured;
    if (!_captureMethodBusy) showCaptureMethodStatus(d);
  } catch (e) {}
}
async function setCaptureMethod(){
  const sel = document.getElementById('captureMethod');
  const el = document.getElementById('captureMethodStatus');
  _captureMethodBusy = true;
  sel.disabled = true;
  el.style.color = '#888';
  el.textContent = 'Switching... your Sonos speakers may reconnect for a few seconds.';
  try {
    const res = await fetch('/api/capture_method', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({method: sel.value})});
    const d = await res.json();
    if (d.ok) { showCaptureMethodStatus(d); } else { el.textContent = 'Failed: ' + d.error; }
  } catch (e) {
    el.textContent = 'Failed: ' + e;
  } finally {
    sel.disabled = false;
    _captureMethodBusy = false;
  }
}
function exportDiag(){
  document.getElementById('diagModal').classList.add('show');
}
if (new URLSearchParams(location.search).get('diag') === '1') exportDiag();
function cancelExportDiag(){
  document.getElementById('diagModal').classList.remove('show');
}
async function confirmExportDiag(){
  const note = document.getElementById('diagNote').value.trim();
  const email = document.getElementById('diagEmail').value.trim();
  if (email && !/^[^ @]+@[^ @]+[.][^ @]+$/.test(email)) {
    alert("That email address doesn't look right. Fix it or leave it blank.");
    return;
  }
  document.getElementById('diagModal').classList.remove('show');
  const el = document.getElementById('diagResult');
  el.textContent = 'Generating...';
  try {
    const res = await fetch('/api/diagnostics', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({note: note, email: email})});
    const data = await res.json();
    if (data.ok && data.sent) {
      el.textContent = 'Sent! The diagnostics were emailed to the developer. A copy is saved at ' + data.path + '.';
    } else if (data.ok) {
      el.innerHTML = '';
      const subj = encodeURIComponent('PC2Sonos Diagnostics');
      const body = encodeURIComponent('Attach the file ' + data.filename + ' (saved at ' + data.path + ').')
                   + '%0A%0AWhat is not working:%0A';
      const to = encodeURIComponent(data.email);
      const mk = (href, text, newTab) => {
        const a = document.createElement('a');
        a.href = href; a.textContent = text; a.style.marginRight = '14px';
        if (newTab) { a.target = '_blank'; a.rel = 'noopener'; }
        return a;
      };
      const msg = document.createElement('div');
      msg.textContent = "Couldn't send it automatically (" + (data.send_error || 'unknown') + "). Saved " + data.path + ' (a folder window should show it). Send that file to ' +
                        data.email + ' using any of these:';
      const links = document.createElement('div');
      links.style.marginTop = '6px';
      links.append(
        mk('/api/diagnostics/download/' + encodeURIComponent(data.filename), 'Download the file'),
        mk('https://mail.google.com/mail/?view=cm&to=' + to + '&su=' + subj + '&body=' + body, 'Write it in Gmail', true),
        mk('mailto:' + data.email + '?subject=' + subj + '&body=' + body, 'Open my email app'));
      el.append(msg, links);
    } else {
      el.textContent = 'Failed: ' + data.error;
    }
  } catch (e) {
    el.textContent = 'Failed: ' + e;
  }
}
function goDonate(){
  window.open('{{donate_url}}', '_blank');
  document.getElementById('donateModal').classList.remove('show');
}
async function dismissDonate(donated){
  document.getElementById('donateModal').classList.remove('show');
  await fetch('/api/donate/dismiss', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({donated})});
}
async function checkDonatePrompt(){
  const res = await fetch('/api/donate/status');
  const s = await res.json();
  if (s.should_prompt) {
    document.getElementById('donateModal').classList.add('show');
  }
}
let _platformAction = null;
async function checkPlatform(){
  // Only shows when something is wrong or degraded.
  try {
    const res = await fetch('/api/platform_status');
    const s = await res.json();
    const banner = document.getElementById('platformBanner');
    const text = document.getElementById('platformText');
    const btn = document.getElementById('platformButton');
    banner.classList.remove('banner-warn');
    if (s.platform === 'linux') {
      // only when something is wrong: our virtual output couldn't be made
      banner.classList.add('banner-warn');
      text.textContent = 'PC2Sonos cannot reach the sound server, so it has nothing to capture. Check that PulseAudio or PipeWire (pipewire-pulse) is running and that pulseaudio-utils is installed.';
      btn.style.display = 'none';
      banner.style.display = s.capture_device_present ? 'none' : 'block';
      return;
    }
    // Windows: nothing to say while loopback is working. The one case
    // worth a banner is loopback having quietly fallen back to the
    // recording device, because that brings back the microphone
    // indicator this app otherwise no longer causes -- explain it,
    // rather than leaving the person to wonder why it's lit again.
    const c = s.capture || {};
    if (s.platform === 'win32' && c.configured === 'loopback' && c.method === 'recording' && c.fallback_reason) {
      banner.classList.add('banner-warn');
      text.textContent = `PC2Sonos couldn't use loopback capture (${c.fallback_reason}), so it is reading the virtual cable as a recording device instead. Audio works normally, but Windows will show the microphone as in use while PC2Sonos runs. That is the cable, not your real microphone.`;
      btn.style.display = 'none';
      banner.style.display = 'block';
    } else {
      banner.style.display = 'none';
    }
  } catch (e) {}
}
function platformAction(){ if (_platformAction) _platformAction(); }
let _updateDownloadUrl = null;
let _updatePoll = null;
function addInline(parent, str){
  // just enough markdown for release notes -- **bold**, `code`, [text](https://link)
  // -- built with DOM calls (never innerHTML), so nothing in the notes can
  // inject markup into the dashboard
  let i = 0;
  while (i < str.length) {
    let next = -1, kind = '';
    for (const [pos, k] of [[str.indexOf('**', i), 'b'], [str.indexOf('`', i), 'c'], [str.indexOf('[', i), 'l']]) {
      if (pos !== -1 && (next === -1 || pos < next)) { next = pos; kind = k; }
    }
    if (next === -1) { parent.appendChild(document.createTextNode(str.slice(i))); return; }
    if (next > i) parent.appendChild(document.createTextNode(str.slice(i, next)));
    if (kind === 'b') {
      const end = str.indexOf('**', next + 2);
      if (end === -1) { parent.appendChild(document.createTextNode(str.slice(next))); return; }
      const el = document.createElement('strong');
      el.textContent = str.slice(next + 2, end);
      parent.appendChild(el);
      i = end + 2;
    } else if (kind === 'c') {
      const end = str.indexOf('`', next + 1);
      if (end === -1) { parent.appendChild(document.createTextNode(str.slice(next))); return; }
      const el = document.createElement('code');
      el.textContent = str.slice(next + 1, end);
      parent.appendChild(el);
      i = end + 1;
    } else {
      const close = str.indexOf('](', next);
      const end = close === -1 ? -1 : str.indexOf(')', close + 2);
      const url = end === -1 ? '' : str.slice(close + 2, end);
      if (end === -1 || !(url.startsWith('https://') || url.startsWith('http://'))) {
        parent.appendChild(document.createTextNode('['));
        i = next + 1;
        continue;
      }
      const a = document.createElement('a');
      a.textContent = str.slice(next + 1, close);
      a.href = url;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      parent.appendChild(a);
      i = end + 1;
    }
  }
}
function renderNotes(box, text){
  box.textContent = '';
  let list = null;
  for (const raw of String(text || '').split(String.fromCharCode(10))) {
    const line = raw.split(String.fromCharCode(13)).join('').trim();
    if (!line) { list = null; continue; }
    if (line.startsWith('- ') || line.startsWith('* ')) {
      if (!list) { list = document.createElement('ul'); box.appendChild(list); }
      const li = document.createElement('li');
      addInline(li, line.slice(2));
      list.appendChild(li);
      continue;
    }
    list = null;
    const p = document.createElement('p');
    let h = line;
    while (h.startsWith('#')) h = h.slice(1);
    h = h.trim();
    if (h !== line) {
      const strong = document.createElement('strong');
      addInline(strong, h);
      p.appendChild(strong);
    } else {
      addInline(p, line);
    }
    box.appendChild(p);
  }
}
async function checkUpdate(){
  // Polls OUR OWN local /api/update_status, not GitHub -- the one real
  // GitHub request already happened once at startup (see updater.py).
  // This just waits for that background result to land, then stops.
  try {
    const res = await fetch('/api/update_status');
    const s = await res.json();
    if (s.checked) {
      if (_updatePoll) clearInterval(_updatePoll);
      if (s.update_available) {
        _updateDownloadUrl = s.download_url;
        document.getElementById('updateText').textContent =
          'PC2Sonos ' + s.latest_version + ' is available — you have ' + s.current_version + '.';
        document.getElementById('updateBanner').style.display = 'block';
        // the changelog stays one click away for as long as an update is
        // pending -- reading it doesn't require downloading anything, so it
        // can inform the decision to update rather than come after it
        if (s.notes) {
          document.getElementById('updateNotesVersion').textContent = s.latest_version;
          const body = document.getElementById('updateNotesBody');
          renderNotes(body, s.notes);
          if (s.release_url && s.release_url.startsWith('https://')) {
            const p = document.createElement('p');
            const a = document.createElement('a');
            a.textContent = 'Open the full release page';
            a.href = s.release_url;
            a.target = '_blank';
            a.rel = 'noopener noreferrer';
            p.appendChild(a);
            body.appendChild(p);
          }
          document.getElementById('updateNotes').style.display = 'block';
        }
      }
    }
  } catch (e) {
    // a transient fetch hiccup shouldn't permanently give up -- just try
    // again on the next tick instead of clearing the interval here
  }
}
function downloadUpdate(){
  if (_updateDownloadUrl) window.open(_updateDownloadUrl, '_blank');
}
async function loadLevel(){
  try {
    const res = await fetch('/api/level');
    const data = await res.json();
    document.getElementById('levelFill').style.width = data.level + '%';
  } catch (e) {}
}
async function loadDefaultOutput(extra){
  try {
    const res = await fetch('/api/default_output', extra || {});
    const d = await res.json();
    if (!d.ok) { document.getElementById('defaultOutputResult').textContent = 'Failed: ' + (d.error || 'unknown error'); return d; }
    const now = document.getElementById('defaultOutputNow');
    now.textContent = '';
    now.append('Windows is currently playing to: ');
    const b = document.createElement('b'); b.textContent = d.current || 'unknown'; now.appendChild(b);
    now.append(d.is_cable ? ' (correct)' : ' (not PC2Sonos)');
    now.style.color = d.is_cable ? '#7fd17f' : '#f0b050';
    document.getElementById('manageDefaultOutput').checked = d.manage;
    return d;
  } catch (e) {}
}
async function revertDefaultOutput(){
  const el = document.getElementById('defaultOutputResult');
  el.textContent = 'Switching...';
  const d = await loadDefaultOutput({method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({revert: true})});
  if (d && d.ok) el.textContent = d.message || 'Done.';
}
async function setManageDefaultOutput(){
  const manage = document.getElementById('manageDefaultOutput').checked;
  await loadDefaultOutput({method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({manage})});
  document.getElementById('defaultOutputResult').textContent = manage
    ? 'PC2Sonos will set itself as the default output each time it starts.'
    : 'PC2Sonos will leave your default output alone when it starts.';
}
let _streamQuality = 'compressed';
async function loadStreamQuality(){
  const res = await fetch('/api/stream_quality');
  const data = await res.json();
  _streamQuality = data.quality;
  document.getElementById('streamQuality').value = data.quality;
}
async function setStreamQuality(){
  const el = document.getElementById('streamQualityResult');
  const quality = document.getElementById('streamQuality').value;
  el.textContent = 'Applying -- Sonos speakers will briefly reconnect...';
  const res = await fetch('/api/stream_quality', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({quality})});
  const data = await res.json();
  if (data.ok) _streamQuality = quality;
  el.textContent = data.ok ? 'Applied.' : ('Failed: ' + (data.error || 'unknown error'));
}
let sleepCountdownInterval = null;
let sleepRemainingSeconds = null;
function formatMMSS(totalSeconds){
  const m = Math.floor(totalSeconds / 60), s = totalSeconds % 60;
  return m + ':' + String(s).padStart(2, '0');
}
function renderSleepStatus(){
  const el = document.getElementById('sleepTimerStatus');
  const cancelBtn = document.getElementById('cancelSleepBtn');
  if (sleepRemainingSeconds === null) {
    el.textContent = '';
    cancelBtn.style.display = 'none';
    return;
  }
  el.textContent = 'Stopping Sonos playback in ' + formatMMSS(sleepRemainingSeconds) + '...';
  cancelBtn.style.display = 'inline-block';
}
function tickSleepCountdown(){
  if (sleepRemainingSeconds === null) return;
  sleepRemainingSeconds = Math.max(0, sleepRemainingSeconds - 1);
  renderSleepStatus();
  if (sleepRemainingSeconds === 0) {
    clearInterval(sleepCountdownInterval);
    sleepCountdownInterval = null;
    sleepRemainingSeconds = null;
    setTimeout(refresh, 1500);  // give the backend a moment to actually stop things, then reflect it
  }
}
function armSleepCountdown(remainingSeconds){
  sleepRemainingSeconds = remainingSeconds;
  if (sleepCountdownInterval) clearInterval(sleepCountdownInterval);
  sleepCountdownInterval = remainingSeconds === null ? null : setInterval(tickSleepCountdown, 1000);
  renderSleepStatus();
}
async function startSleepTimer(){
  const minutes = parseInt(document.getElementById('sleepMinutes').value);
  const res = await fetch('/api/sleep_timer', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({minutes})});
  const data = await res.json();
  armSleepCountdown(data.remaining_seconds);
}
async function cancelSleepTimer(){
  await fetch('/api/sleep_timer', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({minutes: 0})});
  armSleepCountdown(null);
}
async function loadSleepTimer(){
  const res = await fetch('/api/sleep_timer');
  const data = await res.json();
  armSleepCountdown(data.active ? data.remaining_seconds : null);
}
async function loadNowPlaying(){
  const el = document.getElementById('nowPlayingText');
  try {
    const res = await fetch('/api/now_playing');
    const data = await res.json();
    if (!data.available || !data.playing) { el.style.display = 'none'; return; }
    el.textContent = '♪ Now playing: ' + data.title + (data.artist ? ' — ' + data.artist : '');
    el.style.display = 'block';
  } catch (e) { el.style.display = 'none'; }
}
refresh();
loadDevices();
loadAudioSessions();
loadExternalInputDevices();
pollAltSourceStatus();
setInterval(pollAltSourceStatus, 1000);
loadCaptureMethod();
setInterval(loadCaptureMethod, 5000);
loadSeedIps();
loadStreamQuality();
loadDefaultOutput();
setInterval(loadDefaultOutput, 5000);
loadSleepTimer();
loadNowPlaying();
setInterval(loadNowPlaying, 4000);
checkDonatePrompt();
checkUpdate();
checkPlatform();
setInterval(checkPlatform, 5000);
loadLocalVolume();
setInterval(loadLocalVolume, 3000);
syncLocalVolume('slider');
syncLocalGain('slider');  // shows the warning immediately if the saved boost is already past 100%
setLocalEq();  // shows the warning immediately if a saved EQ band is already past +/-6dB
_updatePoll = setInterval(checkUpdate, 3000);
setInterval(refresh, 4000);
setInterval(loadLevel, 300);

let _partyBusy = false;
function partyLbl(){
  document.getElementById('partyMinVal').textContent = document.getElementById('partyMin').value;
  document.getElementById('partyMaxVal').textContent = document.getElementById('partyMax').value;
  document.getElementById('partyFullVal').textContent = document.getElementById('partyFull').value;
  document.getElementById('partyBoostVal').textContent = document.getElementById('partyBoost').value;
  document.getElementById('partyMark').style.left = document.getElementById('partyFull').value + '%';
}
async function loadPartyMics(selected){
  const sel = document.getElementById('partyMic');
  try {
    const r = await (await fetch('/api/party/mics')).json();
    sel.innerHTML = '';
    const d = document.createElement('option'); d.value = ''; d.textContent = 'Default microphone'; sel.appendChild(d);
    r.mics.forEach(m => { const o = document.createElement('option'); o.value = m; o.textContent = m; sel.appendChild(o); });
    sel.value = selected || '';
  } catch (e) {}
}
async function loadParty(first){
  if (_partyBusy) return;
  try {
    const d = await (await fetch('/api/party')).json();
    if (first) {
      document.getElementById('partyMin').value = d.min_pct;
      document.getElementById('partyMax').value = d.max_pct;
      document.getElementById('partyFull').value = d.full_level;
      document.getElementById('partyBoost').value = d.boost_db;
      document.getElementById('partyDist').value = d.distance_ft;
      ['partyMin','partyMax','partyFull','partyBoost'].forEach(i => paintRange(document.getElementById(i)));
      partyLbl();
      await loadPartyMics(d.mic);
    }
    document.getElementById('partyDistNote').textContent = d.total_boost_db > 0 ? ('→ boosting +' + d.total_boost_db + ' dB') : '';
    document.getElementById('partyOn').checked = d.active;
    document.getElementById('partyFill').style.width = d.level + '%';
    document.getElementById('partyStatus').textContent = d.error
      ? ("Couldn't use the microphone: " + d.error + " (check Windows' microphone privacy settings)")
      : d.active ? ('Listening to ' + (d.device || 'microphone') + ' • volume ' + d.volume_pct + '%') : 'Off';
  } catch (e) {}
}
async function toggleParty(){
  _partyBusy = true;
  try {
    await fetch('/api/party', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({enabled: document.getElementById('partyOn').checked})});
  } finally { _partyBusy = false; }
  loadParty(false);
}
async function saveParty(){
  const body = {mic: document.getElementById('partyMic').value,
                min_pct: +document.getElementById('partyMin').value,
                max_pct: +document.getElementById('partyMax').value,
                full_level: +document.getElementById('partyFull').value,
                boost_db: +document.getElementById('partyBoost').value,
                distance_ft: +document.getElementById('partyDist').value};
  await fetch('/api/party', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
}
loadParty(true);
setInterval(() => loadParty(false), 1000);
</script>
<!--X16:end-->
</body>
</html>
"""


import extras
import extras_ui
app.register_blueprint(extras.bp)
DASHBOARD_HTML = extras_ui.inject(DASHBOARD_HTML)


@app.route("/")
def dashboard():
    page = render_template_string(
        DASHBOARD_HTML, delay=config["local_delay_ms"], donate_url=DONATE_URL,
        local_volume_percent=_get_local_volume()["percent"] or 0,
        direct_speaker_volume=_direct_speaker_volume(),
        local_gain_percent=round(max(1.0, config.get("local_render_gain", 1.0)) * 100),
        eq_bass_db=round(config.get("local_eq_bass_db", 0.0)),
        eq_mid_db=round(config.get("local_eq_mid_db", 0.0)),
        eq_treble_db=round(config.get("local_eq_treble_db", 0.0)),
        version=VERSION)
    return _linux_wording(page) if sys.platform.startswith("linux") else page


# (Windows wording, Linux wording) pairs applied to the dashboard on
# Linux only. test_linux.py checks every left-hand side is still on the page.
_LINUX_WORDING = (
    ("Windows sound output", "Sound output"),
    ("PC2Sonos needs Windows' default output set to its virtual cable.",
     "PC2Sonos needs the computer's default output set to its own virtual output, named PC2Sonos."),
    ("Windows is currently playing to: ", "Sound is currently going to: "),
    ("including PC2Sonos's own VB-Cable", "including PC2Sonos's own"),
    ("and Windows' volume up", "and the system volume up"),
    ("In Windows, open Settings &gt; System &gt; Sound &gt; your microphone &gt; Properties and raise "
     "<b>Input volume</b> to 100, and turn on <b>Microphone Boost</b> under Additional device "
     "properties &gt; Levels if it's there.",
     "Raise your microphone's input volume to 100% in your system's sound settings."),
    ("check Windows' microphone privacy settings", "check the microphone in your sound settings"),
    # picking individual apps is Windows-only
    ('<div class="adv-section">\n      <div style="display:flex; align-items:center; justify-content:space-between;">\n'
     '        <label style="margin-bottom:0;">Audio source',
     '<div class="adv-section" id="appSourceBlock">\n      <div style="display:flex; align-items:center; justify-content:space-between;">\n'
     '        <label style="margin-bottom:0;">Audio source'),
    ("</head>", "<style>#appSourceBlock{display:none}</style></head>"),
)


def _linux_wording(page):
    for windows, linux in _LINUX_WORDING:
        page = page.replace(windows, linux)
    return page


def _should_prompt_donation():
    if config.get("donated"):
        return False
    last = config.get("last_donate_prompt_at", 0) or 0
    return (time.time() - last) >= DONATE_PROMPT_INTERVAL_SECONDS


@app.route("/api/donate/status")
def api_donate_status():
    should_prompt = _should_prompt_donation()
    if should_prompt:
        # mark as shown now, not just on dismiss -- so reloading the page
        # (the dashboard polls this on every load) doesn't re-show it in
        # a loop before the user has a chance to click anything
        config["last_donate_prompt_at"] = time.time()
        save_config(config)
    return jsonify({"should_prompt": should_prompt, "donated": bool(config.get("donated"))})


@app.route("/api/donate/dismiss", methods=["POST"])
def api_donate_dismiss():
    data = request.get_json(force=True)
    config["last_donate_prompt_at"] = time.time()
    if data.get("donated"):
        config["donated"] = True
    save_config(config)
    return jsonify({"ok": True})


@app.route("/api/speakers")
def api_speakers():
    return jsonify(speaker_mgr.list())


@app.route("/api/speaker/<uid>/enabled", methods=["POST"])
def api_set_enabled(uid):
    data = request.get_json(force=True)
    # IMPORTANT: never use request.url_root here. The dashboard is often
    # opened via http://127.0.0.1:<port>/ (or "localhost"), and that host
    # is only meaningful on THIS PC -- a Sonos speaker is a separate
    # physical device, and "127.0.0.1" on ITS end means itself, not us.
    # Sonos would then try to fetch the stream from its own loopback and
    # fail with "unable to connect". Always build the URL from this PC's
    # real LAN IP instead, regardless of how the dashboard was reached.
    base_url = f"http://{get_lan_ip()}:{config['http_port']}"
    speaker_mgr.set_enabled(uid, bool(data.get("enabled")), base_url)
    return jsonify({"ok": True})


@app.route("/api/speaker/<uid>/reclaim", methods=["POST"])
def api_reclaim_speaker(uid):
    """Switch a speaker that went to its TV input (or another source) back
    to PC audio. Same LAN-IP rule as api_set_enabled."""
    base_url = f"http://{get_lan_ip()}:{config['http_port']}"
    if not speaker_mgr.reclaim(uid, base_url):
        return jsonify({"ok": False, "error": "unknown speaker"}), 404
    return jsonify({"ok": True})


@app.route("/api/take_over", methods=["POST"])
def api_take_over():
    """Put every switched-on speaker back on PC audio in one press. Only the
    speakers: the PC's own sound settings are left as they are."""
    base_url = f"http://{get_lan_ip()}:{config['http_port']}"
    names = speaker_mgr.reclaim_all(base_url)
    return jsonify({"ok": bool(names), "speakers": names})


@app.route("/api/sonos_seed", methods=["GET", "POST"])
def api_sonos_seed():
    """Manual speaker IPs for when the speakers are on a subnet SSDP
    multicast can't cross (e.g. an IoT VLAN). Saving triggers an
    immediate rediscover so the user sees the result without waiting for
    the 15s loop."""
    if request.method == "GET":
        return jsonify({"seed_ips": config.get("sonos_seed_ips", [])})
    data = request.get_json(force=True)
    ips = data.get("seed_ips", [])
    if not isinstance(ips, list):
        return jsonify({"ok": False, "error": "seed_ips must be a list"}), 400
    config["sonos_seed_ips"] = [str(ip).strip() for ip in ips if str(ip).strip()]
    save_config(config)
    # rediscover() swallows its own errors and reports success/failure via
    # its return value -- pass that straight through rather than always
    # claiming ok
    ok = speaker_mgr.rediscover()
    return jsonify({"ok": ok, "found": len(speaker_mgr.list())})


@app.route("/api/rescan", methods=["POST"])
def api_rescan():
    """One immediate discovery pass. Useful in auto mode (skip the wait
    for the next 15s tick) and required in on_demand mode (the background
    loop is idle until asked)."""
    ok = speaker_mgr.request_rescan()
    return jsonify({"ok": ok, "found": len(speaker_mgr.list())})


@app.route("/api/default_speaker", methods=["POST"])
def api_default_speaker():
    """Pin the speaker PC2Sonos streams to immediately at launch (by its
    current IP), or clear it with {"uid": null}."""
    data = request.get_json(force=True)
    uid = data.get("uid")
    if speaker_mgr.set_default_speaker(uid):
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "no known IP for that speaker yet"}), 400


@app.route("/api/speaker/<uid>/volume", methods=["POST"])
def api_set_volume(uid):
    data = request.get_json(force=True)
    speaker_mgr.set_volume(uid, data.get("volume", 50))
    return jsonify({"ok": True})


@app.route("/api/master_volume", methods=["POST"])
def api_master_volume():
    """Scale every enabled Sonos speaker's volume AND the PC speaker volume
    together, relative to a fixed baseline -- whatever they were set to the
    last time this slider sat at 100% -- rather than to whatever they
    currently are. Scaling from the live current values (the old behavior)
    compounds on every press (50% twice lands on 25%, not back to the first
    50%) and can never be undone by sliding back up. Moving the slider back
    to 100 restores the baseline exactly, and that restored state becomes
    the new baseline for next time.

    0-500% for Sonos speakers -- no hardware risk there, Sonos enforces
    its own 100% ceiling per speaker regardless of scale. Each PC speaker's
    volume scales the same way, capped at 100% (a plain volume, no boost).
    The PC BOOST (Advanced) is not touched at all -- it is the one
    setting that can stress speakers, so nothing that gets dragged around
    casually is allowed to move it; an earlier version that scaled it
    pushed a real boost to its 500% ceiling from a single press."""
    data = request.get_json(force=True)
    percent = max(0, min(500, int(data.get("percent", 100))))
    return jsonify({"ok": True, "local_volume_percent": apply_master_percent(percent)})


def apply_master_percent(percent):
    """The overall-volume scaling behind the "Scale everything together"
    slider, also used by Party Mode. Returns the new PC-speaker percent."""
    global _master_volume_baseline
    percent = max(0, min(500, int(percent)))
    with _master_volume_lock:
        if _master_volume_baseline is None:
            _master_volume_baseline = {
                "speakers": {s["uid"]: s["volume"] for s in speaker_mgr.list() if s["enabled"]},
                "local_volume_percent": _get_local_volume()["percent"],
                # direct (Windows): each PC speaker's own Windows volume
                "local_volumes": {s["name"]: s["percent"] for s in _get_local_volume()["speakers"]},
            }

        scale = percent / 100.0
        # PC speakers go up as well as down now (each capped at 100%): their
        # volume is a plain volume, and the boost is never touched here. Down
        # only used to leave the slider looking broken when dragged up.
        volume_scale = scale
        for uid, base_volume in _master_volume_baseline["speakers"].items():
            speaker_mgr.set_volume(uid, round(base_volume * scale))
        new_volume_percent = None
        if _master_volume_baseline["local_volumes"]:
            for name, base in _master_volume_baseline["local_volumes"].items():
                pct = max(0, min(100, round(base * volume_scale)))
                _set_local_volume(pct, name)
                if new_volume_percent is None:
                    new_volume_percent = pct
        elif _master_volume_baseline["local_volume_percent"] is not None:
            new_volume_percent = max(0, min(100, round(_master_volume_baseline["local_volume_percent"] * volume_scale)))
            _set_local_volume(new_volume_percent)

        if percent == 100:
            _master_volume_baseline = None

    return new_volume_percent


import party_mode
party_mode.set_apply(apply_master_percent)


@app.route("/api/party", methods=["GET", "POST"])
def api_party():
    """Party Mode (party_mode.py): GET = status + settings; POST = change
    settings and/or switch it on/off. Always off after a restart."""
    if request.method == "POST":
        data = request.get_json(force=True)
        for key, lo, hi in (("party_min_pct", 10, 300), ("party_max_pct", 10, 300),
                            ("party_full_level", 10, 95), ("party_boost_db", 0, 30),
                            ("party_distance_ft", 1, 100)):
            if {"party_boost_db": "boost_db", "party_distance_ft": "distance_ft"}.get(key, key) in data:
                config[key] = max(lo, min(hi, int(data[{"party_boost_db": "boost_db", "party_distance_ft": "distance_ft"}.get(key, key)])))
        if config["party_max_pct"] < config["party_min_pct"]:
            config["party_max_pct"] = config["party_min_pct"]
        if "mic" in data:
            config["party_mic"] = str(data["mic"])[:200]
        save_config(config)
        if "enabled" in data:
            if data["enabled"]:
                party_mode.start()
            else:
                party_mode.stop()
    st = party_mode.get_status()
    return jsonify({**st, "min_pct": config.get("party_min_pct", 70),
                    "max_pct": config.get("party_max_pct", 140),
                    "full_level": config.get("party_full_level", 60),
                    "boost_db": config.get("party_boost_db", 0),
                    "distance_ft": config.get("party_distance_ft", 3),
                    "total_boost_db": round(party_mode.total_boost_db(), 1),
                    "mic": config.get("party_mic", "")})


@app.route("/api/party/mics")
def api_party_mics():
    return jsonify({"mics": [d["name"] for d in list_input_devices()]})


@app.route("/api/level")
def api_level():
    """Live input level (0-100) for the dashboard's meter -- one shared
    reading since every enabled speaker (and the local path) gets the
    same captured signal. Polled frequently (see the dashboard's own
    poll interval), so this must stay cheap: just reads an already-
    computed float, no audio work happens on this request."""
    return jsonify({"level": round(broadcaster.level_pct, 1)})


@app.route("/api/now_playing")
def api_now_playing():
    """What Windows itself currently shows as "now playing" (taskbar/
    lock-screen media controls) -- Windows-only, see now_playing.py for
    what it relies on. This is a query, not a
    guarantee of what's actually going to Sonos right now (e.g. in per-
    app capture mode the selected app and the system's media session
    aren't necessarily the same thing) -- it's a convenience display,
    not a claim about the stream's exact contents."""
    from now_playing import get_now_playing
    info = get_now_playing()
    if info is None:
        return jsonify({"available": False})
    return jsonify({"available": True, **info})


@app.route("/api/sleep_timer", methods=["GET", "POST"])
def api_sleep_timer():
    """GET reports the countdown (for a page load/reload mid-countdown);
    POST {minutes: N>0} arms it, replacing any timer already running,
    and {minutes: 0} cancels. See _fire_sleep_timer for what firing
    actually does."""
    global _sleep_timer
    if request.method == "GET":
        with _sleep_timer_lock:
            if _sleep_timer is None:
                return jsonify({"active": False, "remaining_seconds": None})
            remaining = max(0, int(_sleep_timer["deadline"] - time.monotonic()))
        return jsonify({"active": True, "remaining_seconds": remaining})

    data = request.get_json(force=True)
    minutes = max(0, min(600, int(data.get("minutes", 0))))
    with _sleep_timer_lock:
        if _sleep_timer is not None:
            _sleep_timer["timer"].cancel()
            _sleep_timer = None
        if minutes > 0:
            t = threading.Timer(minutes * 60, _fire_sleep_timer)
            t.daemon = True
            t.start()
            _sleep_timer = {"deadline": time.monotonic() + minutes * 60, "timer": t}
        active = _sleep_timer is not None
        remaining = minutes * 60 if active else None
    return jsonify({"ok": True, "active": active, "remaining_seconds": remaining})


@app.route("/api/stream_quality", methods=["GET", "POST"])
def api_stream_quality():
    """The Sonos-only bandwidth setting (see the note above wav_header's
    callers at the top of this file, and stream_wav) -- separate from local_gain/local_eq's config routes
    because changing it has to force every currently-streaming speaker
    to reconnect (a live connection's WAV header already declared the
    old format; there's no way to change that mid-stream), the same
    way switching capture mode already does."""
    if request.method == "GET":
        return jsonify({"quality": config.get("sonos_stream_quality", "full")})
    data = request.get_json(force=True)
    quality = data.get("quality")
    if quality not in ("compressed", "full", "reduced"):
        return jsonify({"ok": False, "error": "quality must be 'compressed', 'full' or 'reduced'"}), 400
    config["sonos_stream_quality"] = quality
    save_config(config)
    base_url = f"http://{get_lan_ip()}:{config['http_port']}"
    speaker_mgr.reconnect_all_streaming(base_url)
    return jsonify({"ok": True})


@app.route("/api/delay", methods=["POST"])
def api_set_delay():
    data = request.get_json(force=True)
    if data.get("auto"):
        config["local_delay_auto"] = True
    else:
        # a number someone chose replaces the automatic delay
        config["local_delay_ms"] = max(0, int(data.get("delay_ms", config["local_delay_ms"])))
        config["local_delay_auto"] = False
    save_config(config)
    from config import effective_delay_ms
    return jsonify({"ok": True, "auto": bool(config["local_delay_auto"]), "delay_ms": effective_delay_ms()})


@app.route("/api/local_gain", methods=["POST"])
def api_set_local_gain():
    # The BOOST: percent 100-500, mapped to a 1.0-5.0 multiplier that
    # audio_engine's render loop applies on top of the volume. Read fresh
    # every chunk there, so this takes effect immediately -- no render
    # restart needed. 100% (no boost) is the safe/no-warning setting; the
    # dashboard shows a warning above that.
    data = request.get_json(force=True)
    percent = max(100, min(500, int(data.get("percent", 100))))
    config["local_render_gain"] = percent / 100.0
    save_config(config)
    return jsonify({"ok": True})


def _direct_speaker_volume():
    """True where the PC speaker Volume slider is the speakers' own Windows
    volume (see windows_audio) rather than a digital volume of PC2Sonos's
    own. A separate digital volume stacked on the Windows one was
    misleading: at 100% the speakers could still be nearly silent because
    of a Windows setting nothing on the dashboard showed."""
    return sys.platform == "win32"


def _get_local_volume():
    """{"percent", "direct", "muted", "speakers"} for the PC speaker
    Volume. Direct (Windows): `speakers` is [{name, percent, muted}], one
    per PC speaker in use, each with its OWN slider -- a single shared
    volume was wrong as soon as two outputs were ticked: a level that suits
    powered desk speakers left a pair of headphones inaudible until near
    max. `percent` is the first speaker's (None when none is playing yet)."""
    if not _direct_speaker_volume():
        return {"percent": round(config.get("local_volume", 1.0) * 100), "direct": False,
                "muted": False, "speakers": []}
    import windows_audio
    speakers = []
    for name in get_current_render_device_names():
        vol = windows_audio.get_endpoint_volume(name)
        if vol is None:
            continue
        if not vol.get("adjustable", True):
            # Windows can't change this one: PC2Sonos's own volume for it
            vol = {**vol, "percent": round(config.get("local_device_volumes", {}).get(name, 1.0) * 100)}
        speakers.append({"name": name, **vol})
    return {"percent": speakers[0]["percent"] if speakers else None, "direct": True,
            "muted": any(s["muted"] for s in speakers), "speakers": speakers}


def _set_local_volume(percent, name=None):
    """Sets the PC speaker Volume (0-100). Direct: the Windows volume of
    PC speaker `name`, or of every one in use when `name` is None, unmuted.
    Returns (ok, error)."""
    if not _direct_speaker_volume():
        # digital: read fresh every chunk in the render loop
        config["local_volume"] = percent / 100.0
        save_config(config)
        return True, None
    import windows_audio
    names = get_current_render_device_names()
    if not names:
        return False, "no PC speaker is playing right now"
    if name is not None:
        if name not in names:
            return False, f"{name} isn't one of the PC speakers playing right now"
        names = [name]
    for n in names:
        vol = windows_audio.get_endpoint_volume(n)
        if vol is not None and not vol.get("adjustable", True):
            # a new dict, never the shared default config's
            config["local_device_volumes"] = {**config.get("local_device_volumes", {}), n: percent / 100.0}
            save_config(config)
            if vol.get("muted"):
                windows_audio.set_endpoint_volume(n, 100)  # only unmutes: its level is fixed
            continue
        ok, detail = windows_audio.set_endpoint_volume(n, percent)
        if not ok:
            return False, detail
    return True, None


@app.route("/api/local_volume", methods=["GET", "POST"])
def api_local_volume():
    # The PC speaker VOLUME: percent 0-100, the plain slider on the main
    # page. On Windows it's the speakers' own Windows volume; see
    # _direct_speaker_volume.
    if request.method == "POST":
        data = request.get_json(force=True)
        ok, error = _set_local_volume(max(0, min(100, int(data.get("percent", 100)))), data.get("name"))
        if not ok:
            return jsonify({"ok": False, "error": error, **_get_local_volume()}), 409
    return jsonify({"ok": True, **_get_local_volume()})


@app.route("/api/local_eq", methods=["POST"])
def api_set_local_eq():
    # Each band is dB, clamped to +/-24 -- read fresh every chunk in
    # audio_engine's _ThreeBandEQ, so this takes effect immediately with
    # no render restart. Local speaker path only; never touches the
    # Sonos-facing stream. The EQ stage soft-limits its own output (see
    # _soft_limit in audio_engine.py), so a big boost on one band
    # compresses gracefully instead of hard-clipping before the gain
    # stage's limiter would even get a chance to help.
    data = request.get_json(force=True)
    for key, config_key in (("bass", "local_eq_bass_db"),
                             ("mid", "local_eq_mid_db"),
                             ("treble", "local_eq_treble_db")):
        if key in data:
            config[config_key] = max(-24.0, min(24.0, float(data[key])))
    save_config(config)
    return jsonify({"ok": True})


@app.route("/api/devices")
def api_devices():
    # Virtual/software outputs (VB-Cable included) are never a real
    # speaker a person would pick here -- PC2Sonos uses the cable
    # internally regardless of what shows in this list. Diagnostics
    # (diagnostics.py) still reports the full list with a "looks virtual"
    # flag, for troubleshooting; this is just the dashboard's picker.
    devices = [d for d in list_output_devices() if not d.get("likely_virtual")]
    return jsonify({
        "devices": devices,
        "current": get_current_render_device_names(),
        "configured": config.get("render_devices", []),
    })


@app.route("/api/default_output", methods=["GET", "POST"])
def api_default_output():
    """GET: what the system's default output is right now, whether that is
    the virtual cable PC2Sonos needs, and the 'set it at every launch'
    preference. POST {"manage": bool} saves the preference; POST
    {"revert": true} puts the default back to the virtual cable (for when
    plugging in headphones or a monitor moved it elsewhere)."""
    def current_and_ok():
        if sys.platform == "win32":
            from windows_audio import current_default_playback_name
            name = current_default_playback_name()
            return name, "cable in" in name.lower()   # "CABLE Input" or "CABLE In 16ch"
        if sys.platform.startswith("linux"):
            import linux_audio
            node, description = linux_audio.current_default_output()
            return description, node == linux_audio.SINK_NAME
        return "", True

    message = ""
    if request.method == "POST":
        data = request.get_json(force=True) or {}
        if "manage" in data:
            config["manage_default_output"] = bool(data["manage"])
            save_config(config)
        if data.get("revert"):
            try:
                if sys.platform == "win32":
                    from windows_audio import ensure_cable_is_default
                    message = ensure_cable_is_default()
                elif sys.platform.startswith("linux"):
                    import linux_audio
                    message = linux_audio.activate(config, save_config, manage=True)
                    # "auto" delayed speakers follow the output just replaced
                    restart_render()
                # the capture stream was opened against whatever was default
                # when it started; reopen so it follows the cable again
                restart_capture()
            except Exception as e:
                return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500
    try:
        name, ok = current_and_ok()
    except Exception:
        name, ok = "", True
    return jsonify({"ok": True, "current": name, "is_cable": ok,
                    "manage": config.get("manage_default_output", True),
                    "message": message})


@app.route("/api/platform_status")
def api_platform_status():
    """Is the capture device there, and how the audio is being read."""
    from audio_engine import find_device_index, get_capture_status
    idx, _ = find_device_index(config["capture_device_substr"], want_input=True)
    return jsonify({"platform": sys.platform, "capture_device_present": idx is not None,
                    "capture_device_substr": config["capture_device_substr"],
                    # how the audio is actually being read right now (Windows: loopback
                    # vs. the microphone-class recording device) -- see /api/capture_method
                    "capture": get_capture_status()})


@app.route("/api/capture_method", methods=["GET", "POST"])
def api_capture_method():
    """Windows: read the virtual cable by WASAPI loopback (default, no
    microphone access) or as a recording device (the original method,
    which Windows treats as the microphone). `capture` reports what is
    actually in use, which differs from `configured` whenever loopback
    had to fall back. Not applicable on Linux (`supported` is false and
    the dashboard hides the control there)."""
    from audio_backend import BACKEND
    from audio_engine import get_capture_status
    if request.method == "POST":
        method = (request.get_json(force=True) or {}).get("method")
        if method not in ("loopback", "recording"):
            return jsonify({"ok": False, "error": "method must be 'loopback' or 'recording'"}), 400
        if method != config.get("capture_method"):
            restart_capture(new_method=method)
            # Let the restarted capture thread open its stream before
            # replying, so the answer describes the new state rather than
            # a blank in-between one.
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and get_capture_status()["method"] is None:
                time.sleep(0.1)
    return jsonify({"ok": True, "supported": BACKEND == "pyaudiowpatch",
                    "configured": config.get("capture_method"),
                    "capture": get_capture_status()})


@app.route("/api/update_status")
def api_update_status():
    # Local-only -- reads updater.py's in-memory cache from the single
    # check that ran once at startup. Never triggers a new GitHub request.
    from updater import get_status
    return jsonify(get_status())


@app.route("/api/render_device", methods=["POST"])
def api_set_render_device():
    data = request.get_json(force=True)
    devices = data.get("devices", []) if isinstance(data, dict) else None
    # checked before restart_render, which saves it to config.json
    if not is_device_list(devices):
        return jsonify({"ok": False, "error": "devices must be a list of device names"}), 400
    restart_render(new_devices=devices)
    return jsonify({"ok": True})


@app.route("/api/audio_sessions")
def api_audio_sessions():
    # Apps with an audio session open right now -- the "capture just this
    # app" picker. Not available at all on non-Windows/older Windows (see
    # per_app_audio.py's Windows-version notes), so this degrades to an
    # empty list rather than a 500 in that case; the dashboard just shows
    # "whole system" as the only option.
    try:
        from per_app_audio import list_audio_sessions
        sessions = list_audio_sessions()
    except Exception as e:
        print(f"[audio] can't list per-app audio sessions: {e}")
        sessions = []
    return jsonify({
        "sessions": sessions,
        "mode": config.get("capture_mode", "system"),
        "targets": config.get("capture_target_names", []),
    })


@app.route("/api/capture_source", methods=["POST"])
def api_set_capture_source():
    data = request.get_json(force=True)
    mode = data.get("mode")
    if mode not in ("system", "apps"):
        return jsonify({"ok": False, "error": "mode must be 'system' or 'apps'"}), 400
    targets = data.get("targets", [])
    if not isinstance(targets, list):
        return jsonify({"ok": False, "error": "targets must be a list"}), 400
    targets = [str(t).strip() for t in targets if str(t).strip()]
    if mode == "apps" and not targets:
        return jsonify({"ok": False, "error": "pick at least one application first"}), 400
    restart_capture(new_mode=mode, new_target_names=targets)
    return jsonify({"ok": True})


@app.route("/api/upload_file", methods=["POST"])
def api_upload_file():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "no file provided"}), 400
    name = secure_filename(f.filename)
    if not name:
        return jsonify({"ok": False, "error": "invalid filename"}), 400
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    f.save(UPLOAD_DIR / name)
    return jsonify({"ok": True, "filename": name})


@app.route("/api/play_file", methods=["POST"])
def api_play_file():
    data = request.get_json(force=True)
    name = secure_filename(data.get("filename", ""))
    path = UPLOAD_DIR / name
    if not name or not path.exists():
        return jsonify({"ok": False, "error": "file not found -- upload it first"}), 404
    file_playback.start(path)
    return jsonify({"ok": True})


@app.route("/api/stop_file", methods=["POST"])
def api_stop_file():
    file_playback.stop()
    return jsonify({"ok": True})


@app.route("/api/external_input_devices")
def api_external_input_devices():
    return jsonify({"devices": list_input_devices()})


@app.route("/api/external_input", methods=["POST"])
def api_start_external_input():
    data = request.get_json(force=True)
    device = (data.get("device") or "").strip()
    if not device:
        return jsonify({"ok": False, "error": "device required"}), 400
    start_external_input(device)
    return jsonify({"ok": True})


@app.route("/api/external_input/stop", methods=["POST"])
def api_stop_external_input():
    stop_external_input()
    return jsonify({"ok": True})


@app.route("/api/alt_source_status")
def api_alt_source_status():
    return jsonify({"file": file_playback.get_status(), "external": get_external_input_status()})


@app.route("/api/calibrate", methods=["POST"])
def api_calibrate():
    from calibration import start_calibration_async
    start_calibration_async()
    return jsonify({"ok": True})


@app.route("/api/calibrate/status")
def api_calibrate_status():
    from calibration import get_status
    return jsonify(get_status())


@app.route("/api/diagnostics", methods=["POST"])
def api_diagnostics():
    # same bundle the tray icon's "Export Diagnostics..." makes -- exposed
    # here too since plenty of people never right-click the tray icon.
    try:
        from diagnostics import export_diagnostics_zip, reveal_in_file_manager, send_diagnostics, SUPPORT_EMAIL
        body = request.get_json(silent=True) or {}
        note = str(body.get("note") or "")[:1500]
        reply = str(body.get("email") or "").strip()[:200]
        path = export_diagnostics_zip(note, reply)
        sent, send_err = send_diagnostics(path, note, reply)
        # Don't open a mail app here: plenty of PCs have none set up, and
        # the empty window that results looks like a broken button. The
        # dashboard offers mail / Gmail / download choices instead.
        if not sent:
            reveal_in_file_manager(path)
        return jsonify({"ok": True, "path": str(path), "filename": path.name, "email": SUPPORT_EMAIL,
                        "sent": sent, "send_error": send_err})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/diagnostics/download/<name>")
def api_diagnostics_download(name):
    # fallback for people with no mail app set up: download the zip from
    # the browser. Only files this app made, from the Desktop folder.
    from diagnostics import _desktop_dir
    if not re.fullmatch(r"PC2Sonos-Diagnostics-\d{8}-\d{6}\.zip", name):
        return "not found", 404
    p = _desktop_dir() / name
    if not p.exists():
        return "not found", 404
    return send_file(str(p), as_attachment=True, download_name=name)


def wav_header(sample_rate, channels, sample_width):
    # Declares a very large data size so Sonos treats this as a long-
    # running live stream rather than a fixed-length file (same trick
    # used by other PC->Sonos streamers).
    big_size = 0x7FFFFFFF
    buf = io.BytesIO()
    buf.write(b"RIFF")
    buf.write(struct.pack("<I", big_size))
    buf.write(b"WAVE")
    buf.write(b"fmt ")
    buf.write(struct.pack("<IHHIIHH", 16, 1, channels, sample_rate,
                           sample_rate * channels * sample_width,
                           channels * sample_width, sample_width * 8))
    buf.write(b"data")
    buf.write(struct.pack("<I", big_size))
    return buf.getvalue()


class _EncoderSink:
    """The "file" a _StreamEncoder writes into: keeps what the encoder
    appends so it can be sent on, and ignores the encoder going back to
    patch up its header (there's no going back on a live stream)."""

    def __init__(self):
        self._buf = bytearray()
        self._pos = 0
        self._end = 0

    def write(self, data):
        if self._pos == self._end:
            self._buf += bytes(data)
        self._pos += len(data)
        self._end = max(self._end, self._pos)
        return len(data)

    def seek(self, offset, whence=0):
        self._pos = offset if whence == 0 else (self._pos if whence == 1 else self._end) + offset
        return self._pos

    def tell(self):
        return self._pos

    def take(self):
        data = bytes(self._buf)
        self._buf.clear()
        return data


# How each stream format is made. "kwargs" go to soundfile (libsndfile,
# already shipped for file playback), so compressed streams need no extra
# dependency. MP3 compression_level 0.25 is 256kbps, against 1536kbps for
# WAV. "pad" is the filler sent ahead of the audio (see _pad_stream_start):
# measured on a real speaker, MP3 took about 4.5s to start without it and
# roughly 0.7-1.6s with 150KB; WAV took 0.3-1.1s. But 150KB is nearly all
# the speaker waits for, so it started with almost no audio in hand (about
# 0.4s) and every small hiccup was an audible cut-out -- uncompressed, on
# the same speaker at the same moment, played clean. 90KB leaves it about
# 1.5s of audio in reserve, which did play clean, for about a second more
# delay. Don't raise this again to shave delay. More filler than 150KB
# didn't help, and it did little for FLAC (1.2-2.2s, at half the data of WAV), which is
# why FLAC is here but not offered.
STREAM_FORMATS = {
    "wav": {"mimetype": "audio/wav", "kwargs": None, "pad": 0},
    "flac": {"mimetype": "audio/flac", "kwargs": {"format": "FLAC", "subtype": "PCM_16"}, "pad": 0},
    "mp3": {"mimetype": "audio/mpeg", "pad": 90_000,
            "kwargs": {"format": "MP3", "subtype": "MPEG_LAYER_III",
                       "compression_level": 0.25, "bitrate_mode": "CONSTANT"}},
}


def _pad_stream_start(fmt, data, pad_bytes):
    """Adds `pad_bytes` of filler that a decoder skips to the very start of a
    compressed stream: an empty ID3 tag for MP3, a PADDING block for FLAC.

    A Sonos speaker waits for a set amount of DATA before it starts playing,
    not a set amount of time. Compressed audio takes several seconds to add
    up to that much, and all of it is delay. Filler counts towards the
    amount but plays for no time at all."""
    if pad_bytes <= 0:
        return data
    if fmt == "mp3":
        n = min(pad_bytes, (1 << 28) - 1)
        size = bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])
        return b"ID3\x03\x00\x00" + size + b"\x00" * n + data
    if fmt == "flac" and data[:4] == b"fLaC" and len(data) >= 42 and data[4] & 0x7F == 0:
        # right after STREAMINFO, which has to stay the first block
        n = min(pad_bytes, (1 << 24) - 1)
        last = data[4] & 0x80
        block = bytes([last | 0x01]) + n.to_bytes(3, "big") + b"\x00" * n
        return data[:4] + bytes([data[4] & 0x7F]) + data[5:42] + block + data[42:]
    return data


# The highest rate sent to Sonos. A cable set to "studio quality" in Windows
# (96, 176.4 or 192 kHz) is captured at that rate, but MP3 can't hold it (the
# encoder refused to start: Sonos got nothing and the speaker kept stopping),
# Sonos itself only reliably plays up to 48 kHz, and every extra kHz is more
# Wi-Fi traffic. The PC speakers still get the full-rate capture.
SONOS_MAX_RATE = 48000


class _StreamResampler:
    """Brings a capture above SONOS_MAX_RATE down to 44.1 or 48 kHz, in
    chunks, with a proper low-pass first so nothing folds back into the
    audible range. Usable from one thread, one stream."""

    def __init__(self, in_rate, channels):
        import numpy
        self._np = numpy
        self._channels = channels
        self._in_rate = in_rate
        if in_rate % 48000 == 0:
            self.out_rate = 48000
        elif in_rate % 44100 == 0:
            self.out_rate = 44100
        else:
            self.out_rate = 48000  # no whole ratio: interpolate instead
        self._factor = in_rate // self.out_rate if in_rate % self.out_rate == 0 else 0
        self._state = None
        self._tail = numpy.zeros((0, channels), dtype=numpy.float32)
        if self._factor:
            taps = 32 * self._factor + 1
            n = numpy.arange(taps) - (taps - 1) / 2
            cutoff = 0.45 / self._factor  # cycles per input sample: just under the new Nyquist
            h = numpy.sinc(2 * cutoff * n) * numpy.kaiser(taps, 8.0)
            self._h = (h / h.sum()).astype(numpy.float32)

    def process(self, pcm):
        np = self._np
        if not self._factor:
            out, self._state = audioop.ratecv(pcm, 2, self._channels, self._in_rate,
                                              self.out_rate, self._state)
            return out
        x = np.frombuffer(pcm, dtype=np.int16).reshape(-1, self._channels).astype(np.float32)
        buf = np.concatenate([self._tail, x]) if len(self._tail) else x
        taps, step = len(self._h), self._factor
        count = (len(buf) - taps) // step + 1 if len(buf) >= taps else 0
        if count <= 0:
            self._tail = buf
            return b""
        windows = np.lib.stride_tricks.sliding_window_view(buf, taps, axis=0)[::step][:count]
        y = np.tensordot(windows, self._h, axes=([2], [0]))  # (count, channels)
        self._tail = buf[count * step:]
        return np.clip(np.rint(y), -32768, 32767).astype(np.int16).tobytes()


class _StreamEncoder:
    """Turns the 16-bit PCM chunks of a live stream into FLAC or MP3 as they
    arrive. encode() returns whatever the encoder has finished so far, which
    is b"" while it is still filling a frame."""

    def __init__(self, fmt, rate, channels, pad_bytes=0):
        import numpy
        import soundfile
        self._np = numpy
        self._channels = channels
        self._fmt = fmt
        self._pad = pad_bytes
        self._sink = _EncoderSink()
        self._file = soundfile.SoundFile(self._sink, "w", samplerate=rate, channels=channels,
                                         **STREAM_FORMATS[fmt]["kwargs"])

    def encode(self, pcm):
        # As floats, never int16: libsndfile's MP3 encoder turns int16 input
        # into loud distortion (measured: noise louder than the music),
        # which reached the speaker as a buzz. FLAC is exact either way.
        samples = self._np.frombuffer(pcm, dtype=self._np.int16).reshape(-1, self._channels)
        self._file.write(samples.astype(self._np.float32) / 32768.0)
        data = self._sink.take()
        if self._pad and data:
            data, self._pad = _pad_stream_start(self._fmt, data, self._pad), 0
        return data

    def close(self):
        try:
            self._file.close()
        except Exception:
            pass


_debug_stall_until = [0.0]
_debug_stall_mode = {"late": False, "norecover": False}

if os.environ.get("PC2SONOS_STREAM_DEBUG") or config.get("stream_debug"):
    @app.route("/api/debug/stall")
    def api_debug_stall():
        """Testing only (never registered in normal use): hold back every
        stream for ?ms= milliseconds, as a Wi-Fi drop would."""
        ms = min(5000, max(0, request.args.get("ms", 500, type=int)))
        # late=1: as a network does it -- nothing arrives for that long,
        # then everything held up arrives at once. norecover=1: don't let
        # recovery act on it (to see what the speaker does left alone).
        _debug_stall_mode["late"] = request.args.get("late") == "1"
        _debug_stall_mode["norecover"] = request.args.get("norecover") == "1"
        _debug_stall_until[0] = time.monotonic() + ms / 1000.0
        return jsonify({"ok": True, "ms": ms, **_debug_stall_mode})


@app.route("/stream/<uid>.wav", defaults={"fmt": "wav"})
@app.route("/stream/<uid>.flac", defaults={"fmt": "flac"})
@app.route("/stream/<uid>.mp3", defaults={"fmt": "mp3"})
def stream_wav(uid, fmt="wav"):
    # ?pad=N overrides the format's own filler size, for measuring
    try:
        pad_bytes = max(0, min(int(request.args.get("pad", STREAM_FORMATS[fmt]["pad"])), 2_000_000))
    except (TypeError, ValueError):
        pad_bytes = STREAM_FORMATS[fmt]["pad"]
    # the speaker's connection: first in line on the network (net_priority.py)
    try:
        import net_priority
        applied = net_priority.prioritize(request.environ.get("werkzeug.socket"))
        if applied and request.remote_addr not in ("127.0.0.1", "::1"):
            print(f"[stream] {uid} connected from {request.remote_addr} ({', '.join(applied)})")
    except Exception as e:
        print(f"[stream] couldn't prioritize the connection: {e}")
    # ?reserve=N (ms) overrides the configured reserve, for measuring
    try:
        reserve_ms = max(0, min(int(request.args.get("reserve", config.get("sonos_reserve_ms", 0))), 2000))
    except (TypeError, ValueError):
        reserve_ms = 0

    request_addr = request.remote_addr
    speaker_sock = request.environ.get("werkzeug.socket")

    def generate():
        # the thread feeding a speaker is as time-critical as the capture
        # thread: on a busy PC it must still run on time
        try:
            from audio_engine import _register_audio_thread
            _register_audio_thread()
        except Exception:
            pass
        in_rate = config["sample_rate"]
        channels = config["channels"]
        sample_width = config["sample_width"]
        # "reduced" sends THIS speaker mono (half the data, same rate) --
        # the local PC-speaker path reads straight from the broadcaster
        # untouched, so this never affects it. Decided once per
        # connection: a change mid-stream forces a reconnect anyway
        # (api_stream_quality), which starts a fresh generate() call and
        # picks up the new setting.
        mono = config.get("sonos_stream_quality") == "reduced" and channels == 2

        resampler = None
        out_rate = in_rate
        if in_rate > SONOS_MAX_RATE and sample_width == 2:
            resampler = _StreamResampler(in_rate, channels)
            out_rate = resampler.out_rate

        encoder = None
        head_start = b""
        if fmt == "wav":
            yield wav_header(out_rate, 1 if mono else channels, sample_width)
            # the reserve: the last moment of audio again, all at once. The
            # speaker starts playing as soon as it would have anyway, but
            # from that much further back, so it has that much in hand.
            head_start = broadcaster.recent(reserve_ms / 1000.0, in_rate * channels * sample_width)
        else:
            encoder = _StreamEncoder(fmt, out_rate, 1 if mono else channels, pad_bytes=pad_bytes)
        sid, q = broadcaster.subscribe(maxlen=200)
        # when this connection's audio starts, on our clock: with the
        # speaker's playback position it gives how far behind the speaker
        # plays (sonos_ctl.SpeakerManager.lag_ms)
        speaker_mgr.stream_began(uid, request_addr, time.monotonic() - len(head_start) / float(in_rate * channels * sample_width))
        if head_start:
            if resampler is not None:
                head_start = resampler.process(head_start)
            if mono and head_start:
                head_start = audioop.tomono(head_start, sample_width, 0.5, 0.5)
            if head_start:
                yield head_start
        # Sonos pulls this over HTTP in real time. If this generator ever
        # falls a little behind for a moment -- a GC pause, another
        # request briefly hogging the GIL on Flask's dev server, a slow
        # socket write -- the queue quietly backs up. Unlike the local
        # delayed-render path (which has its own drift guard, see
        # audio_engine.render_loop), nothing here ever undoes that: every
        # chunk still gets yielded, just later and later, so a transient
        # stall becomes permanent extra Sonos-side delay that keeps
        # compounding for as long as the app runs -- which is exactly
        # what repeated auto-calibration runs were measuring (641ms, then
        # 911, 1090, 1270 on the same otherwise-idle system). So the
        # queue is trimmed back to "now" -- but only when the lag is
        # real. This used to drop on any single reading over ~200ms,
        # which also fired on capture bursts and on short stalls the
        # speaker would have read straight back out; each of those
        # became an audible skip and left the speaker's own buffer that
        # much thinner, until it ran dry and stopped (diagnostics showed
        # a few drops, then STOPPED, on a loop). See _StreamBacklogGuard.
        chunk_ms = CHUNK / config["sample_rate"] * 1000
        guard = _StreamBacklogGuard(chunk_ms)
        last_trim_log = 0.0
        # The stream never goes quiet on the wire. With nothing playing on
        # the PC (no app making sound, capture between devices) nothing is
        # published, and a speaker that is sent nothing plays its buffer
        # dry -- so the next sound starts with no buffer behind it and
        # stutters -- or, on a compressed stream that hasn't sent its
        # first byte yet, gives up on the connection altogether. After a
        # quarter second with no audio, send silence at the normal rate
        # until there is some.
        chunk_s = CHUNK / in_rate
        silence = b"\x00" * (CHUNK * channels * sample_width)
        sent_up_to = time.monotonic()
        filling = False
        # How the speaker is taking the stream, for telling "the PC sent it
        # late" from "the speaker didn't read it" from "neither" when
        # someone reports cut-outs: a line whenever a stretch looked off
        # (always, with PC2SONOS_STREAM_DEBUG set).
        stats_from = time.monotonic()
        slowest_write = slowest_wait = 0.0
        most_backlog = filled = sent_bytes = 0
        debug_stats = bool(os.environ.get("PC2SONOS_STREAM_DEBUG") or config.get("stream_debug"))
        # Recovery: notice the speaker's connection dropping out (see
        # net_priority.StallWatch) and have its stream restarted once data
        # flows again. Only for uncompressed: the compressed formats go by how
        # long the audio stood still (dry_after).
        import net_priority
        from_speaker = request_addr not in ("127.0.0.1", "::1")
        stall_watch = net_priority.StallWatch(
            out_rate * (1 if mono else channels) * sample_width if fmt == "wav" else 0)
        stall_looked = 0.0
        # How long the audio may stand still before the speaker must have run
        # dry. Uncompressed it holds a fraction of a second; the compressed
        # formats leave it a second and a half, so a pause it rode out in
        # silence is no reason to restart it.
        dry_after = 0.4 if fmt == "wav" else 2.0
        last_sent = 0.0
        held = []
        try:
            while True:
                asked = time.monotonic()
                if fmt == "wav" and from_speaker and asked - stall_looked >= 0.2:
                    stall_looked = asked
                    why = stall_watch.feed(net_priority.tcp_info(speaker_sock))
                    if why:
                        speaker_mgr.note_stall(uid, why)
                try:
                    wait = sent_up_to + chunk_s + (0 if filling else 0.25) - time.monotonic()
                    chunk = q.get(timeout=max(0.001, wait))
                    sent_up_to, filling = time.monotonic(), False
                except queue.Empty:
                    chunk, filling = silence, True
                    sent_up_to += chunk_s
                    filled += 1
                backlog = q.qsize()
                slowest_wait = max(slowest_wait, time.monotonic() - asked)
                most_backlog = max(most_backlog, backlog)
                if asked - stats_from >= 15:
                    if debug_stats or slowest_write > 0.15 or slowest_wait > 0.15 or most_backlog > 12 or filled:
                        print(f"[stream] {uid}: last {asked - stats_from:.0f}s: sent "
                              f"{sent_bytes / (out_rate * (1 if mono else channels) * sample_width):.2f}s"
                              f"{'' if fmt == 'wav' else ' (' + str(sent_bytes) + ' bytes)'}, "
                              f"slowest write {slowest_write * 1000:.0f}ms, "
                              f"longest wait for audio {slowest_wait * 1000:.0f}ms, "
                              f"most backlog {most_backlog} chunks, silence filled {filled}x")
                    stats_from = asked
                    slowest_write = slowest_wait = 0.0
                    most_backlog = filled = sent_bytes = 0
                skip = guard.check(backlog, time.monotonic())
                if skip:
                    dropped = 0
                    for _ in range(skip):
                        try:
                            chunk = q.get_nowait()
                            dropped += 1
                        except queue.Empty:
                            break
                    # this IS an audible skip/glitch on the Sonos side --
                    # was previously silent, so a real stutter left no
                    # trace anywhere to diagnose it from. Throttled to
                    # once per 5s so a bad stretch doesn't flood the log.
                    now = time.monotonic()
                    if dropped:
                        import health
                        health.note_cutout(uid)
                    if dropped and now - last_trim_log > 5:
                        last_trim_log = now
                        why = ("the speaker stopped reading" if backlog > guard.hard
                               else "the speaker kept falling behind")
                        print(f"[stream] backlog hit {backlog} chunks "
                              f"(~{backlog * chunk_ms:.0f}ms) for {uid} ({why}); "
                              f"dropped {dropped} chunks (~{dropped * chunk_ms:.0f}ms) "
                              f"-- this is an audible skip on the Sonos side")
                    if backlog > guard.hard:
                        # a speaker that stopped reading for this long has
                        # usually run dry and stopped playing: restart it
                        # now, not at the watchdog's next routine tick
                        speaker_mgr.check_soon()
                if resampler is not None:
                    chunk = resampler.process(chunk)
                    if not chunk:
                        continue
                if mono:
                    chunk = audioop.tomono(chunk, sample_width, 0.5, 0.5)
                if encoder is not None:
                    chunk = encoder.encode(chunk)
                    if not chunk:
                        continue
                sent_bytes += len(chunk)
                if debug_stats:
                    if _debug_stall_mode["late"]:
                        if time.monotonic() < _debug_stall_until[0]:
                            held.append(chunk)
                            continue
                        if held:
                            chunk = b"".join(held) + chunk
                            del held[:]
                    else:
                        while time.monotonic() < _debug_stall_until[0]:
                            time.sleep(0.01)      # /api/debug/stall: pretend this PC froze
                handed_over = time.monotonic()
                if (from_speaker and last_sent and handed_over - last_sent >= dry_after
                        and not _debug_stall_mode["norecover"]):
                    # nothing went to the speaker for this long (this PC
                    # froze, or the link did): it has run dry either way
                    speaker_mgr.note_stall(uid, f"no audio reached it for {(handed_over - last_sent) * 1000:.0f}ms")
                last_sent = handed_over
                yield chunk
                # back here once the server has written that chunk to the
                # speaker's socket: a long time means the speaker wasn't reading
                wrote = time.monotonic() - handed_over
                slowest_write = max(slowest_write, wrote)
                if wrote >= dry_after and from_speaker:
                    speaker_mgr.note_stall(uid, f"it didn't take any audio for {wrote * 1000:.0f}ms")
        finally:
            broadcaster.unsubscribe(sid)
            if encoder is not None:
                encoder.close()
            # the speaker hung up. If it wasn't us restarting it, it has
            # stopped playing: have the watchdog look straight away
            speaker_mgr.check_soon()

    return Response(generate(), mimetype=STREAM_FORMATS[fmt]["mimetype"])


def run_web(host="0.0.0.0", port=None):
    port = port or config["http_port"]
    if _dashboard_password() is None:
        print(f"[web] dashboard has no password. To set one, put it on a "
              f"single line in: {PASSWORD_PATH}")
    else:
        print("[web] dashboard is password-protected")
    # the astral screen asks 15 times a second: not worth a log line each
    import logging
    logging.getLogger("werkzeug").addFilter(
        lambda record: "GET /api/visuals" not in record.getMessage())
    app.run(host=host, port=port, threaded=True, use_reloader=False)
