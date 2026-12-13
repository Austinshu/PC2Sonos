"""
Self-diagnosis + crash-visibility helpers.

PC2Sonos runs on other people's machines that the developer will never
have hands-on access to. If something goes wrong there, the only way to
troubleshoot it is if the PERSON RUNNING IT can hand over one file that
tells the whole story -- what OS/network/audio setup they have, what
PC2Sonos saw when it looked for Sonos speakers and the virtual cable,
and the exact error if one happened.

Two pieces:
  * install_global_exception_logging() -- makes sure nothing can crash
    silently. Without this, an uncaught exception in a background
    thread (there are several: capture, render, discovery, watchdog,
    tray) just kills that one thread with no trace anywhere -- the app
    looks "stuck" or "half-working" with zero clue why. This hooks both
    the main-thread exception path (sys.excepthook) and the per-thread
    path (threading.excepthook, Python 3.8+) so every uncaught
    exception, anywhere, gets a full traceback written to the log
    before that thread dies.
  * export_diagnostics_zip() -- a one-click "send me this file" bundle:
    a fresh system/network/audio/Sonos snapshot + the log + config,
    zipped to the Desktop. Wired to both the tray icon menu and a
    dashboard button so a non-technical user can find it either way.

Everything here is local-only: nothing is sent anywhere automatically.
The zip only leaves the machine if the person running it chooses to
send it to someone.
"""

import os
import platform
import subprocess
import sys
import threading
import traceback
import urllib.parse
import zipfile
from datetime import datetime
from pathlib import Path

from config import APP_DIR, CONFIG_PATH, config

# Where "Export Diagnostics" points people by default. This is only ever
# used to pre-address an email in the PERSON'S OWN mail client (see
# open_diagnostics_email below) -- nothing here sends anything on its own.
SUPPORT_EMAIL = "austin1235@gmail.com"

# The relay in diag-worker/ (a Cloudflare Worker) that emails the zip to the
# developer. Left empty until it's deployed; the token is NOT a secret (it's
# in the exe), it just keeps casual drive-by posts out. No email credentials
# live in the app -- those stay in the Worker's secrets.
DIAG_UPLOAD_URL = "https://pc2sonos-diagnostics.austin1235.workers.dev"
DIAG_UPLOAD_TOKEN = "d0enf3Nv1inKtTUxvNwNiX4ifQKIne0B"


def _log(msg):
    print(msg, flush=True)


def install_global_exception_logging():
    """Call once, as early as possible. Makes every uncaught exception
    -- main thread or background thread -- land in the log with a loud,
    greppable marker and a full traceback, instead of silently killing
    whatever thread hit it."""

    def _write(kind, exc_type, exc_value, exc_tb, thread_name=None):
        where = f" in thread '{thread_name}'" if thread_name else ""
        _log(f"\n[FATAL] uncaught {kind} exception{where}:")
        try:
            traceback.print_exception(exc_type, exc_value, exc_tb, file=sys.stdout)
            sys.stdout.flush()
        except Exception:
            pass

    def excepthook(exc_type, exc_value, exc_tb):
        _write("main-thread", exc_type, exc_value, exc_tb)

    def thread_excepthook(args):
        _write("thread", args.exc_type, args.exc_value, args.exc_traceback,
               thread_name=getattr(args.thread, "name", None))

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook


def _run(args, timeout=10):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        out = (r.stdout or "").strip()
        return out or (r.stderr or "").strip() or "(no output)"
    except Exception as e:
        return f"(failed: {type(e).__name__}: {e})"


def _network_profile():
    """Public vs Private vs Domain -- the single setting that has already,
    in testing, silently broken Sonos connectivity with zero visible
    error anywhere. Worth surfacing front and center in every report."""
    if sys.platform != "win32":
        return "n/a (not Windows)"
    ps = "Get-NetConnectionProfile | Select-Object -ExpandProperty NetworkCategory"
    return _run(["powershell", "-NoProfile", "-Command", ps])


