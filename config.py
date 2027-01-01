import json
import os
import shutil
import sys
import threading
from pathlib import Path

# %ProgramData%\PC2Sonos (normally C:\ProgramData\PC2Sonos): a per-machine
# data folder that is NEVER touched by OneDrive's Known Folder Move, unlike
# Desktop/Documents/Pictures -- those get silently redirected into OneDrive
# on any PC with "Backup" turned on, which previously meant this app's
# config/log lived inside a cloud-synced folder without anyone choosing
# that. ProgramData also needs no elevation to write into once the folder
# itself exists (see setup_installer.py, which creates it during the
# elevated install and grants standard users write access), so the app
# can keep saving config.json during normal, unelevated use. The actual
# PC2Sonos.exe/PC2Sonos-Uninstall.exe binaries live elsewhere (Program
# Files by default) -- this is just the small, frequently-rewritten data
# file, kept separate because Program Files itself can't be written to
# without elevation.
# On Linux it is the XDG config directory, ~/.config/PC2Sonos.
if sys.platform.startswith("linux"):
    APP_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "PC2Sonos"
else:
    APP_DIR = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "PC2Sonos"
CONFIG_PATH = APP_DIR / "config.json"

# Optional dashboard password. Kept in its own file, NOT in config.json,
# on purpose: config.json is bundled verbatim into the diagnostics zip
# (see diagnostics.export_diagnostics_zip) that users email to support --
# a password in there would ride along in every submission. This file is
# never read by diagnostics and is git-ignored. One line of plain text;
# if the file is missing or empty the dashboard has no password.
PASSWORD_PATH = APP_DIR / "dashboard_password.txt"

# Every location this data has lived in before, oldest first -- checked in
# order so an upgrade from ANY prior version carries the existing config
# forward instead of silently starting over.
_OLD_APP_DIRS = [
    Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Documents" / "PC2Sonos",
    Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PC2Sonos",
]


# Every build before this one shipped with local_delay_ms defaulting to
# this -- so a config carried forward from an old install that never had
# its delay touched would still say 1500, even though a genuinely fresh
# install now starts at 0. That's not a real, deliberately-chosen value,
# just a stale old default that happened to get written to disk the
# first time the app ran -- migration below resets exactly this one
# value (and only this exact value) back to the new default, while still
# preserving anything the person actually did configure: which speakers
# are enabled, per-speaker volumes, or a delay they set to anything else,
# including one that happens to also be 1500 by deliberate choice being
# indistinguishable from the stale case -- an acceptable tradeoff since
# the whole point of the new default is that unedited installs should
# land on 0, not on a number nobody chose.
_STALE_OLD_DEFAULT_DELAY_MS = 1500


def _migrate_from_old_locations():
    """One-time migration for anyone upgrading from a version of PC2Sonos
    that stored config.json in Documents (OneDrive-synced, if Documents
    is redirected there -- the reason this moved again) or, before that,
    %LOCALAPPDATA%. Without this, upgrading would silently orphan the
    existing config -- tuned delay, which speakers were enabled, per-
    speaker volumes -- and start over from scratch."""
    if CONFIG_PATH.exists():
        return
    for old_dir in _OLD_APP_DIRS:
        old_config = old_dir / "config.json"
        if old_config.exists():
            try:
                APP_DIR.mkdir(parents=True, exist_ok=True)
                shutil.copy2(old_config, CONFIG_PATH)
                with open(CONFIG_PATH, "r") as f:
                    migrated = json.load(f)
                if migrated.get("local_delay_ms") == _STALE_OLD_DEFAULT_DELAY_MS:
                    migrated["local_delay_ms"] = 0
                    with open(CONFIG_PATH, "w") as f:
                        json.dump(migrated, f, indent=2)
            except Exception:
                pass
            return


APP_DIR.mkdir(parents=True, exist_ok=True)
if sys.platform == "win32":
    _migrate_from_old_locations()

