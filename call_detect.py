"""Notices when a call or meeting is on, so Sonos can go quiet for it.

Windows records which programs are using the microphone right now (it is
what the taskbar's microphone indicator reads). This only READS that record;
PC2Sonos itself never opens the microphone for it."""

import sys
import threading

from config import config

# Programs whose microphone use means "a call". Deliberately not every
# program: a game's voice chat or a recorder shouldn't mute the music.
CALL_APPS = ("teams", "zoom", "discord", "skype", "slack", "webex", "whatsapp",
             "telegram", "signal", "facetime", "gotomeeting", "ringcentral",
             # meetings in a browser (Google Meet and the like)
             "chrome", "msedge", "firefox", "brave", "opera")

_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"


def apps_using_microphone():
    """Names of the programs with the microphone open right now."""
    if sys.platform != "win32":
        return []
    import winreg
    found = []

    def scan(path):
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
        except OSError:
            return
        with key:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                if name == "NonPackaged":
                    scan(path + "\\NonPackaged")
                    continue
                try:
                    with winreg.OpenKey(key, name) as sub:
                        if winreg.QueryValueEx(sub, "LastUsedTimeStop")[0] == 0:
                            found.append(name.split("#")[-1])
                except OSError:
                    pass

    scan(_KEY)
    return found


def call_app(names=None):
    """The call app that is using the microphone, or ''."""
    for name in (apps_using_microphone() if names is None else names):
        low = name.lower()
        if "pc2sonos" in low:
            continue  # Party Mode's own microphone use
        for app in CALL_APPS:
            if app in low:
                return name.rsplit(".", 1)[0] if low.endswith(".exe") else name
    return ""


class CallWatcher:
    """Mutes Sonos when a call starts and unmutes it when the call ends --
    only if it was this that muted it, and only while the setting is on."""

    def __init__(self, set_muted, detect=call_app):
        self._set_muted = set_muted
        self._detect = detect
        self.in_call = ""        # the app, while a call is on
        self._muted_by_us = False
        self._clear_ticks = 0

    def tick(self):
        if not config.get("pause_on_calls"):
            if self._muted_by_us:
                self._muted_by_us = False
                self._set_muted(False)
            self.in_call = ""
            return
        app = self._detect()
        if app:
            self._clear_ticks = 0
            if not self.in_call:
                print(f"[calls] {app} is using the microphone: muting Sonos")
                self._set_muted(True)
                self._muted_by_us = True
            self.in_call = app
        elif self.in_call:
            # the microphone is released for a moment when a call app
            # switches devices: wait for it to stay released
            self._clear_ticks += 1
            if self._clear_ticks >= 2:
                print("[calls] call ended: unmuting Sonos")
                self.in_call = ""
                if self._muted_by_us:
                    self._muted_by_us = False
                    self._set_muted(False)

    def run(self, stop_event, interval=2.0):
        while not stop_event.wait(interval):
            try:
                self.tick()
            except Exception as e:
                print(f"[calls] check failed: {e}")


watcher = None


def start(stop_event, set_muted):
    global watcher
    if sys.platform != "win32":
        return None
    watcher = CallWatcher(set_muted)
    threading.Thread(target=watcher.run, args=(stop_event,), daemon=True).start()
    return watcher