def _firewall_rules_present():
    if sys.platform != "win32":
        return "n/a (not Windows)"
    try:
        from windows_firewall import RULE_NAME_PROGRAM, RULE_NAME_PORT, _rule_exists
        prog = "present" if _rule_exists(RULE_NAME_PROGRAM) else "MISSING"
        port = "present" if _rule_exists(RULE_NAME_PORT) else "MISSING"
        return f"program rule: {prog}, port rule: {port}"
    except Exception as e:
        return f"couldn't check ({type(e).__name__}: {e})"


def _macos_lines(config_capture_substr):
    """The macOS counterparts of the Windows-only checks above: is
    BlackHole present, what is the default output, has macOS granted
    audio-input permission, and is the application firewall in play."""
    lines = []
    try:
        from macos_audio import current_default_output, list_output_devices
        names = [n for _, n in list_output_devices()]
        present = any(config_capture_substr.lower() in n.lower() for n in names)
        lines.append(f"BlackHole device: {'present' if present else 'MISSING'}")
        _, default = current_default_output()
        lines.append(f"macOS default output device: {default or 'unknown'}")
    except Exception as e:
        lines.append(f"BlackHole / default output: couldn't check ({type(e).__name__}: {e})")
    try:
        from macos_app import microphone_status
        lines.append(f"macOS audio-input (Microphone) permission: {microphone_status()}")
    except Exception as e:
        lines.append(f"macOS audio-input (Microphone) permission: couldn't check ({e})")
    try:
        from macos_firewall import app_allowed, firewall_state
        lines.append(f"macOS application firewall: {firewall_state()} "
                     f"(this executable: {app_allowed(os.path.realpath(sys.executable))})")
    except Exception as e:
        lines.append(f"macOS application firewall: couldn't check ({e})")
    return lines


def _linux_lines():
    """Linux: the sound server, our virtual output, and the default output."""
    try:
        import linux_audio
        lines = [f"Sound server: {linux_audio.server_name()}"]
        present = "present" if linux_audio.sink_exists() else "MISSING"
        lines.append(f"PC2Sonos virtual output: {present}")
        lines.append(f"Default output device: {linux_audio.current_default_output()[1] or 'unknown'}")
        return lines
    except Exception as e:
        return [f"Sound server: couldn't check ({type(e).__name__}: {e})"]


def _cable_and_default_output():
    if sys.platform != "win32":
        return "n/a (not Windows)", "n/a (not Windows)"
    try:
        from windows_audio import list_playback_devices, current_default_playback_name
        names = [n for _, n in list_playback_devices()]
        cable = "present" if any("cable" in (n or "").lower() for n in names) else "MISSING"
        default = current_default_playback_name() or "unknown"
        return cable, default
    except Exception as e:
        msg = f"couldn't check ({type(e).__name__}: {e})"
        return msg, msg