DEFAULT_CONFIG = {
    # Substring match against device names. VB-Audio Virtual Cable's
    # recording endpoint is normally named "CABLE Output" on Windows. On
    # Linux it is the monitor of the virtual output linux_audio.py creates.
    "capture_device_substr": "PC2Sonos" if sys.platform.startswith("linux") else "CABLE Output",
    # Windows only. "loopback" (default) reads the audio Windows is sending
    # to the virtual cable's *playback* side ("CABLE Input") through WASAPI
    # loopback, which Windows does NOT treat as microphone access.
    # "recording" is the original method: open the cable's *recording* side
    # (capture_device_substr, "CABLE Output"), which Windows gates behind
    # the Microphone privacy permission and shows as the mic being in use
    # the entire time PC2Sonos runs. Loopback quietly falls back to
    # "recording" if it can't be used (see audio_engine.get_capture_status).
    # Ignored on Linux.
    "capture_method": "loopback" if sys.platform == "win32" else "recording",
    # Set by the app itself once it has caught the cable's loopback returning
    # silence on this PC, so whole-system capture goes straight to capturing
    # all programs directly. Choosing a capture method again clears it.
    "loopback_silent": False,
    # --- 1.6 ---
    # Saved speaker line-ups: [{"name": str, "speakers": {uid: volume}}]
    "presets": [],
    # Global keyboard shortcuts (Windows). Off until switched on in the
    # dashboard, so nothing grabs a key combination unasked.
    "hotkeys_enabled": False,
    "hotkeys": {"mute": "ctrl+alt+m", "take_over": "ctrl+alt+p",
                "volume_up": "ctrl+alt+up", "volume_down": "ctrl+alt+down"},
    # The keyboard's own volume keys move the Sonos volume instead of
    # Windows' (which is the virtual cable while PC2Sonos runs).
    "media_volume_keys": False,
    # Mute Sonos while a call or meeting app is using the microphone.
    "pause_on_calls": False,
    # Open the dashboard in its own window instead of a browser tab.
    "open_in_app_window": True,
    # the moving astral scene behind the dashboard, driven by the music
    # (off unless someone switches it on: it costs graphics power)
    "astral_screen": False,
    "astral_opt_in": True,   # marks a config from after it became opt-in
    # hide the dashboard's controls after this many seconds untouched, so
    # only the scene shows (0 = never)
    "astral_hide_after_s": 0,
    # First-run setup and the "what's new" panel
    "wizard_done": False,
    "last_seen_version": "",
    # Which local output device(s) get the delayed PC-speaker feed, as a
    # list of device names/substrings. Empty (the default) = auto-pick the
    # first real (non-virtual) WASAPI output device, same as always. More
    # than one entry plays the same delayed audio out of every one of them
    # at once, each independently opened and buffered -- see
    # audio_engine.restart_render.
    "render_devices": [],
    # "system" (default): capture whatever's playing through the virtual
    # cable, i.e. everything. "apps": capture and mix together only the
    # apps named in capture_target_names (see per_app_audio.py), by exe
    # name rather than PID since a relaunched app gets a new PID every
    # time. Each named app is captured independently and joins/leaves the
    # mix as it starts/exits -- one missing/uncapturable app doesn't take
    # the others down with it. Falls back to "system" at runtime if
    # per-app capture isn't available on this system at all.
    "capture_mode": "system",
    "capture_target_names": [],
    # How long (ms) to hold back the LOCAL speaker output so it lines up
    # with the Sonos speakers. This is the number the dashboard slider
    # controls. Starts at 0 on a fresh install -- use the Auto button (or
    # drag the slider up by ear) to find the right value for your setup.
    "local_delay_ms": 0,
    # True: the PC speakers are held back by AUTO_DELAY_MS for the current
    # streaming quality (see effective_delay_ms) and local_delay_ms is
    # ignored. False: local_delay_ms is used as it stands -- someone set it.
    "local_delay_auto": True,
    # Volume for the LOCAL (PC speaker) path only, 0.0-1.0 -- the plain
    # volume slider on the dashboard's main page. 1.0 (the default) plays
    # the audio at its original level; lower turns it down. Sonos speakers
    # have their own independent volumes (config['speakers'][uid]).
    "local_volume": 1.0,
    # Windows: PC2Sonos's own volume (0-1) for a PC speaker whose Windows
    # volume can't be changed (see windows_audio.get_endpoint_volume),
    # keyed by device name. Every other PC speaker's volume is its Windows
    # volume, so it isn't kept here.
    "local_device_volumes": {},
    # BOOST for the local path, 1.0-5.0 (Advanced on the dashboard): for an
    # aux/line-out speaker that's too quiet even at full volume. 1.0 (the
    # default) = no boost. It multiplies local_volume, and is deliberately
    # a separate setting so nothing that turns the volume up and down (the
    # master volume slider included) can ever push it into the range where
    # it can stress speakers. Older builds had ONE value here spanning
    # 0-500%, with the part below 1.0 acting as volume -- see
    # _migrate_local_volume.
    "local_render_gain": 1.0,
    # Bass/mid/treble EQ, LOCAL speaker path only (0.0 dB = flat/off,
    # each -24..+24 in the dashboard, with a warning past +/-6). Sonos
    # speakers already have their own Bass/Treble controls in the Sonos
    # app/hardware -- this never touches what gets sent to Sonos, only
    # what audio_engine.py plays out to your real PC speakers/headphones.
    "local_eq_bass_db": 0.0,
    "local_eq_mid_db": 0.0,
    "local_eq_treble_db": 0.0,
    "sample_rate": 44100,
    "channels": 2,
    "sample_width": 2,  # bytes (16-bit PCM)
    "http_port": 5757,
    # Extra host names the dashboard answers to. IP addresses, this PC's own
    # name and local-network names (.local, .lan) always work; this is only
    # for some other name, e.g. one set up in a VPN or custom DNS. See
    # webapp.block_foreign_requests.
    "dashboard_hostnames": [],
    # What is sent to Sonos (never the local PC-speaker path):
    #   "full" (default) -- uncompressed stereo, 1.5Mbps: the lowest delay,
    #       so Sonos stays closest to the PC. Low bandwidth was the default
    #       for a while; the second it adds (the reserve it needs not to cut
    #       out, see webapp.STREAM_FORMATS) was noticeable out of sync.
    #   "compressed" -- MP3 at 256kbps, a sixth of the data, for a speaker
    #       on Wi-Fi too busy for "full". The dashboard offers this switch
    #       in a banner when it sees a speaker cutting out (health.py).
    #   "reduced" -- uncompressed mono, half of "full".
    "sonos_stream_quality": "full",
    # Uncompressed only: how much audio (ms) a speaker is handed the moment
    # it connects, on top of what it buffers by itself (about 0.3s). That is
    # its reserve against Wi-Fi hiccups -- and exactly that much extra delay.
    "sonos_reserve_ms": 0,
    "speakers": {},  # uid -> {"enabled": bool, "volume": int}
    # Normally the app finds speakers by SSDP multicast and these stay
    # empty. They only matter when the Sonos speakers are on a different
    # subnet / VLAN (e.g. an IoT VLAN) than this PC: routers don't forward
    # SSDP multicast across VLANs, so automatic discovery finds nothing,
    # but unicast control still works. Put ONE speaker's IP in
    # sonos_seed_ips (give it a DHCP reservation) -- the app reaches it
    # directly and learns the whole household from it. sonos_scan_cidrs
    # is an alternative: a subnet in CIDR form (e.g. "10.0.20.0/24") that
    # gets a unicast port-1400 sweep when no seed is reachable.
    "sonos_seed_ips": [],
    "sonos_scan_cidrs": [],
    # Filled in automatically: speaker IPs reached last run, tried first at
    # launch when multicast discovery finds nothing.
    "last_known_speaker_ips": [],
    # Startup behavior -----------------------------------------------------
    # default_speaker_ip: if set, PC2Sonos talks to this one speaker
    # directly at launch instead of waiting for a discovery pass -- audio
    # starts in ~1-2s instead of ~15-20s. Give that speaker a DHCP
    # reservation. default_speaker_uid is filled in automatically the
    # first time we reach it, and is then used to notice if DHCP later
    # hands that IP to a different device (in which case the IP is
    # ignored and normal discovery takes over). Blank = today's behavior.
    "default_speaker_ip": "",
    "default_speaker_uid": "",
    # "auto" = keep re-scanning the network every 15s in the background.
    # "on_demand" = once the default speaker is up, stop the background
    # loop; only re-scan at startup and when the dashboard asks. Useful
    # if you only ever stream to the one speaker.
    "discovery_mode": "auto",
    # When a brand-new speaker is discovered, start streaming to it right
    # away (true, the default -- a fresh install lights up every speaker
    # and you turn off the ones you don't want) or leave it off until you
    # enable it in the dashboard (false). The default speaker is always
    # enabled regardless.
    "new_speakers_default_enabled": True,
    # Flipped to true after the app's first successful launch. While
    # false, the dashboard opens in the browser automatically; after
    # that, use the tray icon (a startup toast still says it's running).
    "has_launched_before": False,
    # Switch the default output to the virtual cable (Windows: VB-Cable via
    # windows_audio.py; Linux: linux_audio.py) at every launch. The dashboard
    # has a checkbox to turn this off for people who'd rather pick the
    # default themselves. Linux also remembers what it was so quitting can
    # put it back.
    "manage_default_output": True,
    "previous_default_output": "",
    # Donation nag state -- see webapp.py's /api/donate/* routes. Once
    # donated is True, the weekly popup stops forever; last_donate_prompt_at
    # (unix seconds, 0 = never) just throttles it to once a week otherwise.
    "donated": False,
    "last_donate_prompt_at": 0,
    # Party Mode (party_mode.py): volume follows how loud the room is.
    # Off after every restart; only these settings persist.
    "party_mic": "",          # name substring; empty = the default microphone
    "party_min_pct": 70,      # overall volume when the room is quiet
    "party_max_pct": 140,     # overall volume once the room is at "full party"
    "party_distance_ft": 3,   # how far the mic is from the crowd; far = boosted to compensate
    "party_boost_db": 0,      # software mic boost (0-30 dB) for a far-away mic
    "party_full_level": 60,   # room level (0-100) that counts as full party
}

