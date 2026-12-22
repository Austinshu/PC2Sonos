"""Update check -- see main.py, which calls check_for_update_async() exactly
once, right at process startup. That single request is the ONLY thing
PC2Sonos sends over the internet on its own (everything else is either LAN
traffic to a Sonos speaker, or a link the user clicks open in their own
browser). The result is cached in memory for the rest of the run; webapp.py's
/api/update_status route only ever reads that cache, so reloading the
dashboard never triggers another GitHub request.

The one other request is the update itself, and only when the person presses
"Update now": start_install() downloads the installer that check found from
the project's own GitHub releases, checks it arrived whole, and runs it."""

import hashlib
import os
import sys
import threading

import requests

from version import VERSION

_GITHUB_API_URL = "https://api.github.com/repos/Austinshu/PC2Sonos/releases/latest"
# The release asset that matches this platform: the Windows installer.
# Linux runs from source, so it matches nothing and links the release page.
if sys.platform.startswith("linux"):
    _ASSET_NAME = "PC2Sonos-linux"
else:
    _ASSET_NAME = "PC2Sonos-Setup.exe"

# The release notes ride along in the SAME response the version check already
# fetches (nothing extra is requested), so the dashboard can show what's
# changed without the person having to download anything first. Capped so a
# huge release body can't bloat the in-memory status the dashboard polls.
_MAX_NOTES_CHARS = 8000

_status = {
    "checked": False,
    "update_available": False,
    "current_version": VERSION,
    "latest_version": None,
    "download_url": None,
    "release_name": None,
    "release_url": None,
    "notes": "",
    "asset_size": None,
    "asset_sha256": None,
    # the in-app update: "" | "downloading" | "starting" | "started" | "error"
    "install_state": "",
    "install_percent": 0,
    "install_error": "",
}
_lock = threading.Lock()

# Only ever download the installer from the project's own releases.
_DOWNLOAD_PREFIX = "https://github.com/Austinshu/PC2Sonos/releases/download/"


def _parse_version(v):
    """'v1.2.10' -> (1, 2, 10), so 1.2.10 correctly compares as newer than
    1.2.9 (a plain string compare would get that backwards)."""
    v = (v or "").strip()
    if v[:1] in ("v", "V"):
        v = v[1:]
    parts = []
    for p in v.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def get_status():
    """Local-only, synchronous, no network -- safe to call from a Flask
    request handler on every dashboard load."""
    with _lock:
        return dict(_status)


def _check(timeout):
    result = {
        "checked": True,
        "update_available": False,
        "current_version": VERSION,
        "latest_version": None,
        "download_url": None,
        "release_name": None,
        "release_url": None,
        "notes": "",
        "asset_size": None,
        "asset_sha256": None,
    }
    try:
        resp = requests.get(
            _GITHUB_API_URL, timeout=timeout,
            headers={"Accept": "application/vnd.github+json",
                     "User-Agent": f"PC2Sonos-UpdateCheck/{VERSION}"})
        resp.raise_for_status()
        data = resp.json()
        latest = str(data.get("tag_name") or "")
        result["latest_version"] = latest
        download_url = None
        for asset in data.get("assets") or []:
            if asset.get("name") == _ASSET_NAME:
                download_url = asset.get("browser_download_url")
                result["asset_size"] = asset.get("size")
                digest = str(asset.get("digest") or "")
                if digest.startswith("sha256:"):
                    result["asset_sha256"] = digest[len("sha256:"):].lower()
                break
        # fall back to the release page itself if the asset ever gets
        # renamed -- a page to click "download" from beats no link at all
        result["download_url"] = download_url or data.get("html_url")
        result["release_name"] = data.get("name") or latest
        result["release_url"] = data.get("html_url")
        result["notes"] = str(data.get("body") or "").strip()[:_MAX_NOTES_CHARS]
        if _parse_version(latest) > _parse_version(VERSION):
            result["update_available"] = True
    except Exception as e:
        # offline, DNS failure, GitHub rate-limited us, whatever -- this is
        # a best-effort background check and never something that should
        # interrupt startup or show up as an error to the user
        print(f"[update] check skipped: {e}")
    with _lock:
        _status.update(result)


def check_for_update_async(timeout=5):
    threading.Thread(target=_check, args=(timeout,), daemon=True).start()


def can_install_in_app():
    """True when "Update now" can do the whole update itself: Windows, the
    installed app (not a source checkout), and a release with an installer."""
    s = get_status()
    return bool(sys.platform == "win32" and getattr(sys, "frozen", False)
                and s["update_available"]
                and str(s["download_url"] or "").startswith(_DOWNLOAD_PREFIX))


def _set_install(state, percent=None, error=""):
    with _lock:
        _status["install_state"] = state
        if percent is not None:
            _status["install_percent"] = percent
        _status["install_error"] = error


def download_installer(url, dest, expected_size=None, expected_sha256=None, progress=None,
                       get=None):
    """Downloads the installer to `dest` and checks it is the file the
    release lists (size, and SHA-256 when GitHub gives one). Raises on any
    mismatch, leaving nothing behind."""
    if not str(url).startswith(_DOWNLOAD_PREFIX):
        raise ValueError("not a PC2Sonos release download")
    get = get or requests.get
    tmp = dest + ".part"
    sha, done = hashlib.sha256(), 0
    try:
        with get(url, stream=True, timeout=30,
                 headers={"User-Agent": f"PC2Sonos-Update/{VERSION}"}) as resp:
            resp.raise_for_status()
            total = expected_size or int(resp.headers.get("Content-Length") or 0)
            with open(tmp, "wb") as f:
                for block in resp.iter_content(1 << 16):
                    f.write(block)
                    sha.update(block)
                    done += len(block)
                    if progress and total:
                        progress(min(99, int(done * 100 / total)))
        if expected_size and done != expected_size:
            raise IOError(f"the download is incomplete ({done} of {expected_size} bytes)")
        if expected_sha256 and sha.hexdigest() != expected_sha256:
            raise IOError("the download doesn't match the release (checksum mismatch)")
        os.replace(tmp, dest)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return dest


def _install(status):
    from config import APP_DIR
    try:
        folder = APP_DIR / "update"
        folder.mkdir(parents=True, exist_ok=True)
        dest = str(folder / _ASSET_NAME)
        _set_install("downloading", 0)
        download_installer(status["download_url"], dest, status.get("asset_size"),
                           status.get("asset_sha256"),
                           progress=lambda p: _set_install("downloading", p))
        _set_install("starting", 100)
        import ctypes
        # "runas": Windows asks for permission, as it does for any installer.
        # --update: keep the current folder, ask nothing, restart PC2Sonos.
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", dest, "--update", None, 1)
        if rc <= 32:
            raise OSError("Windows didn't start the installer (was the permission prompt declined?)")
        _set_install("started", 100)
    except Exception as e:
        print(f"[update] in-app update failed: {e}")
        _set_install("error", error=str(e))


def start_install():
    """Begins the in-app update in the background. Returns (ok, message);
    progress is in get_status()."""
    if not can_install_in_app():
        return False, "Open the download page to update."
    with _lock:
        if _status["install_state"] in ("downloading", "starting"):
            return True, "Already updating."
        status = dict(_status)
    _set_install("downloading", 0)
    threading.Thread(target=_install, args=(status,), daemon=True).start()
    return True, "Downloading the update..."
