"""Opens the dashboard in a window of its own (no address bar, no tabs, its
own taskbar button) rather than a tab in whatever browser is the default.
Uses the "app mode" of Edge, which every Windows 10/11 PC has, or Chrome --
so nothing extra is installed or bundled. Falls back to a normal browser
tab anywhere that isn't possible."""

import os
import subprocess
import sys
import webbrowser

from config import config


def _browser_exe():
    if sys.platform != "win32":
        return None
    candidates = []
    try:
        import winreg
        for exe in ("msedge.exe", "chrome.exe"):
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as k:
                        candidates.append(winreg.QueryValueEx(k, None)[0])
                except OSError:
                    pass
    except Exception:
        pass
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                 os.environ.get("LOCALAPPDATA")):
        if base:
            candidates.append(os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"))
            candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def dashboard_url(path=""):
    return f"http://127.0.0.1:{config.get('http_port', 5757)}/{path.lstrip('/')}"


def open_dashboard(path=""):
    """Shows the dashboard. Returns "window" or "tab"."""
    url = dashboard_url(path)
    exe = _browser_exe() if config.get("open_in_app_window", True) else None
    if exe:
        try:
            subprocess.Popen([exe, f"--app={url}", "--window-size=1120,900"],
                             close_fds=True,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            return "window"
        except Exception as e:
            print(f"[window] couldn't open the app window ({e}); using a browser tab")
    webbrowser.open(url)
    return "tab"