_lock = threading.RLock()


def _migrate_single_app_capture(cfg):
    """Older builds could only capture exactly one app at a time
    (capture_mode='process' + a single capture_target_name). The
    multi-app picker replaces that with capture_mode='apps' +
    capture_target_names (a list) -- carry an existing single selection
    forward as a one-item list instead of silently dropping it on
    upgrade."""
    old_target = cfg.pop("capture_target_name", None)
    if cfg.get("capture_mode") == "process":
        cfg["capture_mode"] = "apps" if old_target else "system"
        if old_target and not cfg.get("capture_target_names"):
            cfg["capture_target_names"] = [old_target]


def _migrate_local_volume(loaded, merged):
    """Older builds had a single local_render_gain covering 0-500%: below
    100% it turned the PC speakers down, above 100% it boosted them. Volume
    (local_volume, 0-100%) and boost (local_render_gain, 100-500%) are now
    separate settings, so carry a value below 1.0 over as the volume and
    leave the boost off -- while a boost above 1.0 simply stays the boost."""
    if "local_volume" not in loaded and merged.get("local_render_gain", 1.0) < 1.0:
        merged["local_volume"] = merged["local_render_gain"]
        merged["local_render_gain"] = 1.0


def _migrate_render_device(loaded, merged):
    """Older builds picked exactly one local output via render_device_substr
    (blank = auto-pick). render_devices (a list) replaces it -- carry a
    non-blank choice forward as a one-item list; blank stays auto-pick
    (an empty list) exactly as before."""
    old_substr = merged.pop("render_device_substr", None)
    if "render_devices" not in loaded and old_substr:
        merged["render_devices"] = [old_substr]


