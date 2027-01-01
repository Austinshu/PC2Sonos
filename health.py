"""Self-diagnosis: the checks a person would otherwise have to send a
diagnostics report to get, run by the app itself, each with a plain-language
explanation and -- where the app can do it -- a one-click fix.

run_checks() returns a list of
    {"id", "status": "ok" | "warn" | "bad", "title", "detail", "fix", "fix_label"}
("fix" is an id for apply_fix(), or "" when there is nothing to press).
Nothing here leaves the local network: the only traffic is a ping to each
Sonos speaker."""

import re
import subprocess
import sys
import threading
import time

from config import config, save_config


def _item(cid, status, title, detail="", fix="", fix_label=""):
    return {"id": cid, "status": status, "title": title, "detail": detail,
            "fix": fix, "fix_label": fix_label}


# --- cutting out --------------------------------------------------------
# Every time a speaker runs dry and has to be restarted, or falls so far
# behind that audio is skipped, is noted here. A couple of those in ten
# minutes on an uncompressed stream is a Wi-Fi link that can't keep up, and
# the dashboard says so in a banner with the one-press cure (Low bandwidth).

CUTOUT_WINDOW_S = 600
CUTOUTS_TO_WARN = 2
_cutouts = []           # (monotonic time, speaker uid)
_cutouts_lock = threading.Lock()


def note_cutout(uid, now=None):
    now = time.monotonic() if now is None else now
    with _cutouts_lock:
        _cutouts.append((now, uid))
        del _cutouts[:-200]


def cutting_out(now=None):
    """Names of the speakers that keep cutting out, when switching to Low
    bandwidth would help -- empty once that is already the setting."""
    if config.get("sonos_stream_quality") == "compressed":
        return []
    now = time.monotonic() if now is None else now
    with _cutouts_lock:
        recent = [uid for t, uid in _cutouts if now - t <= CUTOUT_WINDOW_S]
    from sonos_ctl import speaker_mgr
    names = []
    for uid in dict.fromkeys(recent):
        if recent.count(uid) >= CUTOUTS_TO_WARN:
            names.append(speaker_mgr.names.get(uid, "A speaker"))
    return names


# --- Windows sound -----------------------------------------------------

def _check_cable():
    import audio_engine
    idx, info = audio_engine.find_loopback_device("CABLE Input")
    if idx is None:
        idx, info = audio_engine.find_device_index(config["capture_device_substr"], want_input=True)
    if idx is None:
        return [_item("cable", "bad", "The virtual audio cable isn't installed",
                      "PC2Sonos listens to your PC through VB-Audio Virtual Cable. "
                      "Run the PC2Sonos installer again and it will install it.")]
    out = [_item("cable", "ok", "Virtual audio cable is installed")]
    status = audio_engine.get_capture_status()
    rate = status.get("rate") if status.get("method") in ("loopback", "recording") else None
    rate = rate or int(info.get("defaultSampleRate") or 0)
    if rate > 48000:
        out.append(_item("cable_rate", "warn", f"The cable is set to {rate:,} Hz",
                         "That works, but 48,000 Hz is what Sonos plays, and anything higher only "
                         "costs CPU. In the window that opens: CABLE Input > Properties > Advanced "
                         "> 2 channel, 16 bit, 48000 Hz.",
                         "sound_settings", "Open Sound settings"))
    return out


def _check_default_output():
    from windows_audio import current_default_playback_name
    name = current_default_playback_name()
    if not name:
        return []
    low = name.lower()
    if "cable input" in low:
        return [_item("default_output", "ok", "Windows is playing into PC2Sonos")]
    if "cable in" in low:
        # "CABLE In 16ch": a second endpoint of the same driver. Sound sent
        # there never reaches the one PC2Sonos reads.
        return [_item("default_output", "bad", f"Windows is playing to \"{name}\"",
                      "That is the cable's 16-channel input, which PC2Sonos can't hear. "
                      "It needs to be \"CABLE Input\".",
                      "default_output", "Switch to CABLE Input")]
    import audio_engine
    if audio_engine.get_capture_status().get("method") == "process" or config.get("capture_mode") == "apps":
        return [_item("default_output", "ok", f"Windows is playing to \"{name}\"",
                      "PC2Sonos is capturing programs directly, so this is fine.")]
    return [_item("default_output", "bad", f"Windows is playing to \"{name}\"",
                  "Sound only reaches Sonos when Windows plays into PC2Sonos's virtual cable.",
                  "default_output", "Switch to CABLE Input")]


