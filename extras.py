"""The 1.6 features' web side: their API routes (a Flask blueprint) and the
pieces of the dashboard that go with them, kept out of webapp.py so that
file doesn't grow another thousand lines. webapp.py registers the blueprint
and calls inject() on its page."""

import sys

from flask import Blueprint, jsonify, request

import health
import hotkeys
import call_detect
import sounds
import updater
from audio_engine import get_lan_ip
from config import config, save_config, effective_delay_ms, AUTO_DELAY_MS
from sonos_ctl import speaker_mgr
from version import VERSION
from whats_new import WHATS_NEW, WHATS_NEW_VERSION

bp = Blueprint("extras", __name__)


def _base_url():
    return f"http://{get_lan_ip()}:{config['http_port']}"


def _json():
    return request.get_json(force=True, silent=True) or {}


# --- actions shared by the dashboard, the tray menu and the hotkeys ---

def toggle_mute():
    speaker_mgr.set_muted(not speaker_mgr.muted)
    return speaker_mgr.muted


def take_over():
    return speaker_mgr.reclaim_all(_base_url())


def find_preset(name):
    for p in config.get("presets") or []:
        if p.get("name", "").lower() == str(name).strip().lower():
            return p
    return None


def apply_preset(name):
    preset = find_preset(name)
    if not preset:
        return None
    names = speaker_mgr.apply_preset(preset.get("speakers") or {}, _base_url())
    print(f"[presets] {preset['name']}: {', '.join(names) or 'no speakers'}")
    return names


HOTKEY_ACTIONS = {
    "mute": toggle_mute,
    "take_over": take_over,
    "volume_up": lambda: speaker_mgr.nudge_volume(hotkeys.VOLUME_STEP),
    "volume_down": lambda: speaker_mgr.nudge_volume(-hotkeys.VOLUME_STEP),
    "preset": apply_preset,
}


def start_background(stop_event):
    """Starts the hotkey listener and the call watcher (main.py)."""
    hotkeys.start(stop_event, HOTKEY_ACTIONS)
    call_detect.start(stop_event, speaker_mgr.set_muted)


# --- routes ------------------------------------------------------------

@bp.route("/api/health")
def api_health():
    items = health.run_checks(deep=request.args.get("deep", "1") != "0")
    return jsonify({"items": items, **health.summary(items)})


@bp.route("/api/health/fix", methods=["POST"])
def api_health_fix():
    ok, message = health.apply_fix(str(_json().get("fix", "")), _base_url())
    return jsonify({"ok": ok, "message": message})


@bp.route("/api/presets", methods=["GET", "POST"])
def api_presets():
    if request.method == "POST":
        data = _json()
        name = str(data.get("name", "")).strip()[:40]
        if not name:
            return jsonify({"ok": False, "error": "Give the preset a name."}), 400
        speakers = speaker_mgr.current_preset()
        if not speakers:
            return jsonify({"ok": False, "error": "Switch on the speakers you want in it first."}), 400
        hotkey = str(data.get("hotkey", "")).strip().lower()
        if hotkey and not hotkeys.parse(hotkey):
            return jsonify({"ok": False, "error": "That isn't a shortcut PC2Sonos can use. "
                                                  "Try something like ctrl+alt+1."}), 400
        presets = [p for p in config.get("presets") or [] if p.get("name", "").lower() != name.lower()]
        presets.append({"name": name, "speakers": speakers, "hotkey": hotkey})
        config["presets"] = presets
        save_config(config)
        if hotkeys.manager:
            hotkeys.manager.reload()
    names = {s["uid"]: s["name"] for s in speaker_mgr.list()}
    current = speaker_mgr.current_preset()
    return jsonify({"ok": True, "presets": [
        {"name": p["name"], "hotkey": p.get("hotkey", ""),
         "speakers": [names.get(uid, "a speaker that's off the network") for uid in p.get("speakers", {})],
         "active": bool(current) and set(current) == set(p.get("speakers", {}))}
        for p in config.get("presets") or []]})


@bp.route("/api/presets/apply", methods=["POST"])
def api_presets_apply():
    names = apply_preset(_json().get("name", ""))
    if names is None:
        return jsonify({"ok": False, "error": "No such preset."}), 404
    return jsonify({"ok": True, "speakers": names})


@bp.route("/api/presets/delete", methods=["POST"])
def api_presets_delete():
    name = str(_json().get("name", "")).strip().lower()
    config["presets"] = [p for p in config.get("presets") or [] if p.get("name", "").lower() != name]
    save_config(config)
    if hotkeys.manager:
        hotkeys.manager.reload()
    return jsonify({"ok": True})