def is_device_list(value):
    """True for what render_devices may hold: a list of device names."""
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def load_config():
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r") as f:
                cfg = json.load(f)
            merged = {**DEFAULT_CONFIG, **cfg}
            _migrate_single_app_capture(merged)
            _migrate_local_volume(cfg, merged)
            _migrate_render_device(cfg, merged)
            # someone already using PC2Sonos doesn't need the first-run
            # setup when they update to the version that introduced it
            if "wizard_done" not in cfg and cfg.get("has_launched_before"):
                merged["wizard_done"] = True
            # 1.6.0 switched the astral screen on for everyone and saved that.
            # Keep it only for someone who shows signs of using it.
            if "astral_opt_in" not in cfg:
                merged["astral_screen"] = bool(cfg.get("astral_screen") and cfg.get("astral_hide_after_s"))
            # a delay someone set (or calibrated) before this existed is
            # theirs to keep; only an untouched 0 becomes automatic
            if "local_delay_auto" not in cfg and cfg.get("has_launched_before"):
                merged["local_delay_auto"] = not cfg.get("local_delay_ms")
            # anything else here used to crash the audio engine at every
            # launch; fall back to auto-pick instead
            if not is_device_list(merged["render_devices"]):
                merged["render_devices"] = []
            return merged
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


# How long after the PC a Sonos speaker plays each sound, per streaming
# quality: what the PC speakers are held back by so the two land together.
# Measured with a microphone in the room (PC speakers vs a Sonos Ray on
# Wi-Fi), the gap was about 130 ms uncompressed and 1530 ms compressed.
# Uncompressed is 0 anyway, by the owner's choice: the PC speakers play at
# once and may lead by that much. "Measure with microphone" or a number of
# one's own still closes the gap. Compressed can't be left apart.
AUTO_DELAY_MS = {"full": 0, "reduced": 0, "compressed": 1530}


def effective_delay_ms(cfg=None):
    """The delay the PC-speaker path should apply right now."""
    cfg = config if cfg is None else cfg
    if cfg.get("local_delay_auto"):
        return AUTO_DELAY_MS.get(cfg.get("sonos_stream_quality"), AUTO_DELAY_MS["full"])
    try:
        return max(0, int(cfg.get("local_delay_ms") or 0))
    except (TypeError, ValueError):
        return 0


def save_config(cfg):
    with _lock:
        tmp = CONFIG_PATH.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        tmp.replace(CONFIG_PATH)


config = load_config()
