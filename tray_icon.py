import os

import pystray
from PIL import Image, ImageDraw

# Set once the tray icon is live, so other threads (main.announce_startup)
# can pop a startup balloon without threading an icon reference around.
_icon = None


def make_image():
    img = Image.new("RGB", (64, 64), "black")
    d = ImageDraw.Draw(img)
    d.ellipse((8, 8, 56, 56), fill=(29, 185, 84))
    return img


def notify(message, title="PC2Sonos"):
    """Best-effort tray balloon. No-op if the tray isn't up or the
    platform backend doesn't support notifications."""
    icon = _icon
    if icon is None:
        return
    try:
        icon.notify(message, title)
    except Exception:
        pass


def _menu(config, quit_app):
    """The right-click menu. Built from callables, so pystray asks again
    each time it opens: the speakers and presets shown are always current."""
    import app_window
    import extras
    from audio_engine import get_lan_ip
    from sonos_ctl import speaker_mgr

    def base_url():
        return f"http://{get_lan_ip()}:{config['http_port']}"

    def in_background(fn, *args):
        import threading
        threading.Thread(target=fn, args=args, daemon=True).start()

    # pystray refuses an action taking more than (icon, item), default
    # arguments included, so each item's data comes from a factory instead
    def toggler(s):
        return lambda icon, item: in_background(
            speaker_mgr.set_enabled, s["uid"], not s["enabled"], base_url())

    def preset_user(name):
        return lambda icon, item: in_background(extras.apply_preset, name)

    def speaker_items():
        items = []
        for s in speaker_mgr.list():
            items.append(pystray.MenuItem(s["name"], toggler(s), checked=lambda item, s=s: s["enabled"]))
        return items or [pystray.MenuItem("Searching for speakers...", None, enabled=False)]

    def preset_items():
        items = []
        for p in config.get("presets") or []:
            items.append(pystray.MenuItem(p["name"], preset_user(p["name"])))
        return items or [pystray.MenuItem("None saved yet (make one in the dashboard)", None, enabled=False)]

    def volume(step):
        return lambda icon, item: in_background(speaker_mgr.nudge_volume, step)

    return pystray.Menu(
        pystray.MenuItem("Open PC2Sonos", lambda icon, item: app_window.open_dashboard(), default=True),
        pystray.MenuItem("Play PC audio on Sonos", lambda icon, item: in_background(extras.take_over)),
        pystray.MenuItem("Mute Sonos", lambda icon, item: in_background(extras.toggle_mute),
                         checked=lambda item: speaker_mgr.muted),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Speakers", pystray.Menu(speaker_items)),
        pystray.MenuItem("Presets", pystray.Menu(preset_items)),
        pystray.MenuItem("Volume up", volume(5)),
        pystray.MenuItem("Volume down", volume(-5)),
        pystray.Menu.SEPARATOR,
        # the dashboard's report form (describe the problem, optional reply
        # email, explicit Send) is the one consent gate and the one place
        # that sends -- see diagnostics.py. ?diag=1 opens it straight away.
        pystray.MenuItem("Export Diagnostics...", lambda icon, item: app_window.open_dashboard("?diag=1")),
        pystray.MenuItem("Quit PC2Sonos", quit_app),
    )


def run_tray(config, on_quit=None):
    """Blocks until the tray icon is closed. on_quit, if given, runs before
    the process exits (used on Linux to restore the default output device)."""
    def quit_app(icon, item):
        if on_quit is not None:
            try:
                on_quit()
            except Exception as e:
                print(f"[tray] quit hook failed: {e}")
        icon.stop()
        os._exit(0)

    global _icon
    icon = pystray.Icon("pc2sonos", make_image(), "PC2Sonos", _menu(config, quit_app))
    _icon = icon
    icon.run()