@bp.route("/api/mute", methods=["POST"])
def api_mute():
    data = _json()
    if "muted" in data:
        speaker_mgr.set_muted(bool(data["muted"]))
    else:
        toggle_mute()
    return jsonify({"ok": True, "muted": speaker_mgr.muted})


_SETTINGS = ("hotkeys_enabled", "media_volume_keys", "pause_on_calls", "open_in_app_window",
             "astral_screen")


def _show_whats_new():
    return bool(config.get("wizard_done")) and config.get("last_seen_version") != WHATS_NEW_VERSION


@bp.route("/api/extras", methods=["GET", "POST"])
def api_extras():
    if request.method == "POST":
        data = _json()
        for key in _SETTINGS:
            if key in data:
                config[key] = bool(data[key])
        if "astral_hide_after_s" in data:
            try:
                config["astral_hide_after_s"] = max(0, min(3600, int(data["astral_hide_after_s"])))
            except (TypeError, ValueError):
                pass
        if isinstance(data.get("hotkeys"), dict):
            cleaned = {}
            for action in ("mute", "take_over", "volume_up", "volume_down"):
                combo = str(data["hotkeys"].get(action, "")).strip().lower()
                if combo and not hotkeys.parse(combo):
                    return jsonify({"ok": False, "error": f"\"{combo}\" isn't a shortcut PC2Sonos can use. "
                                                          "Try something like ctrl+alt+m."}), 400
                cleaned[action] = combo
            config["hotkeys"] = cleaned
        save_config(config)
        if hotkeys.manager:
            hotkeys.manager.reload()
    mgr = hotkeys.manager
    return jsonify({
        "ok": True,
        "windows": sys.platform == "win32",
        "version": VERSION,
        "muted": speaker_mgr.muted,
        "hotkeys_enabled": bool(config.get("hotkeys_enabled")),
        "hotkeys": config.get("hotkeys") or {},
        "hotkeys_failed": list(mgr.failed) if mgr else [],
        "media_volume_keys": bool(config.get("media_volume_keys")),
        "pause_on_calls": bool(config.get("pause_on_calls")),
        "in_call": call_detect.watcher.in_call if call_detect.watcher else "",
        "cutting_out": health.cutting_out(),
        "astral_screen": bool(config.get("astral_screen", True)),
        "astral_hide_after_s": int(config.get("astral_hide_after_s") or 0),
        "delay_auto": bool(config.get("local_delay_auto")),
        "delay_ms": effective_delay_ms(),
        "delay_auto_ms": AUTO_DELAY_MS.get(config.get("sonos_stream_quality"), AUTO_DELAY_MS["full"]),
        "open_in_app_window": bool(config.get("open_in_app_window", True)),
        "can_install_update": updater.can_install_in_app(),
        "wizard": not config.get("wizard_done"),
        "whats_new": _show_whats_new(),
        "whats_new_version": WHATS_NEW_VERSION,
        "whats_new_items": [{"title": t, "text": x} for t, x in WHATS_NEW],
    })


# Sound reaches the room a little after it passes through here: about this
# long for the PC speakers' own output path, plus the delay they are held
# back by (which is what lines them up with Sonos). The astral screen shows
# each moment of music that much later, so it moves with what is heard.
_HEARD_AFTER_MS = 165


@bp.route("/api/visuals")
def api_visuals():
    import visuals
    from audio_engine import broadcaster
    frame = visuals.now(broadcaster, config)
    frame["lag_ms"] = _HEARD_AFTER_MS + effective_delay_ms()
    return jsonify(frame)


@bp.route("/api/sync/measure", methods=["POST"])
def api_sync_measure():
    import sync_measure
    return jsonify({"ok": True, "started": sync_measure.start()})


@bp.route("/api/sync/status")
def api_sync_status():
    import sync_measure
    return jsonify(sync_measure.get_status())


@bp.route("/api/welcome_sound", methods=["POST"])
def api_welcome_sound():
    return jsonify({"ok": True, "seconds": sounds.play_chime(short=bool(_json().get("short")))})


@bp.route("/api/wizard/done", methods=["POST"])
def api_wizard_done():
    config["wizard_done"] = True
    config["last_seen_version"] = WHATS_NEW_VERSION  # a new install doesn't need "what's new" too
    save_config(config)
    return jsonify({"ok": True})


@bp.route("/api/whats_new/seen", methods=["POST"])
def api_whats_new_seen():
    config["last_seen_version"] = WHATS_NEW_VERSION
    save_config(config)
    return jsonify({"ok": True})


@bp.route("/api/update/install", methods=["POST"])
def api_update_install():
    ok, message = updater.start_install()
    return jsonify({"ok": ok, "message": message})