def system_snapshot():
    """A short, plain-text, human-readable report -- the first thing to
    read when troubleshooting a machine we've never seen. Deliberately
    contains no personal data beyond LAN-local info (Sonos speaker
    names the user gave them, and the PC's own LAN IP) -- no usernames,
    no file paths outside this app, nothing from other applications."""
    from audio_engine import get_lan_ip, list_output_devices, get_current_render_device_names

    lines = []
    lines.append(f"generated: {datetime.now().isoformat(timespec='seconds')}")
    lines.append(f"PC2Sonos running as frozen app: {getattr(sys, 'frozen', False)}")
    lines.append(f"OS: {platform.platform()}")
    lines.append(f"Python: {sys.version.split()[0]}")
    lines.append(f"LAN IP: {get_lan_ip()}")
    if sys.platform == "darwin":
        lines.extend(_macos_lines(config.get("capture_device_substr", "BlackHole")))
    elif sys.platform.startswith("linux"):
        lines.extend(_linux_lines())
    else:
        lines.append(f"Windows network profile: {_network_profile()}")
        lines.append(f"Firewall rules: {_firewall_rules_present()}")
        cable, default_out = _cable_and_default_output()
        lines.append(f"VB-CABLE driver: {cable}")
        lines.append(f"Windows default playback device: {default_out}")
    lines.append(f"PC-speaker (delayed) render device(s) in use: "
                 f"{', '.join(get_current_render_device_names()) or 'none picked yet'}")
    try:
        from audio_engine import get_capture_status
        cap = get_capture_status()
        if cap["method"]:
            lines.append(f"Audio capture: {cap['method']} from '{cap['device']}' "
                         f"@ {cap['rate']}Hz x{cap['channels']}ch (configured: {cap['configured']})")
        else:
            lines.append(f"Audio capture: not capturing right now (configured: {cap['configured']})")
        if cap.get("fallback_reason"):
            lines.append(f"  loopback fell back to the recording device: {cap['fallback_reason']}")
    except Exception as e:
        lines.append(f"Audio capture: couldn't check ({type(e).__name__}: {e})")
    try:
        from audio_engine import get_scheduling_status
        sched = get_scheduling_status()
        if sched["throttling_opt_out"] is None:
            lines.append("Audio scheduling: not applicable on this platform (or the audio engine hasn't started)")
        else:
            lines.append(f"Audio scheduling: Windows background-throttling opt-out "
                         f"{'on' if sched['throttling_opt_out'] else 'UNAVAILABLE'}, "
                         f"1ms timer {'on' if sched['timer_1ms'] else 'UNAVAILABLE'}, "
                         f"{sched['mmcss_threads']} audio thread(s) registered with the multimedia scheduler")
    except Exception as e:
        lines.append(f"Audio scheduling: couldn't check ({type(e).__name__}: {e})")

    lines.append("Output devices seen by PC2Sonos:")
    try:
        devices = list_output_devices()
        if not devices:
            lines.append("  (none)")
        for d in devices:
            flag = "  [looks virtual]" if d.get("likely_virtual") else ""
            lines.append(f"  - {d['name']}{flag}")
    except Exception as e:
        lines.append(f"  (couldn't list: {type(e).__name__}: {e})")

    seed_ips = config.get("sonos_seed_ips") or []
    scan_cidrs = config.get("sonos_scan_cidrs") or []
    lines.append(f"Manual Sonos seed IPs (cross-VLAN): {seed_ips or '(none)'}")
    if scan_cidrs:
        lines.append(f"Manual Sonos scan subnets: {scan_cidrs}")

    lines.append("Sonos speakers PC2Sonos has found:")
    try:
        from sonos_ctl import speaker_mgr
        try:
            known = speaker_mgr.known_ips()
            lines.append(f"  (speaker IPs reached this run: {known or '(none)'})")
        except Exception:
            pass
        speakers = speaker_mgr.list()
        if not speakers:
            lines.append("  (none found yet)")
        for s in speakers:
            lines.append(f"  - {s['name']}: enabled={s['enabled']} "
                         f"streaming={s['streaming']} volume={s['volume']}%")
    except Exception as e:
        lines.append(f"  (couldn't list: {type(e).__name__}: {e})")

    lines.append(f"Config: local_delay_ms={config.get('local_delay_ms')} "
                 f"http_port={config.get('http_port')} "
                 f"sonos_stream_quality={config.get('sonos_stream_quality', 'full')} "
                 f"capture_method={config.get('capture_method', 'recording')}")
    try:
        from config import PASSWORD_PATH
        # report only whether it's set, never the value
        lines.append(f"Dashboard password: {'set' if PASSWORD_PATH.exists() else 'not set (dashboard open)'}")
    except Exception:
        pass
    return "\n".join(lines)