def _check_capture():
    import audio_engine
    status = audio_engine.get_capture_status()
    method = status.get("method")
    if not method:
        return [_item("capture", "bad", "PC2Sonos isn't capturing any sound yet",
                      "It keeps trying by itself. If this stays, restart PC2Sonos.")]
    if method == "process" and config.get("capture_mode") != "apps":
        return [_item("capture", "ok", "Capturing every program directly",
                      "The cable returned silence on this PC, so PC2Sonos switched "
                      "to capturing programs directly. Nothing to do.")]
    if method == "recording" and status.get("fallback_reason"):
        return [_item("capture", "warn", "Using the backup capture method",
                      f"{status['fallback_reason']}. Sound still works, but Windows "
                      "shows the microphone as in use while PC2Sonos runs.")]
    return [_item("capture", "ok", "Capturing your PC's sound")]


# --- Sonos -------------------------------------------------------------

def _check_speakers():
    from sonos_ctl import speaker_mgr
    speakers = speaker_mgr.list()
    if not speakers:
        return [_item("speakers", "bad", "No Sonos speakers found",
                      "Check that the speakers are on and on the same network as this PC. "
                      "A guest network, VPN or separate VLAN hides them.",
                      "rescan", "Search again")], []
    on = [s for s in speakers if s["enabled"]]
    out = []
    if not on:
        out.append(_item("speakers", "warn", "No speaker is switched on",
                         "Turn on at least one speaker under Sonos speakers."))
    else:
        out.append(_item("speakers", "ok",
                         f"{len(on)} speaker{'s' if len(on) != 1 else ''} switched on"))
    taken = [s for s in on if s["other_source"]]
    if taken:
        out.append(_item("taken", "warn",
                         ", ".join(f"{s['name']} is on {s['other_source']}" for s in taken),
                         "Something else took the speaker over.",
                         "take_over", "Play PC audio on Sonos"))
    idle = [s for s in on if not s["streaming"] and not s["other_source"]]
    if idle:
        out.append(_item("idle", "warn",
                         ", ".join(s["name"] for s in idle) + " isn't playing PC audio",
                         "PC2Sonos restarts a stopped speaker by itself within a few seconds.",
                         "take_over", "Start it now"))
    dropping = [s for s in on if s["dropout_count"] >= 3]
    if dropping and config.get("sonos_stream_quality") != "compressed":
        out.append(_item("dropouts", "warn",
                         ", ".join(s["name"] for s in dropping) + " keeps dropping out",
                         "Low bandwidth sends a sixth of the data, which a busy Wi-Fi "
                         "network copes with far better, but sound then arrives about 1.5 seconds late.",
                         "low_bandwidth", "Switch to Low bandwidth"))
    return out, on


_PING_LOSS = re.compile(r"\((\d+)%")
_PING_AVG = re.compile(r"(?:Average|Moyenne|Mittelwert|Media)\D*(\d+)\s*ms", re.I)


def ping(ip, count=4):
    """(loss percent, average ms or None) for a few pings, or None if ping
    itself couldn't run."""
    if sys.platform == "win32":
        cmd = ["ping", "-n", str(count), "-w", "700", ip]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        cmd, flags = ["ping", "-c", str(count), "-W", "1", ip], 0
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=count * 2 + 4,
                             creationflags=flags).stdout
    except Exception:
        return None
    loss = _PING_LOSS.search(out)
    if not loss:
        return None
    avg = _PING_AVG.search(out)
    if not avg:
        # other languages: the last "= Nms" on the statistics line is the average
        nums = re.findall(r"=\s*(\d+)\s*ms", out)
        avg_ms = int(nums[-1]) if nums else None
    else:
        avg_ms = int(avg.group(1))
    return int(loss.group(1)), avg_ms


