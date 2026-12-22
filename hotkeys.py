"""Global keyboard shortcuts (Windows): mute Sonos, take the speakers back,
volume up/down, and saved presets -- from any program, without opening the
dashboard. Also, optionally, the keyboard's own volume keys.

Uses RegisterHotKey, so only the exact combinations the user switched on
are seen; nothing else typed on the keyboard ever reaches PC2Sonos."""

import sys
import threading
import time

from config import config

MODIFIERS = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002, "shift": 0x0004, "win": 0x0008}
_NOREPEAT = 0x4000
KEYS = {
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "space": 0x20,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "insert": 0x2D, "delete": 0x2E, "pause": 0x13,
    "volumeup": 0xAF, "volumedown": 0xAE, "volumemute": 0xAD,
}
KEYS.update({f"f{i}": 0x6F + i for i in range(1, 25)})
KEYS.update({chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)})   # letters
KEYS.update({str(d): 0x30 + d for d in range(10)})

VOLUME_STEP = 3


def parse(combo):
    """'ctrl+alt+m' -> (modifier flags, virtual key), or None if it isn't a
    combination that can be registered. A plain letter or digit with no
    modifier is refused: it would take that key away from every program."""
    parts = [p.strip().lower() for p in str(combo or "").split("+") if p.strip()]
    if not parts:
        return None
    mods = 0
    for p in parts[:-1]:
        if p not in MODIFIERS:
            return None
        mods |= MODIFIERS[p]
    key = KEYS.get(parts[-1])
    if key is None:
        return None
    if not mods and (len(parts[-1]) == 1):
        return None
    return mods, key


def wanted():
    """[(action, combo)] for everything that should be registered now."""
    out = []
    if config.get("hotkeys_enabled"):
        for action, combo in (config.get("hotkeys") or {}).items():
            if combo:
                out.append((action, combo))
        for preset in config.get("presets") or []:
            if preset.get("hotkey"):
                out.append(("preset:" + preset["name"], preset["hotkey"]))
    if config.get("media_volume_keys"):
        out += [("volume_up", "volumeup"), ("volume_down", "volumedown"), ("mute", "volumemute")]
    return out


class HotkeyManager:
    def __init__(self, actions):
        self._actions = actions     # name -> callable; "preset" takes the preset's name
        self._reload = threading.Event()
        self._reload.set()
        self.failed = []            # combos Windows refused (already taken)
        self.active = []

    def reload(self):
        """Call after the shortcut settings change."""
        self._reload.set()

    def run_action(self, action):
        try:
            if action.startswith("preset:"):
                self._actions["preset"](action[len("preset:"):])
            else:
                self._actions[action]()
        except Exception as e:
            print(f"[hotkeys] {action} failed: {e}")

    def run(self, stop_event):
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        registered = {}   # id -> action
        msg = wintypes.MSG()
        last_fire = {}
        while not stop_event.is_set():
            if self._reload.is_set():
                self._reload.clear()
                for hid in registered:
                    user32.UnregisterHotKey(None, hid)
                registered, failed, active = {}, [], []
                for i, (action, combo) in enumerate(wanted(), start=1):
                    parsed = parse(combo)
                    if not parsed:
                        failed.append(combo)
                        continue
                    mods, key = parsed
                    # the volume keys repeat while held, like a real volume control
                    flags = mods if key in (0xAF, 0xAE) else mods | _NOREPEAT
                    if user32.RegisterHotKey(None, i, flags, key):
                        registered[i] = action
                        active.append(combo)
                    else:
                        failed.append(combo)
                self.failed, self.active = failed, active
                if failed:
                    print(f"[hotkeys] couldn't register: {', '.join(failed)} (in use by another program?)")
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == 0x0312 and msg.wParam in registered:   # WM_HOTKEY
                    action = registered[msg.wParam]
                    now = time.monotonic()
                    # a held volume key fires ~30 times a second: each press
                    # is a network call to every speaker, so pace them
                    if now - last_fire.get(action, 0) >= 0.12:
                        last_fire[action] = now
                        threading.Thread(target=self.run_action, args=(action,), daemon=True).start()
            time.sleep(0.03)
        for hid in registered:
            user32.UnregisterHotKey(None, hid)


manager = None


def start(stop_event, actions):
    global manager
    if sys.platform != "win32":
        return None
    manager = HotkeyManager(actions)
    threading.Thread(target=manager.run, args=(stop_event,), daemon=True).start()
    return manager