def _desktop_dir():
    """The Desktop folder the user actually sees. %USERPROFILE%\\Desktop is
    wrong when OneDrive (or a policy) has redirected it, which left the zip
    somewhere the user never looked."""
    if sys.platform == "win32":
        try:
            import ctypes
            import uuid
            buf = ctypes.c_wchar_p()
            # FOLDERID_Desktop
            guid = (ctypes.c_byte * 16)(
                *uuid.UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641").bytes_le)
            if ctypes.windll.shell32.SHGetKnownFolderPath(
                    ctypes.byref(guid), 0, None, ctypes.byref(buf)) == 0 and buf.value:
                p = Path(buf.value)
                ctypes.windll.ole32.CoTaskMemFree(buf)
                if p.exists():
                    return p
        except Exception:
            pass
    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    return desktop if desktop.exists() else Path.home()


def reveal_in_file_manager(path):
    """Best-effort: show the saved zip in Explorer/Finder so the user can
    find it even if the mail client never opens."""
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{path}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(Path(path).parent)])
    except Exception as e:
        _log(f"[diagnostics] couldn't reveal file: {e}")


def export_diagnostics_zip(note="", reply_email=""):
    """Bundles a fresh snapshot + the running log + config into one zip
    on the Desktop and returns its path. This is the one file a random
    person on the internet can hand back to us when something's wrong
    -- without it, troubleshooting a machine we've never touched means
    guessing blind."""
    desktop = _desktop_dir()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = desktop / f"PC2Sonos-Diagnostics-{stamp}.zip"

    snapshot = system_snapshot()
    log_path = APP_DIR / "pc2sonos.log"

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("snapshot.txt", snapshot)
        if note or reply_email:
            z.writestr("user_report.txt",
                       f"Reply email: {reply_email or '(not given)'}\n\n{note}\n")
        if log_path.exists():
            z.write(log_path, arcname="pc2sonos.log")
        if CONFIG_PATH.exists():
            z.write(CONFIG_PATH, arcname="config.json")
    return out_path


def send_diagnostics(zip_path, note="", reply_email=""):
    """POST the zip to the relay so it lands in the developer's inbox with
    no mail app involved. Returns (ok, error_text). Only ever called after
    the person clicked Accept on a dialog that says it will be sent."""
    if not DIAG_UPLOAD_URL:
        return False, "sending isn't set up in this build"
    try:
        import urllib.request
        from version import VERSION
        req = urllib.request.Request(
            DIAG_UPLOAD_URL, data=Path(zip_path).read_bytes(), method="POST",
            headers={"X-PC2Sonos-Token": DIAG_UPLOAD_TOKEN,
                     "X-PC2Sonos-Filename": Path(zip_path).name,
                     "X-PC2Sonos-Version": VERSION,
                     "X-PC2Sonos-Note": urllib.parse.quote(note[:1500]),
                     "X-PC2Sonos-Reply": urllib.parse.quote(reply_email[:200]),
                     "Content-Type": "application/zip",
                     "User-Agent": f"PC2Sonos/{VERSION}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return (r.status == 200), (None if r.status == 200 else f"HTTP {r.status}")
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def open_diagnostics_email(zip_path):
    """Best-effort: open the PERSON'S OWN default mail app with a message
    already addressed to SUPPORT_EMAIL, subject/body filled in, so all
    they have to do is attach the file we just saved and hit send.

    Deliberately NOT an automatic send: that would require embedding a
    real email account's credentials (SMTP login, or an API key) inside
    a binary that ends up on strangers' computers. PyInstaller .exe's are
    trivially unpacked, so any secret shipped inside one should be
    treated as public -- anyone could pull it out and send mail (or
    worse, spam) as that account. Opening the user's own mail client
    costs nothing and exposes nothing; it just saves them a copy/paste."""
    subject = "PC2Sonos Diagnostics"
    body = (
        f"Attach the file saved to your Desktop: {zip_path.name}\n\n"
        "(Describe what's not working, if anything, below.)\n\n"
    )
    uri = (f"mailto:{SUPPORT_EMAIL}"
           f"?subject={urllib.parse.quote(subject)}"
           f"&body={urllib.parse.quote(body)}")
    reveal_in_file_manager(zip_path)
    try:
        if sys.platform == "win32":
            os.startfile(uri)  # noqa
        else:
            import webbrowser
            webbrowser.open(uri)
        return True
    except Exception as e:
        _log(f"[diagnostics] couldn't open mail client: {e}")
        return False