def _check_network(speakers, pinger=ping):
    out = []
    for s in speakers:
        if not s.get("ip"):
            continue
        res = pinger(s["ip"])
        if res is None:
            continue
        loss, avg = res
        cid = "net_" + s["uid"]
        if loss >= 100:
            out.append(_item(cid, "bad", f"{s['name']} isn't answering",
                             "It may be off, asleep or on another network."))
        elif loss > 0 or (avg is not None and avg > 80):
            detail = (f"{loss}% of test messages were lost" if loss else f"Replies take {avg} ms")
            fix = ("low_bandwidth", "Switch to Low bandwidth") \
                if config.get("sonos_stream_quality") != "compressed" else ("", "")
            out.append(_item(cid, "warn", f"Weak connection to {s['name']}",
                             detail + ". Sound may cut out. Moving the speaker or the router "
                             "closer, or wiring the speaker, fixes this at the source."
                             + (" Low bandwidth adds about 1.5 seconds of delay." if fix[0] else ""), *fix))
        else:
            out.append(_item(cid, "ok", f"Good connection to {s['name']}",
                             f"{avg} ms, nothing lost" if avg is not None else "Nothing lost"))
    return out


def _check_update():
    from updater import get_status
    s = get_status()
    if s.get("update_available"):
        return [_item("update", "warn", f"PC2Sonos {s['latest_version']} is available",
                      f"You have {s['current_version']}.", "update", "Update now")]
    return []


def _check_level(speakers):
    import audio_engine
    if speakers and audio_engine.broadcaster.quiet_for() > 20:
        return [_item("level", "warn", "Nothing is playing on this PC right now",
                      "Play something. If a program is playing and this stays, that program "
                      "may be set to a different output in Windows' volume mixer.")]
    return []


def run_checks(deep=True):
    """Everything, worst first. deep=False skips the pings (instant)."""
    out = []

    def add(fn, *args):
        try:
            out.extend(fn(*args))
        except Exception as e:
            print(f"[health] {fn.__name__} failed: {e}")

    on = []
    if sys.platform == "win32":
        add(_check_cable)
        add(_check_default_output)
    add(_check_capture)
    try:
        items, on = _check_speakers()
        out.extend(items)
    except Exception as e:
        print(f"[health] speakers check failed: {e}")
    if deep:
        add(_check_network, on)
    add(_check_level, on)
    add(_check_update)
    order = {"bad": 0, "warn": 1, "ok": 2}
    return sorted(out, key=lambda i: order[i["status"]])


def summary(items):
    bad = sum(i["status"] == "bad" for i in items)
    warn = sum(i["status"] == "warn" for i in items)
    return {"bad": bad, "warn": warn,
            "status": "bad" if bad else "warn" if warn else "ok"}


def apply_fix(fix, base_url):
    """Does the thing a check's button offers. Returns (ok, message)."""
    from sonos_ctl import speaker_mgr
    if fix == "default_output":
        from windows_audio import set_default_playback
        ok, detail = set_default_playback("CABLE Input")
        return ok, (f"Windows is now playing to {detail}." if ok else f"Couldn't switch: {detail}")
    if fix == "take_over":
        names = speaker_mgr.reclaim_all(base_url)
        return bool(names), ("Playing PC audio on " + ", ".join(names) + "." if names
                             else "No speaker is switched on.")
    if fix == "low_bandwidth":
        config["sonos_stream_quality"] = "compressed"
        save_config(config)
        _cutouts.clear()
        speaker_mgr.reconnect_all_streaming(base_url)
        return True, "Switched to Low bandwidth."
    if fix == "rescan":
        speaker_mgr.request_rescan()
        return True, "Searching for speakers..."
    if fix == "sound_settings":
        try:
            subprocess.Popen(["control", "mmsys.cpl,,0"])
            return True, "Opened Windows' Sound settings."
        except Exception as e:
            return False, f"Couldn't open Sound settings: {e}"
    if fix == "update":
        import updater
        ok, msg = updater.start_install()
        return ok, msg
    return False, "Unknown fix."
