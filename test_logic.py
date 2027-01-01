"""
Local logic test harness -- runs on Linux without real audio hardware or
a real Sonos on the LAN, by stubbing out pyaudiowpatch (Windows-only) and
soco discovery. Exercises: config round-trip, Broadcaster fan-out, WAV
header generation, and the Flask dashboard/API routes.
"""

import os
import sys
import tempfile
import types
import threading
import time

# A data folder of the tests' own, set before config is imported. They write
# settings and a dashboard password: in the real folder, a PC2Sonos running on
# this PC picked both up (its browser asked for a login mid-run).
_TEST_DATA = tempfile.mkdtemp(prefix="pc2sonos-test-")
for _var in ("ProgramData", "XDG_CONFIG_HOME", "LOCALAPPDATA", "USERPROFILE", "HOME"):
    os.environ[_var] = _TEST_DATA

# ---- stub pyaudiowpatch before anything imports it ----
fake_pyaudio = types.ModuleType("pyaudiowpatch")
fake_pyaudio.paInt16 = 8
fake_pyaudio.paFloat32 = 1
fake_pyaudio.paWASAPI = 13


class FakeStream:
    def read(self, n, exception_on_overflow=False):
        return b"\x00\x00" * n * 2  # silence, stereo 16-bit

    def write(self, data):
        pass

    def stop_stream(self):
        pass

    def close(self):
        pass


class FakePyAudio:
    def get_device_count(self):
        return 4

    def get_device_info_by_index(self, i):
        if i == 0:
            return {"name": "CABLE Output (VB-Audio Virtual Cable)",
                    "maxInputChannels": 2, "maxOutputChannels": 0,
                    "defaultSampleRate": 44100.0, "hostApi": 0}
        if i == 1:
            # a real virtual device that has bitten this project before --
            # auto-pick must skip it, not just "cable"-named devices
            return {"name": "Speakers (Steam Streaming Microphone)",
                    "maxInputChannels": 0, "maxOutputChannels": 2,
                    "defaultSampleRate": 48000.0, "hostApi": 0}
        if i == 2:
            return {"name": "Speakers (Realtek(R) Audio)",
                    "maxInputChannels": 0, "maxOutputChannels": 2,
                    "defaultSampleRate": 44100.0, "hostApi": 0}
        # a real (non-virtual) input device, e.g. a USB audio interface --
        # the external-input picker's one pickable device in these tests
        return {"name": "Microphone (USB Audio CODEC)",
                "maxInputChannels": 2, "maxOutputChannels": 0,
                "defaultSampleRate": 44100.0, "hostApi": 0}

    def get_host_api_info_by_type(self, t):
        return {"index": 0}

    def open(self, **kwargs):
        return FakeStream()


fake_pyaudio.PyAudio = FakePyAudio
sys.modules["pyaudiowpatch"] = fake_pyaudio

# ---- now safe to import our modules ----
from config import DEFAULT_CONFIG, CONFIG_PATH, load_config, save_config, config  # noqa: E402
import audio_engine  # noqa: E402

# never the real folder: everything below writes here
assert str(CONFIG_PATH).startswith(_TEST_DATA), f"tests would write to {CONFIG_PATH}"
CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)

# This harness drives the Windows path; on Linux the default capture device is
# named differently (see test_linux.py for that side).
if sys.platform.startswith("linux"):
    DEFAULT_CONFIG["capture_device_substr"] = config["capture_device_substr"] = "CABLE Output"

print("[test] config round-trip...")
cfg = dict(DEFAULT_CONFIG)
cfg["local_delay_ms"] = 1234
save_config(cfg)
reloaded = load_config()
assert reloaded["local_delay_ms"] == 1234, "config did not persist"
print("  OK")

print("[test] device discovery helpers...")
idx, info = audio_engine.find_device_index("CABLE Output", want_input=True)
assert idx == 0, f"expected capture device index 0, got {idx}"
idx2, info2 = audio_engine.auto_pick_render_device()
assert idx2 == 2, (f"expected render device index 2 (skip CABLE *and* the "
                    f"Steam virtual mic), got {idx2} ({info2})")
print("  OK")

print("[test] list_output_devices flags virtual devices...")
devices = audio_engine.list_output_devices()
by_name = {d["name"]: d for d in devices}
assert by_name["Speakers (Steam Streaming Microphone)"]["likely_virtual"] is True
assert by_name["Speakers (Realtek(R) Audio)"]["likely_virtual"] is False
print("  OK")

print("[test] list_input_devices excludes the virtual cable...")
in_devices = {d["name"] for d in audio_engine.list_input_devices()}
assert in_devices == {"Microphone (USB Audio CODEC)"}, \
    f"expected only the one real input device, got {in_devices}"
print("  OK")

print("[test] Broadcaster fan-out...")
b = audio_engine.Broadcaster()
sid1, q1 = b.subscribe()
sid2, q2 = b.subscribe()
b.publish(b"hello")
assert q1.get_nowait() == b"hello"
assert q2.get_nowait() == b"hello"
b.unsubscribe(sid1)
b.publish(b"world")
assert q2.get_nowait() == b"world"
assert q1.empty()
print("  OK")

print("[test] Broadcaster drops oldest when a subscriber is full (no stall)...")
b2 = audio_engine.Broadcaster()
sid3, q3 = b2.subscribe(maxlen=2)
b2.publish(b"1")
b2.publish(b"2")
b2.publish(b"3")  # queue full -> should drop oldest, keep newest
got = [q3.get_nowait(), q3.get_nowait()]
assert b"3" in got, f"expected newest chunk to survive, got {got}"
print("  OK")

print("[test] capture_loop/render_loop run without crashing (short burst)...")
stop_event = threading.Event()
audio_engine.config["local_delay_ms"] = 50
t1 = threading.Thread(target=audio_engine.capture_loop, args=(stop_event,), daemon=True)
t2 = threading.Thread(target=audio_engine.render_loop, args=(stop_event, ""), daemon=True)
t1.start()
t2.start()
time.sleep(1.0)
stop_event.set()
t1.join(timeout=2)
t2.join(timeout=2)
assert not t1.is_alive() and not t2.is_alive(), "capture/render threads did not stop cleanly"
print("  OK")


def _cleanup_capture_thread():
    """Stops whatever live-capture thread is currently running (if any) so
    it can't interfere with a later test -- mirrors the manual t1/t2
    cleanup above, but for whatever restart_capture() most recently
    started under audio_engine's own module-level globals."""
    if audio_engine._capture_stop_event is not None:
        audio_engine._capture_stop_event.set()
    if audio_engine._capture_thread is not None:
        audio_engine._capture_thread.join(timeout=3)


print("[test] file_playback: decodes a real file, publishes it, then hands capture back...")
import wave  # noqa: E402
import tempfile  # noqa: E402
import numpy as np  # noqa: E402
from pathlib import Path  # noqa: E402
import file_playback  # noqa: E402

_wav_path = Path(tempfile.gettempdir()) / "pc2sonos_test_tone.wav"
with wave.open(str(_wav_path), "wb") as wf:
    wf.setnchannels(2)
    wf.setsampwidth(2)
    wf.setframerate(8000)
    tone = np.repeat(np.arange(2000, dtype=np.int16), 2)  # 0.25s, stereo interleaved
    wf.writeframes(tone.tobytes())

sid_fp, q_fp = audio_engine.broadcaster.subscribe(maxlen=200)
file_playback.start(_wav_path)
for _ in range(40):
    if file_playback.get_status()["playing"]:
        break
    time.sleep(0.05)
assert file_playback.get_status()["playing"], "file playback never reported started"
assert file_playback.get_status()["filename"] == _wav_path.name

chunk = q_fp.get(timeout=2)
assert len(chunk) > 0, "expected real PCM data published from the file"

for _ in range(60):  # let the short file play out to completion on its own
    if not file_playback.get_status()["playing"]:
        break
    time.sleep(0.05)
assert not file_playback.get_status()["playing"], "file playback should stop when the file ends"
audio_engine.broadcaster.unsubscribe(sid_fp)
_wav_path.unlink(missing_ok=True)

for _ in range(40):  # reaching EOF (not an explicit Stop) must hand capture back on its own
    if audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive():
        break
    time.sleep(0.05)
assert audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive(), \
    "live capture should auto-resume once a played file reaches its end"
_cleanup_capture_thread()
print("  OK (auto-resumed live capture after end-of-file)")

print("[test] external input: captures from a real device, then hands capture back on Stop...")
audio_engine.start_external_input("Microphone (USB Audio CODEC)")
for _ in range(40):
    if audio_engine.get_external_input_status()["active"]:
        break
    time.sleep(0.05)
status = audio_engine.get_external_input_status()
assert status == {"active": True, "device": "Microphone (USB Audio CODEC)"}, status

audio_engine.stop_external_input()
for _ in range(40):
    if not audio_engine.get_external_input_status()["active"]:
        break
    time.sleep(0.05)
assert audio_engine.get_external_input_status()["active"] is False
for _ in range(40):  # explicit Stop must also hand capture back
    if audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive():
        break
    time.sleep(0.05)
assert audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive(), \
    "live capture should resume once external input is explicitly stopped"
_cleanup_capture_thread()
print("  OK")

print("[test] file playback and external input are mutually exclusive...")
# recreate the tone file (the earlier test deleted it), longer this time so
# it's still playing when external input tries to take over
with wave.open(str(_wav_path), "wb") as wf:
    wf.setnchannels(2)
    wf.setsampwidth(2)
    wf.setframerate(8000)
    wf.writeframes(np.repeat(np.arange(8000, dtype=np.int16), 2).tobytes())  # 1s -- long enough to still be playing
file_playback.start(_wav_path)
for _ in range(40):
    if file_playback.get_status()["playing"]:
        break
    time.sleep(0.05)
assert file_playback.get_status()["playing"], "setup: file should be playing before the exclusivity check"

audio_engine.start_external_input("Microphone (USB Audio CODEC)")
for _ in range(40):
    if audio_engine.get_external_input_status()["active"]:
        break
    time.sleep(0.05)
assert audio_engine.get_external_input_status()["active"], "external input should have started"
assert not file_playback.get_status()["playing"], \
    "starting external input must stop file playback, not run both at once"

audio_engine.stop_external_input()
for _ in range(40):
    if not audio_engine.get_external_input_status()["active"]:
        break
    time.sleep(0.05)
_wav_path.unlink(missing_ok=True)
_cleanup_capture_thread()
print("  OK")

print("[test] file_playback.stop() after natural end-of-file is a safe no-op...")
with wave.open(str(_wav_path), "wb") as wf:
    wf.setnchannels(2)
    wf.setsampwidth(2)
    wf.setframerate(8000)
    wf.writeframes(np.repeat(np.arange(500, dtype=np.int16), 2).tobytes())  # ~0.06s -- ends almost immediately
file_playback.start(_wav_path)
for _ in range(40):
    if not file_playback.get_status()["playing"]:
        break
    time.sleep(0.05)
assert not file_playback.get_status()["playing"], "setup: short file should have already finished"
for _ in range(40):  # let the natural-end restart_capture() actually land
    if audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive():
        break
    time.sleep(0.05)
file_playback.stop()  # must not raise ("cannot join current thread") or restart capture a second time
assert audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive(), \
    "live capture should still be the one thing running after a stale stop() call"
_wav_path.unlink(missing_ok=True)
_cleanup_capture_thread()
print("  OK")

print("[test] a file that fails to open still hands capture back to live...")
_bad_path = Path(tempfile.gettempdir()) / "pc2sonos_test_does_not_exist.wav"
_bad_path.unlink(missing_ok=True)
file_playback.start(_bad_path)
for _ in range(40):
    if audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive():
        break
    time.sleep(0.05)
assert audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive(), \
    "a file that can't be opened must still hand capture back, not leave everything silent"
assert not file_playback.get_status()["playing"]
_cleanup_capture_thread()
print("  OK")

print("[test] restart_capture() (an unrelated Audio source/Capture method change) evicts file playback...")
with wave.open(str(_wav_path), "wb") as wf:
    wf.setnchannels(2)
    wf.setsampwidth(2)
    wf.setframerate(8000)
    wf.writeframes(np.repeat(np.arange(8000, dtype=np.int16), 2).tobytes())  # 1s -- still playing when we interrupt it
file_playback.start(_wav_path)
for _ in range(40):
    if file_playback.get_status()["playing"]:
        break
    time.sleep(0.05)
assert file_playback.get_status()["playing"], "setup: file should be playing before the eviction check"

audio_engine.restart_capture()  # e.g. toggling Audio source/Capture method while a file happens to be playing
for _ in range(40):
    if not file_playback.get_status()["playing"]:
        break
    time.sleep(0.05)
assert not file_playback.get_status()["playing"], \
    "restart_capture() must stop file playback first, not run live capture alongside it"
for _ in range(40):
    if audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive():
        break
    time.sleep(0.05)
assert audio_engine._capture_thread is not None and audio_engine._capture_thread.is_alive()
_wav_path.unlink(missing_ok=True)
_cleanup_capture_thread()
print("  OK")

print("[test] webapp Flask routes...")
import webapp  # noqa: E402
import windows_audio  # noqa: E402
webapp.app.testing = True
_fake_endpoints = {}  # name -> {"percent", "muted", "db"}
windows_audio.get_endpoint_volume = lambda name: (
    {"percent": _fake_endpoints[name]["percent"], "muted": _fake_endpoints[name]["muted"],
     "adjustable": _fake_endpoints[name].get("adjustable", True)} if name in _fake_endpoints else None)
def _fake_set_endpoint_volume(name, percent):
    if name not in _fake_endpoints:
        return False, f"no active playback device named '{name}'"
    if _fake_endpoints[name].get("adjustable", True):
        _fake_endpoints[name]["percent"] = percent
    _fake_endpoints[name]["muted"] = False
    return True, name
windows_audio.set_endpoint_volume = _fake_set_endpoint_volume
def _fake_fold(name, gain):
    if name not in _fake_endpoints:
        return False, "missing"
    _fake_endpoints[name]["db"] = windows_audio.folded_level_db(_fake_endpoints[name]["db"], gain, -65.25)
    return True, name
windows_audio.fold_gain_into_endpoint = _fake_fold
webapp._direct_speaker_volume = lambda: False
client = webapp.app.test_client()

r = client.get("/")
assert r.status_code == 200 and b"Sonos speakers" in r.data, "expected the full dashboard"
# the PC speaker VOLUME slider (0-100%) lives on the main page, in the PC
# speaker output card; the BOOST (100-500%) is a separate control inside the
# collapsed Advanced card -- so nothing on the main page can be dragged into
# the range that stresses speakers
_page = r.data.decode("utf-8")
assert _page.count('id="localVolume"') == 1 and _page.count('id="localGain"') == 1
assert _page.index('<span class="card-title">PC speaker output') < _page.index('id="localVolume"') \
    < _page.index('<span class="card-title">Advanced:') < _page.index('id="localGain"'), \
    "volume in the PC speaker output card, boost inside Advanced"
# layout: two balanced columns of short cards, with Advanced full-width BELOW them
# (a tall open Advanced card inside the columns left a hole beside it), and its
# summary a plain flex row so a long title can't wrap the header below the arrow
assert _page.count('class="grid-col"') == 4, "the main two columns, plus the 1.6 row of two above them"
assert _page.index('Troubleshooting</span>') < _page.index('class="card advanced"'), \
    "Advanced must sit below the two columns, not inside them"
assert 'class="card advanced"' in _page and 'display:inline-flex;">\n      <span class="card-icon">' not in _page
print("  / OK")

r = client.get("/api/speakers")
assert r.status_code == 200 and r.get_json() == []
print("  /api/speakers OK (empty, no real Sonos on this machine)")

r = client.post("/api/delay", json={"delay_ms": 900})
assert r.status_code == 200 and webapp.config["local_delay_ms"] == 900
print("  /api/delay OK")

r = client.get("/api/devices")
body = r.get_json()
# CABLE Output is an input-only (recording) device in the fake, and the
# Steam virtual mic is filtered out as a virtual/software output -- only
# the one real speaker should be offered as a pickable option here.
assert r.status_code == 200 and len(body["devices"]) == 1, body
names = {d["name"] for d in body["devices"]}
assert "Speakers (Steam Streaming Microphone)" not in names, \
    "virtual outputs must not be selectable in the dashboard"
assert "Speakers (Realtek(R) Audio)" in names
print("  /api/devices OK (virtual outputs hidden from the picker)")

r = client.post("/api/render_device", json={"devices": ["Speakers (Realtek(R) Audio)"]})
assert r.status_code == 200
assert webapp.config["render_devices"] == ["Speakers (Realtek(R) Audio)"]
time.sleep(0.7)  # let the restarted render thread clear old state and open its stream
                 # (_render_session has its own internal 0.5s settle wait)
assert audio_engine.get_current_render_device_names() == ["Speakers (Realtek(R) Audio)"]
audio_engine._stop_all_render_sessions()  # clean up the thread this test started
print("  /api/render_device OK (explicit device switch works)")

# On Windows the PC speaker Volume slider IS the speakers' own Windows
# volume. A digital volume stacked on top of it was misleading: Realtek was
# left at 6% in Windows (the volume keys move the cable, not the speakers),
# so the speakers were nearly silent with the dashboard at 100% and 500% boost.
eps = [("id-rt", "Speakers (Realtek(R) Audio)"), ("id-cable", "CABLE Input (VB-Audio Virtual Cable)"),
       ("id-hp1", "Headphones (2- Arctis Nova Pro Wireless)"),
       ("id-hp2", "Headphones (2- Arctis Nova Pro Wireless) Chat")]
assert windows_audio.match_render_endpoint("speakers (realtek(r) audio)", eps) == "id-rt"
assert windows_audio.match_render_endpoint("Speakers (Realtek(R) Audi", eps) == "id-rt"  # MME's 31-char cut
assert windows_audio.match_render_endpoint("Headphones (2- Arctis Nova Pro", eps) is None  # ambiguous prefix
assert windows_audio.match_render_endpoint("", eps) is None
assert abs(windows_audio.folded_level_db(-10.3, 0.25, -65.25) - (-22.34)) < 0.01  # 25% = -12.04dB
assert windows_audio.folded_level_db(-60.0, 0.01, -65.25) == -65.25  # floored at the device minimum
assert windows_audio.folded_level_db(-5.0, 0.0, -65.25) == -65.25

_real_current = webapp.get_current_render_device_names
_fake_endpoints.clear()
_fake_endpoints["Speakers (Realtek(R) Audio)"] = {"percent": 6, "muted": True, "db": -39.8}
_fake_endpoints["Headphones (Arctis)"] = {"percent": 70, "muted": False, "db": -5.0}
webapp._direct_speaker_volume = lambda: True
webapp.config["local_volume"] = 1.0
try:
    webapp.get_current_render_device_names = lambda: []
    body = client.get("/api/local_volume").get_json()
    assert body["direct"] and body["percent"] is None, "no speaker playing yet: nothing to show"
    r = client.post("/api/local_volume", json={"percent": 50})
    assert r.status_code == 409 and "no PC speaker" in r.get_json()["error"]

    webapp.get_current_render_device_names = lambda: ["Speakers (Realtek(R) Audio)", "Headphones (Arctis)"]
    body = client.get("/api/local_volume").get_json()
    assert body["percent"] == 6 and body["direct"] and body["muted"], body
    assert body["speakers"] == [{"name": "Speakers (Realtek(R) Audio)", "percent": 6, "muted": True, "adjustable": True},
                                {"name": "Headphones (Arctis)", "percent": 70, "muted": False, "adjustable": True}], body
    r = client.get("/")
    assert b'id="speakerVolumes"' in r.data, "Windows gets one slider per PC speaker"

    # Each PC speaker has its own volume: one shared level suited the desk
    # speakers and left headphones inaudible until near max.
    body = client.post("/api/local_volume", json={"name": "Headphones (Arctis)", "percent": 95}).get_json()
    assert _fake_endpoints["Headphones (Arctis)"]["percent"] == 95
    assert _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] == 6, "the other speaker is untouched"
    assert _fake_endpoints["Speakers (Realtek(R) Audio)"]["muted"], "and stays muted"
    r = client.post("/api/local_volume", json={"name": "CABLE Input (VB-Audio Virtual Cable)", "percent": 50})
    assert r.status_code == 409, "only a PC speaker in use can be set"
    client.post("/api/local_volume", json={"name": "Speakers (Realtek(R) Audio)", "percent": 999})
    assert _fake_endpoints["Speakers (Realtek(R) Audio)"] == {"percent": 100, "muted": False, "db": -39.8}
    assert webapp.config["local_volume"] == 1.0, "no digital volume on top of the Windows one"
    client.post("/api/local_volume", json={"percent": 40})  # no name: every PC speaker
    assert _fake_endpoints["Headphones (Arctis)"]["percent"] == 40

    # the master slider scales each speaker from its OWN level, and restores them at 100
    _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] = 80
    _fake_endpoints["Headphones (Arctis)"]["percent"] = 100
    webapp._master_volume_baseline = None
    body = client.post("/api/master_volume", json={"percent": 50}).get_json()
    assert body["local_volume_percent"] == 40
    assert _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] == 40
    assert _fake_endpoints["Headphones (Arctis)"]["percent"] == 50
    # and up: dragging it above 100% used to leave the PC speakers where they
    # were, so the slider looked broken
    _fake_endpoints["Headphones (Arctis)"]["percent"] = 100
    webapp._master_volume_baseline = None
    _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] = 30
    client.post("/api/master_volume", json={"percent": 150})
    assert _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] == 45
    assert _fake_endpoints["Headphones (Arctis)"]["percent"] == 100, "capped at 100%"
    client.post("/api/master_volume", json={"percent": 100})
    assert _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] == 30
    _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] = 80
    assert _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] == 80
    assert _fake_endpoints["Headphones (Arctis)"]["percent"] == 100
    assert webapp.config["local_volume"] == 1.0

    # A headset whose volume Windows can't change (the Arctis Nova Pro reports a
    # fixed 0dB) gets PC2Sonos's own volume for that device instead.
    _fake_endpoints["Headphones (Arctis)"] = {"percent": 100, "muted": True, "db": 0.0, "adjustable": False}
    webapp.config["local_device_volumes"] = {}
    body = client.get("/api/local_volume").get_json()
    assert body["speakers"][1] == {"name": "Headphones (Arctis)", "percent": 100, "muted": True, "adjustable": False}, body
    body = client.post("/api/local_volume", json={"name": "Headphones (Arctis)", "percent": 35}).get_json()
    assert webapp.config["local_device_volumes"] == {"Headphones (Arctis)": 0.35}
    assert body["speakers"][1]["percent"] == 35 and not body["speakers"][1]["muted"], body
    assert _fake_endpoints["Speakers (Realtek(R) Audio)"]["percent"] == 80, "the other speaker is untouched"
    webapp.config["local_device_volumes"] = {}
finally:
    webapp._direct_speaker_volume = lambda: False
    webapp.get_current_render_device_names = _real_current
    webapp._master_volume_baseline = None
print("  /api/local_volume (Windows): each PC speaker has its own Windows-volume slider OK")

# An old digital volume is carried into the Windows volume once, with no jump
# in loudness -- all speakers or none, so none is ever turned down twice.
_real_platform, _real_backend = audio_engine.sys.platform, audio_engine.pyaudio.BACKEND
_real_substrs = audio_engine._active_device_substrs
audio_engine.sys.platform = "win32"
try:
    _fake_endpoints.clear()
    _fake_endpoints["Speakers (Realtek(R) Audio)"] = {"percent": 50, "muted": False, "db": -10.3}
    audio_engine.config["local_volume"] = 0.25
    audio_engine.fold_local_volume_into_windows()
    assert abs(_fake_endpoints["Speakers (Realtek(R) Audio)"]["db"] - (-22.34)) < 0.01
    assert audio_engine.config["local_volume"] == 1.0
    audio_engine.fold_local_volume_into_windows()  # nothing left to carry: a no-op
    assert abs(_fake_endpoints["Speakers (Realtek(R) Audio)"]["db"] - (-22.34)) < 0.01

    # a fixed-volume headset keeps the level as its own PC2Sonos volume instead
    audio_engine._active_device_substrs = lambda: ["Speakers (Realtek", "Headphones"]
    _real_find0 = audio_engine.find_device_index
    audio_engine.find_device_index = lambda substr, want_input=False: (
        (2, {"name": "Speakers (Realtek(R) Audio)"}) if "Realtek" in substr else (4, {"name": "Headphones (Arctis)"}))
    try:
        _fake_endpoints["Speakers (Realtek(R) Audio)"]["db"] = 0.0
        _fake_endpoints["Headphones (Arctis)"] = {"percent": 100, "muted": False, "db": 0.0, "adjustable": False}
        audio_engine.config["local_volume"] = 0.01
        audio_engine.config["local_device_volumes"] = {}
        audio_engine.fold_local_volume_into_windows()
        assert abs(_fake_endpoints["Speakers (Realtek(R) Audio)"]["db"] - (-40.0)) < 0.01
        assert _fake_endpoints["Headphones (Arctis)"]["db"] == 0.0, "never folded into a fixed device"
        assert audio_engine.config["local_device_volumes"] == {"Headphones (Arctis)": 0.01}
        assert audio_engine.config["local_volume"] == 1.0
    finally:
        audio_engine.find_device_index = _real_find0
        audio_engine.config["local_device_volumes"] = {}
        _fake_endpoints.pop("Headphones (Arctis)", None)

    # a second, unreadable speaker: nothing is touched, the digital volume stays
    audio_engine._active_device_substrs = lambda: ["Speakers (Realtek", "Microphone (USB Audio"]
    _real_find = audio_engine.find_device_index
    audio_engine.find_device_index = lambda substr, want_input=False: (
        (2, {"name": "Speakers (Realtek(R) Audio)"}) if "Realtek" in substr else (3, {"name": "Unreadable"}))
    try:
        _fake_endpoints["Speakers (Realtek(R) Audio)"]["db"] = -10.3
        audio_engine.config["local_volume"] = 0.5
        audio_engine.fold_local_volume_into_windows()
        assert _fake_endpoints["Speakers (Realtek(R) Audio)"]["db"] == -10.3
        assert audio_engine.config["local_volume"] == 0.5
    finally:
        audio_engine.find_device_index = _real_find
finally:
    audio_engine.sys.platform = _real_platform
    audio_engine._active_device_substrs = _real_substrs
    audio_engine.config["local_volume"] = 1.0
    _fake_endpoints.clear()
print("  the old digital PC speaker volume moves into Windows once, all or nothing OK")

# Newer pycaw's GetSpeakers() returns an AudioDevice (.id, no .GetId()), which
# made current_default_playback_name() always '' -- the diagnostics said
# "unknown" and the cable never counted as already the default.
class _FakeDev:
    def __init__(self, id_, name):
        self.id, self.FriendlyName = id_, name
_fake_utils = types.ModuleType("pycaw.utils")
_fake_utils.AudioUtilities = types.SimpleNamespace(
    GetSpeakers=lambda: _FakeDev("id-cable", "CABLE Input (VB-Audio Virtual Cable)"),
    GetAllDevices=lambda *a, **k: [_FakeDev("id-rt", "Speakers (Realtek(R) Audio)"),
                                   _FakeDev("id-cable", "CABLE Input (VB-Audio Virtual Cable)")])
_fake_comtypes = types.ModuleType("comtypes")
_fake_comtypes.CoInitialize = lambda: None
_fake_comtypes.CoUninitialize = lambda: None
_saved_mods = {m: sys.modules.get(m) for m in ("pycaw", "pycaw.utils", "comtypes")}
sys.modules.update({"pycaw": types.ModuleType("pycaw"), "pycaw.utils": _fake_utils, "comtypes": _fake_comtypes})
try:
    assert windows_audio.current_default_playback_name() == "CABLE Input (VB-Audio Virtual Cable)"
    assert windows_audio.ensure_cable_is_default().startswith("default output already OK")
finally:
    for m, mod in _saved_mods.items():
        if mod is None:
            sys.modules.pop(m, None)
        else:
            sys.modules[m] = mod
print("  windows_audio: the current default output is read with either pycaw shape OK")

r = client.post("/api/local_gain", json={"percent": 150})
assert r.status_code == 200 and webapp.config["local_render_gain"] == 1.5
r = client.post("/api/local_gain", json={"percent": 999})  # clamps, doesn't error
assert r.status_code == 200 and webapp.config["local_render_gain"] == 5.0
r = client.post("/api/local_gain", json={"percent": 20})  # the boost can't turn things DOWN
assert r.status_code == 200 and webapp.config["local_render_gain"] == 1.0
r = client.post("/api/local_gain", json={"percent": 100})
assert webapp.config["local_render_gain"] == 1.0
print("  /api/local_gain OK (the boost: clamped to 100-500%)")

r = client.post("/api/local_volume", json={"percent": 40})
assert r.status_code == 200 and webapp.config["local_volume"] == 0.4
r = client.post("/api/local_volume", json={"percent": 999})  # volume never goes past 100%
assert r.status_code == 200 and webapp.config["local_volume"] == 1.0
r = client.post("/api/local_volume", json={"percent": -5})
assert r.status_code == 200 and webapp.config["local_volume"] == 0.0
r = client.post("/api/local_volume", json={"percent": 100})  # restore default for later tests
assert webapp.config["local_volume"] == 1.0
print("  /api/local_volume OK (clamped to 0-100%)")

# The level chain is boost (soft-limited) THEN volume (linear). Volume must stay a
# plain proportional control at ANY boost -- when the two were folded into one gain
# ahead of the limiter, a big boost squashed the signal so hard that dragging the
# volume changed the loudness by a couple of dB and the slider seemed to do nothing.
import config as _cfgmod  # noqa: E402
import numpy as _np_lv  # noqa: E402
_loud_music = (_np_lv.sin(_np_lv.linspace(0, 2 * _np_lv.pi * 40, 4800, False)) * 0.8 * 32767).astype(_np_lv.int16)
_loud_music = _np_lv.repeat(_loud_music[:, None], 2, axis=1).flatten().tobytes()


def _rms_of(b):
    a = _np_lv.frombuffer(b, dtype=_np_lv.int16).astype(_np_lv.float64)
    return float(_np_lv.sqrt((a * a).mean()))


for _boost in (1.0, 2.04, 5.0):
    _full = _rms_of(audio_engine._apply_local_levels(_loud_music, 1.0, _boost)) if _boost != 1.0 else _rms_of(_loud_music)
    for _vol in (0.9, 0.56, 0.5, 0.25):
        _got = _rms_of(audio_engine._apply_local_levels(_loud_music, _vol, _boost))
        assert abs(_got / _full - _vol) < 0.01, f"boost {_boost}: volume {_vol} must scale the level by {_vol}, got {_got / _full:.3f}"
# and the boost itself is unchanged: it amplifies, and never hard-clips
_boosted = _np_lv.frombuffer(audio_engine._apply_local_levels(_loud_music, 1.0, 2.04), dtype=_np_lv.int16)
assert _rms_of(audio_engine._apply_local_levels(_loud_music, 1.0, 2.04)) > _rms_of(_loud_music) * 1.15
assert int(_np_lv.abs(_boosted).max()) < 32767, "boosted audio must be soft-limited, not hard-clipped"
# quiet audio passes through untouched at 100% volume and no boost (the render loop skips the stage entirely)
_q = _np_lv.array([100, -100, 250, -250], dtype=_np_lv.int16).tobytes()
assert audio_engine._apply_local_levels(_q, 1.0, 1.0) == _q
print("  PC speaker level chain: boost then a linear volume, proportional at any boost OK")

# Windows renders float: a low digital volume on 16-bit output left ~12 bits,
# heard as static with a headset's own knob turned up to compensate.
_src = _np_lv.frombuffer(_loud_music, dtype=_np_lv.int16).astype(_np_lv.float64) / 32768.0
_f = _np_lv.frombuffer(audio_engine._levels_to_float_out(_loud_music, 0.06, 1.0, 0.06, 2), dtype=_np_lv.float32)
assert _np_lv.abs(_f - _src * 0.06).max() < 1e-6, "no resolution lost at a low volume"
_old16 = _np_lv.frombuffer(audio_engine._apply_local_levels(_loud_music, 0.06, 1.0), dtype=_np_lv.int16) / 32768.0
assert _np_lv.abs(_old16 - _src * 0.06).max() > 1e-5  # the 16-bit path really did lose it
_u = _np_lv.frombuffer(audio_engine._levels_to_float_out(_loud_music, 1.0, 1.0, 1.0, 2), dtype=_np_lv.float32)
assert _np_lv.array_equal(_u, (_src).astype(_np_lv.float32)), "unity is a plain format conversion"
# a volume change ramps across the chunk instead of stepping (a click)
_dc = (_np_lv.full(2000, 16384, dtype=_np_lv.int16)).tobytes()  # 1000 stereo frames at 0.5
_r = _np_lv.frombuffer(audio_engine._levels_to_float_out(_dc, 0.2, 1.0, 1.0, 2), dtype=_np_lv.float32).reshape(-1, 2)
assert abs(_r[0, 0] - 0.5) < 1e-6 and abs(_r[-1, 0] - 0.1) < 0.001 and _np_lv.all(_np_lv.diff(_r[:, 0]) <= 0)
assert _np_lv.array_equal(_r[:, 0], _r[:, 1]), "both channels ramp together"
assert _np_lv.abs(_np_lv.frombuffer(audio_engine._levels_to_float_out(_loud_music, 1.0, 5.0, 1.0, 2),
                                    dtype=_np_lv.float32)).max() <= 1.0, "boost still soft-limited"
print("  PC speaker output is float with a ramped volume (no static at low levels, no clicks) OK")

# A big EQ boost used to be limited inside the EQ, before the volume: +11dB of
# bass on loud music put ~5% of samples through the limiter (heard as static)
# even with the volume at 19%. In float it gets headroom and is only limited
# if it's still over full scale after the volume.
_t = _np_lv.arange(48000) / 48000.0
_bassy = (_np_lv.sin(2 * _np_lv.pi * 60 * _t) * 0.7 * 32767).astype(_np_lv.int16)
_bassy = _np_lv.repeat(_bassy, 2).tobytes()
_eqf = audio_engine._ThreeBandEQ(48000, 2)
_boosted_f = _np_lv.concatenate([_eqf.process_float(_bassy[i:i + 4096], 11.0, 0.0, 0.0)
                                 for i in range(0, len(_bassy), 4096)])
assert _np_lv.abs(_boosted_f).max() > 1.5, "the float EQ leaves the boost unlimited"
_quiet_out = _np_lv.frombuffer(audio_engine._levels_to_float_out(_boosted_f, 0.19, 1.0, 0.19, 2), dtype=_np_lv.float32)
assert _np_lv.abs(_quiet_out - _boosted_f * 0.19).max() < 1e-6, "at 19% the boost fits: nothing limited"
_loud_out = _np_lv.frombuffer(audio_engine._levels_to_float_out(_boosted_f, 1.0, 1.0, 1.0, 2), dtype=_np_lv.float32)
assert _np_lv.abs(_loud_out).max() <= 1.0, "at 100% it's still soft-limited, never clipped"
_flat = audio_engine._ThreeBandEQ(48000, 2).process_float(_bassy[:4096], 0.0, 0.0, 0.0)
assert _np_lv.array_equal(_flat, _np_lv.frombuffer(_bassy[:4096], dtype=_np_lv.int16) / _np_lv.float32(32768.0))
print("  EQ boosts get headroom and are only limited if still over after the volume OK")

# an old config had ONE gain (0-500%); a value below 100% was volume, above was boost
_m = {**_cfgmod.DEFAULT_CONFIG, "local_render_gain": 0.5}
_cfgmod._migrate_local_volume({"local_render_gain": 0.5}, _m)
assert _m["local_volume"] == 0.5 and _m["local_render_gain"] == 1.0, _m
_m = {**_cfgmod.DEFAULT_CONFIG, "local_render_gain": 1.9}
_cfgmod._migrate_local_volume({"local_render_gain": 1.9}, _m)
assert _m["local_volume"] == 1.0 and _m["local_render_gain"] == 1.9, "an old boost stays the boost"
_m = {**_cfgmod.DEFAULT_CONFIG, "local_volume": 0.3, "local_render_gain": 0.5}
_cfgmod._migrate_local_volume({"local_volume": 0.3, "local_render_gain": 0.5}, _m)
assert _m["local_volume"] == 0.3, "an already-migrated config must not be migrated again"
assert _cfgmod.DEFAULT_CONFIG["local_volume"] == 1.0 and _cfgmod.DEFAULT_CONFIG["local_render_gain"] == 1.0
print("  old single-gain config migrates into volume + boost OK; defaults are 100% / no boost")

print("[test] /api/master_volume: scales enabled speakers + PC volume, leaves disabled speakers and the boost alone...")
import types as _mv_types  # noqa: E402
_mv_on = _mv_types.SimpleNamespace(volume=0)
_mv_off = _mv_types.SimpleNamespace(volume=0)
webapp.speaker_mgr.speakers["MV_ON"] = _mv_on
webapp.speaker_mgr.speakers["MV_OFF"] = _mv_off
_mv_saved_speakers_cfg = dict(webapp.config["speakers"])
webapp.config["speakers"]["MV_ON"] = {"enabled": True, "volume": 80}
webapp.config["speakers"]["MV_OFF"] = {"enabled": False, "volume": 80}
webapp.config["local_volume"] = 0.8       # PC volume 80%
webapp.config["local_render_gain"] = 2.0  # boost 200% -- master volume must never touch this
try:
    r = client.post("/api/master_volume", json={"percent": 50})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True and body["local_volume_percent"] == 40, body
    assert webapp.config["speakers"]["MV_ON"]["volume"] == 40, \
        "an enabled speaker's volume should scale with the master percentage"
    assert _mv_on.volume == 40, "the scaled volume must actually reach the zone, not just config"
    assert webapp.config["speakers"]["MV_OFF"]["volume"] == 80, \
        "a disabled speaker must be left untouched by master volume"
    assert webapp.config["local_volume"] == 0.4, "the PC volume should scale by the same percentage"
    assert webapp.config["local_render_gain"] == 2.0, "the PC boost must never be touched by master volume"

    r = client.post("/api/master_volume", json={"percent": 999})  # clamps to 500, doesn't error
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert webapp.config["speakers"]["MV_ON"]["volume"] == 100, \
        "scaling a Sonos speaker up by 500% should still clamp its volume to 100"
    assert r.get_json()["local_volume_percent"] == 100, \
        "scaling UP raises the PC volume too, capped at 100%"
    assert webapp.config["local_render_gain"] == 2.0, "still no change to the boost"

    r = client.post("/api/master_volume", json={"percent": 100})  # back to 100: baseline restored exactly
    assert webapp.config["speakers"]["MV_ON"]["volume"] == 80 and webapp.config["local_volume"] == 0.8
finally:
    del webapp.speaker_mgr.speakers["MV_ON"]
    del webapp.speaker_mgr.speakers["MV_OFF"]
    webapp.config["speakers"] = _mv_saved_speakers_cfg
    webapp.config["local_volume"] = 1.0
    webapp.config["local_render_gain"] = 1.0
print("  OK")

import numpy as _np  # noqa: E402
import struct as _struct  # noqa: E402

# quiet samples, well under the soft-limiter's knee: gain should apply
# as a plain, undistorted multiply (within the float32-normalization
# round-trip's inherent +/-1-count rounding, not exact int math)
_quiet = _struct.pack("<2h", 100, -100)
_boosted = _struct.unpack("<2h", audio_engine._apply_local_gain(_quiet, 2.0))
assert abs(_boosted[0] - 200) <= 1 and abs(_boosted[1] - (-200)) <= 1, \
    f"local_render_gain must actually scale quiet samples ~linearly, got {_boosted}"

# near-full-scale samples: a hard linear multiply would clip a large
# fraction of these outright (verified: 130% gain hard-clips ~17% of a
# 90%-peak test signal) -- the soft limiter must compress instead,
# landing under the ceiling with zero samples pinned exactly at it
_loud = (_np.sin(_np.linspace(0, 2 * _np.pi, 200, False)) * 0.9 * 32767).astype(_np.int16).tobytes()
_loud_boosted = _np.frombuffer(audio_engine._apply_local_gain(_loud, 1.5), dtype=_np.int16)
assert _loud_boosted.max() < 32767 and _loud_boosted.min() > -32768, \
    "near-full-scale audio boosted 150% must be soft-limited, not hard-clipped to the ceiling"
assert (_np.abs(_loud_boosted) >= 32767).sum() == 0, \
    "the soft limiter should never pin samples exactly at full scale the way a hard clip does"
print("  local_render_gain sample scaling OK (quiet audio scales linearly, loud audio soft-limits)")

# the dashboard volume slider goes down as well as up: turning DOWN must be a
# plain linear scale, not run through the limiter (which would still squash a
# loud peak while making the sound quieter)
_full_peak = _struct.pack("<2h", 32000, -32000)
_down = _struct.unpack("<2h", audio_engine._apply_local_gain(_full_peak, 0.9))
assert _down == (28800, -28800), f"90% volume must scale a loud peak by exactly 0.9, got {_down}"
_half = _np.frombuffer(audio_engine._apply_local_gain(_loud, 0.5), dtype=_np.int16)
_orig = _np.frombuffer(_loud, dtype=_np.int16)
assert _np.abs(_half.astype(_np.int32) * 2 - _orig).max() <= 2, "50% volume must be a straight halving"
assert not any(audio_engine._apply_local_gain(_loud, 0.0)), "0% volume is silence"
print("  local volume below 100% is a plain linear scale OK")

r = client.post("/api/local_eq", json={"bass": 6, "mid": -3, "treble": 999})  # treble clamps
assert r.status_code == 200
assert webapp.config["local_eq_bass_db"] == 6.0
assert webapp.config["local_eq_mid_db"] == -3.0
assert webapp.config["local_eq_treble_db"] == 24.0, "EQ bands must clamp to +/-24dB"
r = client.post("/api/local_eq", json={"bass": 0, "mid": 0, "treble": 0})  # restore flat for later tests
assert webapp.config["local_eq_bass_db"] == 0.0
print("  /api/local_eq OK (clamped to +/-24dB)")

print("[test] _ThreeBandEQ: flat is a byte-exact passthrough, each band only affects its own range...")
_RATE = 44100
_t = _np.linspace(0, 0.3, int(_RATE * 0.3), False)


def _tone(freq):
    sig = (0.3 * _np.sin(2 * _np.pi * freq * _t) * 32767).astype(_np.int16)
    return _np.repeat(sig[:, None], 2, axis=1).flatten().tobytes()


def _rms(pcm):
    return _np.sqrt(_np.mean(_np.frombuffer(pcm, dtype=_np.int16).astype(_np.float64) ** 2))


_bass_tone, _treble_tone = _tone(100), _tone(8000)

_flat_eq = audio_engine._ThreeBandEQ(_RATE, 2)
assert _flat_eq.process(_bass_tone, 0.0, 0.0, 0.0) == _bass_tone, \
    "a flat (0,0,0) EQ must be a byte-exact passthrough, not just numerically close"

_bass_boost = audio_engine._ThreeBandEQ(_RATE, 2)
bass_before, bass_after = _rms(_bass_tone), _rms(_bass_boost.process(_bass_tone, 12.0, 0.0, 0.0))
assert bass_after > bass_before * 3, "boosting bass +12dB should strongly affect a 100Hz tone"

_bass_boost_hf = audio_engine._ThreeBandEQ(_RATE, 2)
treble_before, treble_after_bassboost = _rms(_treble_tone), _rms(_bass_boost_hf.process(_treble_tone, 12.0, 0.0, 0.0))
assert 0.8 < treble_after_bassboost / treble_before < 1.2, \
    "boosting bass should NOT meaningfully affect an 8000Hz tone (frequency selectivity)"

_treble_boost = audio_engine._ThreeBandEQ(_RATE, 2)
treble_after = _rms(_treble_boost.process(_treble_tone, 0.0, 0.0, 12.0))
assert treble_after > treble_before * 1.5, "boosting treble +12dB should strongly affect an 8000Hz tone"
print("  OK (bass/treble shelves are frequency-selective, flat setting is a true no-op)")

# an extreme boost on an already-loud signal is exactly the "make it
# shudder" case a hard clip would ruin -- confirm the EQ's own output
# stays soft-limited (no sample pinned exactly at the ceiling), not
# hard-clipped, at the maximum +24dB the dashboard now allows
_loud_bass_tone = (_np.sin(_np.linspace(0, 2 * _np.pi * 30, int(_RATE * 0.3), False))
                    * 0.9 * 32767).astype(_np.int16)
_loud_bass_tone = _np.repeat(_loud_bass_tone[:, None], 2, axis=1).flatten().tobytes()
_extreme_eq = audio_engine._ThreeBandEQ(_RATE, 2)
_extreme_out = _np.frombuffer(_extreme_eq.process(_loud_bass_tone, 24.0, 0.0, 0.0), dtype=_np.int16)
assert (_np.abs(_extreme_out) >= 32767).sum() == 0, \
    "even a +24dB boost on already-loud audio must soft-limit, never hard-clip to the ceiling"
print("  OK (a +24dB boost on loud audio soft-limits, doesn't hard-clip)")

print("[test] _ThreeBandEQ: the fast (FFT) filter matches the sample-by-sample biquad chain it replaced...")


def _reference_eq_chunks(chunks, channels, rate, bass, mid, treble):
    """The original implementation, kept here as the reference: three biquads
    per channel run one sample at a time in Python, state carried across chunks."""
    bands = [[audio_engine._Biquad(), audio_engine._Biquad(), audio_engine._Biquad()] for _ in range(channels)]
    for chain in bands:
        chain[0].set_coeffs(*audio_engine._low_shelf_coeffs(audio_engine._EQ_BASS_HZ, rate, bass))
        chain[1].set_coeffs(*audio_engine._peaking_coeffs(audio_engine._EQ_MID_HZ, rate, mid, audio_engine._EQ_MID_Q))
        chain[2].set_coeffs(*audio_engine._high_shelf_coeffs(audio_engine._EQ_TREBLE_HZ, rate, treble))
    outs = []
    for c in chunks:
        arr = _np.frombuffer(c, dtype=_np.int16).astype(_np.float64).reshape(-1, channels)
        out = _np.empty_like(arr)
        for ch in range(channels):
            b_f, m_f, t_f = bands[ch]
            for i in range(arr.shape[0]):
                out[i, ch] = t_f.process(m_f.process(b_f.process(arr[i, ch])))
        limited = audio_engine._soft_limit((out / 32768.0).astype(_np.float32))
        outs.append((limited * 32767.0).astype(_np.int16))
    return outs


_rng = _np.random.default_rng(7)
_EQ_RATE = 48000
_tt = _np.arange(int(_EQ_RATE * 1.5)) / _EQ_RATE
_music = _np.stack([
    sum(0.15 * _np.sin(2 * _np.pi * f * _tt + p) for f, p in ((60, 0.3), (440, 1.1), (3000, 2.0), (9000, 0.7))),
    sum(0.15 * _np.sin(2 * _np.pi * f * _tt + p) for f, p in ((90, 1.9), (700, 0.2), (5000, 0.5), (12000, 2.4))),
], axis=1) + _rng.standard_normal((len(_tt), 2)) * 0.02
_music_pcm = (_np.clip(_music, -1, 1) * 32767).astype(_np.int16)
# chunk sizes that differ from each other and from the FFT size, as the real
# render loop's do (1024 frames, or 1114/1115 after resampling from 44.1kHz)
_sizes, _pos, _eq_chunks = [1024, 1114, 1115, 700, 1024, 1024, 333], 0, []
while _pos < len(_music_pcm):
    _n = _sizes[len(_eq_chunks) % len(_sizes)]
    _eq_chunks.append(_music_pcm[_pos:_pos + _n].tobytes())
    _pos += _n
for _bands in ((13.0, 0.0, 0.0), (6.0, -3.0, 4.0), (-8.0, 5.0, -6.0), (24.0, 24.0, 24.0), (0.5, 0.0, 0.0)):
    _ref = _reference_eq_chunks(_eq_chunks, 2, _EQ_RATE, *_bands)
    _fast_eq = audio_engine._ThreeBandEQ(_EQ_RATE, 2)
    _worst = 0
    for _c, _r in zip(_eq_chunks, _ref):
        _got = _np.frombuffer(_fast_eq.process(_c, *_bands), dtype=_np.int16).reshape(-1, 2)
        assert _got.shape == _r.shape, (_got.shape, _r.shape)
        _worst = max(_worst, int(_np.abs(_got.astype(_np.int32) - _r.astype(_np.int32)).max()))
    assert _worst <= 1, f"EQ {_bands}: fast filter is {_worst} steps away from the biquad chain (must be <= 1)"
print("  matches to within one 16-bit step at every setting, across uneven chunk boundaries OK")

_t0 = time.perf_counter()
_reference_eq_chunks(_eq_chunks[:20], 2, _EQ_RATE, 13.0, 0.0, 0.0)
_t_ref = time.perf_counter() - _t0
_fast_eq = audio_engine._ThreeBandEQ(_EQ_RATE, 2)
_fast_eq.process(_eq_chunks[0], 13.0, 0.0, 0.0)  # first call builds the impulse response
_t0 = time.perf_counter()
for _c in _eq_chunks[:20]:
    _fast_eq.process(_c, 13.0, 0.0, 0.0)
_t_fast = time.perf_counter() - _t0
# the whole point: this stage must leave the render loop nearly all of each
# 21ms chunk (measured ~15x faster; 3x leaves room for a slow CI machine)
assert _t_fast * 3 < _t_ref, f"fast EQ {_t_fast * 1000:.1f}ms vs per-sample {_t_ref * 1000:.1f}ms for 20 chunks"
print(f"  {_t_ref / _t_fast:.0f}x faster than the per-sample loop OK")

# changing the settings mid-stream must not click: no jump between the last
# sample of one chunk and the first of the next beyond what the music itself does
_sw_eq = audio_engine._ThreeBandEQ(_EQ_RATE, 2)
_sw_out = []
for _i, _c in enumerate(_eq_chunks[:16]):
    _bands = (13.0, 0.0, 0.0) if _i < 8 else (2.0, 4.0, -5.0)
    _sw_out.append(_np.frombuffer(_sw_eq.process(_c, *_bands), dtype=_np.int16).reshape(-1, 2))
_sw = _np.concatenate(_sw_out).astype(_np.int32)
_steps = _np.abs(_np.diff(_sw, axis=0)).max()
_music_steps = _np.abs(_np.diff(_np.concatenate([_np.frombuffer(c, dtype=_np.int16).reshape(-1, 2)
                                                for c in _eq_chunks[:16]]).astype(_np.int32), axis=0)).max()
assert _steps < _music_steps * 4 + 2000, f"EQ change clicked: biggest sample step {_steps} (music's own: {_music_steps})"
print("  changing the EQ mid-stream doesn't click OK")

print("[test] _StandingBacklogGuard: bursts are fine, a queue that never drains is trimmed...")
_g = audio_engine._StandingBacklogGuard(min_backlog=3, window_s=0.5)
_now, _drops = 0.0, 0
for _i in range(200):                     # 4s of bursty-but-draining arrival
    _drops += _g.check([0, 2, 1, 0, 3, 0][_i % 6], _now)
    _now += 0.02
assert _drops == 0, "a queue that keeps returning to empty is bursts, not a backlog"
_g = audio_engine._StandingBacklogGuard(min_backlog=3, window_s=0.5)
_now, _drops = 0.0, []
for _i in range(120):                     # 2.4s with the queue never below 4 chunks
    _drops.append(_g.check(4, _now))
    _now += 0.02
assert [d for d in _drops if d] and sum(_drops) >= 3, _drops
assert _drops.count(3) >= 1 and max(_drops) == 3, "should drop all but one of the standing backlog"
_g = audio_engine._StandingBacklogGuard(min_backlog=3, window_s=0.5)
_now, _drops = 0.0, 0
for _i in range(100):                     # deep, but it does reach 1 every window: not standing
    _drops += _g.check(9 if _i % 20 else 1, _now)
    _now += 0.02
assert _drops == 0, "a queue that dips low each window is draining"
print("  OK")

print("[test] _StreamBacklogGuard: a Sonos stream only skips audio for lag that won't clear...")
_cms = 1024 / 48000 * 1000                # one chunk, ~21ms
_g = audio_engine._StreamBacklogGuard(_cms)
assert (_g.keep, _g.min_standing, _g.hard) == (2, 9, 46), (_g.keep, _g.min_standing, _g.hard)
_now, _drops = 0.0, 0
for _i in range(500):                     # capture bursts of 12-30 chunks that drain straight away
    _drops += _g.check([0, 0, 30, 20, 12, 5, 0, 0][_i % 8], _now)
    _now += 0.02
assert _drops == 0, "a burst the speaker reads straight back out must not be dropped"
_g = audio_engine._StreamBacklogGuard(_cms)
_now, _drops = 0.0, 0
for _i in range(50):
    _drops += _g.check(0, _now)
    _now += 0.02
_now += 0.6                               # the socket write blocked for 600ms (a wifi retry)...
for _d in range(28, -1, -1):              # ...then the speaker drains the 28 queued chunks
    _drops += _g.check(_d, _now)
    _now += 0.001
for _i in range(100):
    _drops += _g.check(0, _now)
    _now += 0.02
assert _drops == 0, "a 600ms stall that then drains must not cost any audio"
_g = audio_engine._StreamBacklogGuard(_cms)
_now, _drops = 0.0, []
for _i in range(150):                     # 3s never less than 12 chunks (~256ms) behind
    _drops.append(_g.check(12, _now))
    _now += 0.02
assert max(_drops) == 10 and _drops.count(10) >= 2, "standing lag is trimmed back to ~50ms"
assert not any(_drops[:45]), "but not before it has stood for a full window"
_g = audio_engine._StreamBacklogGuard(_cms)
assert _g.check(120, 0.0) == 118, "over a second behind: skip to now at once"
assert _g.check(1, 0.02) == 0 and _g.check(0, 1.5) == 0, "and nothing more once caught up"
print("  OK")

print("[test] render loop: lag that piles up in the queue is trimmed, not kept forever...")

# Deterministic by construction: every write to the fake device publishes exactly
# one new chunk, so audio arrives at precisely the rate it is consumed no matter
# how the machine's scheduler treats the threads (a real-time feeder thread can't
# be trusted to keep pace on a busy shared CI runner). A backlog that starts in
# the queue therefore CANNOT drain by itself -- it stays exactly as deep as it
# began, which is the permanent-lag situation -- and only the guard can remove it.
_lockstep = {"samples": [], "rq": None, "written": 0}
_LS_CHUNK = b"\x10\x00" * 1024 * 2


class _LockstepStream(FakeStream):
    def write(self, data):
        time.sleep(0.005)                          # a device call takes some real time
        _lockstep["written"] += len(data)
        audio_engine.broadcaster.publish(_LS_CHUNK)  # ...and one more chunk arrives per chunk played
        if _lockstep["rq"] is not None:
            _lockstep["samples"].append((time.monotonic(), _lockstep["rq"].qsize()))


class _LockstepPyAudio(FakePyAudio):
    def open(self, **kwargs):
        return _LockstepStream()


_real_pa_for_render = audio_engine._pa
audio_engine._pa = _LockstepPyAudio()
_saved_render_cfg = {k: audio_engine.config.get(k) for k in
                     ("local_delay_ms", "local_eq_bass_db", "sample_rate", "channels")}
audio_engine.config.update(local_delay_ms=0, local_eq_bass_db=0.0,
                           sample_rate=44100, channels=2)
_before = set(audio_engine.broadcaster._subs)
_stop = threading.Event()
_rt = threading.Thread(target=audio_engine.render_loop, args=(_stop, ""), daemon=True)
_rt.start()
for _ in range(100):
    _new = set(audio_engine.broadcaster._subs) - _before
    if _new:
        break
    time.sleep(0.05)
assert _new, "the render session never subscribed"
_lockstep["rq"] = audio_engine.broadcaster._subs[_new.pop()]
for _ in range(40):                       # a sudden ~0.9s of lag; each write after this adds a chunk
    audio_engine.broadcaster.publish(_LS_CHUNK)
time.sleep(2.5)
_stop.set()
_rt.join(timeout=3)
audio_engine._pa = _real_pa_for_render
audio_engine.config.update(_saved_render_cfg)
_samples = list(_lockstep["samples"])
# How many writes fit in the time depends on the machine's sleep granularity (a
# shared CI runner sleeps far longer than asked), so judge by elapsed time.
assert len(_samples) >= 30, f"the render loop barely ran ({len(_samples)} writes)"
_t_first = _samples[0][0]
assert _samples[-1][0] - _t_first >= 1.5, "the render loop stopped early"
_peak = max(d for _, d in _samples[:5])
_late = sorted(d for t, d in _samples if t - _t_first >= 1.2)   # long after the guard's first window
assert len(_late) >= 5, f"too few writes late in the run ({len(_late)})"
_after_trim = _late[len(_late) // 2]
assert _peak >= 30, f"test setup: expected a big backlog at the start, saw {_peak}"
assert _after_trim <= 5, (f"a {_peak}-chunk backlog was still {_after_trim} chunks deep at the end -- "
                          f"in lock-step it can only stay that deep if nothing ever trims it")
assert _lockstep["written"] > 30 * 4096, "audio must keep playing while the backlog is trimmed"
print(f"  {_peak}-chunk backlog trimmed to {_after_trim} within seconds, playback continued OK")

# the config is this PC's live one, which may have an app picked right now
config["capture_mode"], config["capture_target_names"] = "system", []
r = client.get("/api/audio_sessions")
body = r.get_json()
assert r.status_code == 200 and "sessions" in body and body["mode"] == "system" and body["targets"] == []
print("  /api/audio_sessions OK")

r = client.post("/api/capture_source", json={"mode": "bogus"})
assert r.status_code == 400
r = client.post("/api/capture_source", json={"mode": "apps", "targets": []})
assert r.status_code == 400, "apps mode with no targets should be rejected"
print("  /api/capture_source OK (rejects invalid input)")

print("[test] per-app audio dispatcher: three failure modes, three different responses...")
import audio_engine  # noqa: E402  (already imported above; re-import is a no-op)
import types as _types
_orig_mode = webapp.config.get("capture_mode")
_orig_targets = webapp.config.get("capture_target_names")


def _with_fake_per_app_audio(fake_module_or_none, target_names, body):
    webapp.config["capture_mode"] = "apps"
    webapp.config["capture_target_names"] = target_names
    if fake_module_or_none is None:
        sys.modules["per_app_audio"] = None  # the documented way to make `import x` raise ImportError
    else:
        sys.modules["per_app_audio"] = fake_module_or_none
    try:
        body()
    finally:
        sys.modules.pop("per_app_audio", None)
        webapp.config["capture_mode"] = _orig_mode
        webapp.config["capture_target_names"] = _orig_targets


try:
    # (a) can't even be imported (e.g. pycaw/comtypes missing -- a non-
    # Windows box, or an old Windows without process-loopback support):
    # this is permanent for the rest of the run, so fall back for good.
    def _check_a():
        audio_engine._capture_loop_apps(threading.Event())  # must not raise
        assert webapp.config["capture_mode"] == "system", \
            "an unimportable per-app backend should fall back to whole-system capture"
    _with_fake_per_app_audio(None, ["spotify.exe"], _check_a)
    print("  OK (unimportable backend falls back to system mode)")

    # (b) imports fine, but listing sessions blew up right now (e.g. a
    # transient COM error): don't punish that with a permanent fallback.
    def _check_b():
        audio_engine._capture_loop_apps(threading.Event())  # must not raise
        assert webapp.config["capture_mode"] == "apps", \
            "a transient listing failure must NOT force a fallback to system mode"
    broken = _types.ModuleType("per_app_audio")
    broken.list_audio_sessions = lambda: (_ for _ in ()).throw(OSError("simulated COM hiccup"))
    _with_fake_per_app_audio(broken, ["spotify.exe"], _check_b)
    print("  OK (a transient listing error is a clean no-op, not a fallback)")

    # (c) backend works fine, none of the selected apps are running yet.
    def _check_c():
        audio_engine._capture_loop_apps(threading.Event())  # not found -- clean no-op
        assert webapp.config["capture_mode"] == "apps", \
            "selected apps simply not running (yet) must NOT force a fallback to system mode"
    fake = _types.ModuleType("per_app_audio")
    fake.list_audio_sessions = lambda: [{"pid": 123, "name": "chrome.exe"}]
    _with_fake_per_app_audio(fake, ["definitely_not_a_running_app.exe"], _check_c)
    print("  OK (no selected app currently running is a clean no-op, not a fallback)")

    # (d) two selected apps both running: each should get mixed in, and
    # a source that stops producing frames should drop out of the mix
    # without affecting the other.
    def _check_d():
        stop = threading.Event()
        t = threading.Thread(target=audio_engine._capture_loop_apps, args=(stop,), daemon=True)
        t.start()
        time.sleep(0.3)
        stop.set()
        t.join(timeout=3)
        assert not t.is_alive(), "mixer thread should stop promptly when told to"
    per_app_audio_fake = _types.ModuleType("per_app_audio")
    per_app_audio_fake.list_audio_sessions = lambda: [
        {"pid": 111, "name": "spotify.exe"}, {"pid": 222, "name": "chrome.exe"}]

    def _fake_capture_loop(pid, stop_event, on_chunk, include_tree=True):
        pcm = (_np.ones(1024 * 2, dtype=_np.int16) * 1000).tobytes()
        while not stop_event.is_set():
            on_chunk(pcm, 48000, 2, 2)
            time.sleep(0.01)
    per_app_audio_fake.capture_loop = _fake_capture_loop
    _with_fake_per_app_audio(per_app_audio_fake, ["spotify.exe", "chrome.exe"], _check_d)
    print("  OK (multiple selected apps mix and stop cleanly)")
finally:
    webapp.config["capture_mode"] = _orig_mode
    webapp.config["capture_target_names"] = _orig_targets

print("[test] Windows loopback capture: default, silence fill, fallbacks, switching...")
# On Windows the cable can be read two ways: WASAPI loopback of "CABLE Input"
# (Windows doesn't treat that as microphone use) or by opening the cable's
# *recording* device "CABLE Output" (which it does). These drive the real
# capture loop against a fake PyAudio that has both, and check which one it
# opens, what it publishes, and that it never gets stuck.
import audio_backend as _ab  # noqa: E402

assert _ab.BACKEND == "pyaudiowpatch"  # the stub above stands in for it, even on Linux CI
_CH = audio_engine.CHUNK


_all_loopback_fakes = []


class _LoopbackFakeStream:
    """A loopback endpoint whose blocking read() returns the `chunks` it has
    ready and then blocks forever -- like Windows, which sends nothing while
    nothing is playing, and like PortAudio, where a stuck read is NOT freed by
    close(). feed() makes more audio available; release() (test cleanup only)
    lets a stuck reader thread finish."""

    def __init__(self, chunks, fail=False):
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.remaining = chunks
        self.fail = fail
        self.released = False
        _all_loopback_fakes.append(self)

    def feed(self, chunks):
        with self._lock:
            self.remaining += chunks
        self._wake.set()

    def release(self):
        self.released = True
        self._wake.set()

    def read(self, n, exception_on_overflow=False):
        if self.fail:
            time.sleep(0.005)
            raise OSError("simulated: Unanticipated host error")
        while True:
            with self._lock:
                if self.remaining > 0:
                    self.remaining -= 1
                    return b"\x01\x00" * n * 2  # non-silent
                self._wake.clear()
            self._wake.wait()  # nothing playing: block, indefinitely
            if self.released:
                raise OSError("released")

    def stop_stream(self):
        pass

    def close(self):
        pass  # deliberately does NOT free a stuck read, exactly like the real thing


class _RecordingFakeStream(FakeStream):
    def read(self, n, exception_on_overflow=False):
        time.sleep(0.004)
        return b"\x02\x00" * n * 2


# the fake cable is silent, so this PC's real level meter (which may well
# show music playing) must not be consulted
_real_silent_check = audio_engine._silent_loopback_check
audio_engine._silent_loopback_check = lambda name: audio_engine._SilentLoopbackCheck(None)


class _CableFakePyAudio:
    def __init__(self, cable_channels=2):
        def dev(name, inch, outch, rate, loop=False):
            d = {"name": name, "maxInputChannels": inch, "maxOutputChannels": outch,
                 "defaultSampleRate": rate, "hostApi": 0}
            if loop:
                d["isLoopbackDevice"] = True
            return d
        self.devices = [
            dev("CABLE Output (VB-Audio Virtual Cable)", 2, 0, 44100.0),
            dev("CABLE Input (VB-Audio Virtual Cable) [Loopback]", cable_channels, 0, 48000.0, loop=True),
            dev("Speakers (Realtek(R) Audio)", 0, 2, 48000.0),
            dev("Speakers (Realtek(R) Audio) [Loopback]", 2, 0, 48000.0, loop=True),
        ]
        self.opened = []  # input_device_index of each capture stream opened, in order
        self.fail_loopback_open = False
        self.loopback_read_fails = False
        self.loopback_chunks = 0

    def get_device_count(self):
        return len(self.devices)

    def get_device_info_by_index(self, i):
        d = dict(self.devices[i])
        d["index"] = i
        return d

    def get_host_api_info_by_type(self, t):
        return {"index": 0}

    def get_host_api_info_by_index(self, i):
        return {"name": "Windows WASAPI"}

    def open(self, **kw):
        if not kw.get("input"):
            return FakeStream()
        idx = kw["input_device_index"]
        self.opened.append(idx)
        if self.devices[idx].get("isLoopbackDevice"):
            if self.fail_loopback_open:
                raise OSError("simulated: Invalid sample rate")
            return _LoopbackFakeStream(self.loopback_chunks, fail=self.loopback_read_fails)
        return _RecordingFakeStream()


_real_pa = audio_engine._pa
_real_engine_time = audio_engine.time
_saved_capture_cfg = {k: audio_engine.config.get(k) for k in
                      ("capture_method", "capture_device_substr", "capture_mode", "capture_target_names",
                       "loopback_silent")}
audio_engine.config["loopback_silent"] = False


class _FastSleepTime:
    """audio_engine's `time`, with sleeps shortened so the open-failure retry
    waits (2s, 4s) don't make the test slow. Only audio_engine sees this."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(s):
        time.sleep(min(s, 0.02))


def _capture_for(fake_pa, seconds, fast_sleep=False):
    """Run the real system-capture loop against `fake_pa` for `seconds`;
    returns (published chunks, status while running, thread stopped in time)."""
    audio_engine._pa = fake_pa
    if fast_sleep:
        audio_engine.time = _FastSleepTime()
    stop = threading.Event()
    sid, q = audio_engine.broadcaster.subscribe(maxlen=100000)
    th = threading.Thread(target=audio_engine._capture_loop_system, args=(stop,), daemon=True)
    th.start()
    time.sleep(seconds)
    status = audio_engine.get_capture_status()
    stop.set()
    th.join(timeout=2)
    audio_engine.broadcaster.unsubscribe(sid)
    audio_engine._pa = _real_pa
    audio_engine.time = _real_engine_time
    chunks = []
    while not q.empty():
        chunks.append(q.get_nowait())
    return chunks, status, not th.is_alive()


_real_restart_downstream = audio_engine._restart_downstream
_restart_calls = []
_saved_format = (audio_engine.config.get("sample_rate"), audio_engine.config.get("channels"))

try:
    audio_engine.config["capture_device_substr"] = "CABLE Output"
    audio_engine.config["capture_mode"] = "system"
    audio_engine.config["capture_target_names"] = []
    audio_engine.config["capture_method"] = "loopback"
    # the format config.json was left holding by earlier (44.1kHz recording-device) runs
    audio_engine.config["sample_rate"], audio_engine.config["channels"] = 44100, 2
    audio_engine._restart_downstream = lambda: _restart_calls.append(1)

    # (0) the render path and Sonos streams latch the capture format when they
    # start, so they must be restarted exactly when the format really changes
    audio_engine._publish_capture_format(44100, 2)
    time.sleep(0.1)
    assert _restart_calls == [], "same format: nothing should restart"
    audio_engine._publish_capture_format(48000, 2)
    time.sleep(0.1)
    assert len(_restart_calls) == 1 and audio_engine.config["sample_rate"] == 48000
    assert load_config()["sample_rate"] == 48000,         "the new format must be saved, so later launches find it and have nothing to restart"
    audio_engine._publish_capture_format(48000, 2)
    time.sleep(0.1)
    assert len(_restart_calls) == 1, "unchanged format must not restart again"
    audio_engine._publish_capture_format(48000, 1)
    time.sleep(0.1)
    assert len(_restart_calls) == 2, "a channel-count change is a format change too"
    _restart_calls.clear()
    audio_engine.config["sample_rate"], audio_engine.config["channels"] = 44100, 2
    print("  format changes restart downstream exactly once OK")

    # (a) lookups: loopback is found by its playback-side name; the recording
    # lookup never resolves to a loopback device (opening one with the
    # blocking recording read would hang whenever nothing plays to it).
    audio_engine._pa = _CableFakePyAudio()
    assert audio_engine.find_loopback_device("CABLE Input")[0] == 1
    assert audio_engine.find_loopback_device("no such device")[0] is None
    assert audio_engine.find_device_index("CABLE Output", want_input=True)[0] == 0
    assert audio_engine.find_device_index("Realtek", want_input=True)[0] is None, \
        "the recording lookup must not return a [Loopback] device"
    assert audio_engine._loopback_render_substr() == "CABLE Input"
    audio_engine.config["capture_device_substr"] = "CABLE-A Output"
    assert audio_engine._loopback_render_substr() == "CABLE-A Input"
    audio_engine.config["capture_device_substr"] = "CABLE Output"
    audio_engine._pa = _real_pa
    print("  device lookups OK")

    # (b) default path: opens the LOOPBACK device (not the microphone-class
    # recording one), at the loopback's own rate, and publishes what it reads
    fake = _CableFakePyAudio()
    fake.loopback_chunks = 6
    chunks, status, stopped = _capture_for(fake, 0.25)
    assert fake.opened == [1], f"loopback should be the only device opened, got {fake.opened}"
    assert status["method"] == "loopback" and status["rate"] == 48000 and status["channels"] == 2, status
    assert status["fallback_reason"] is None
    assert audio_engine.config["sample_rate"] == 48000
    real = [c for c in chunks if any(c)]
    assert len(real) == 6 and all(len(c) == _CH * 4 for c in real), (len(real), len(chunks))
    assert stopped
    time.sleep(0.1)
    assert len(_restart_calls) == 1, "44.1kHz config -> 48kHz loopback must restart downstream once"
    print("  loopback is the default and never opens the recording device OK")

    # (c) Windows sends nothing while idle: the loop keeps the streams alive
    # with real-time silence instead of blocking, then stops promptly
    fake = _CableFakePyAudio()
    fake.loopback_chunks = 0
    chunks, status, stopped = _capture_for(fake, 1.0)
    assert stopped, "an idle loopback must not stop the thread from exiting"
    assert chunks and not any(any(c) for c in chunks), "idle fill must be silence"
    assert all(len(c) == _CH * 4 for c in chunks)
    expected = (1.0 - audio_engine._LOOPBACK_IDLE_GRACE_S) * 48000 / _CH   # ~33 chunks
    assert expected * 0.5 <= len(chunks) <= expected * 1.5, \
        f"silence fill should run at real time (~{expected:.0f} chunks), got {len(chunks)}"
    assert len(_restart_calls) == 1, "same 48kHz format again: no restart"
    print(f"  idle loopback fills real-time silence ({len(chunks)} chunks in 1s) OK")

    # (d) real audio resumes after an idle stretch: silence stops, audio flows
    fake = _CableFakePyAudio()
    stream = _LoopbackFakeStream(0)
    fake.open = lambda **kw: (fake.opened.append(kw["input_device_index"]) or stream)
    audio_engine._pa = fake
    stop = threading.Event()
    sid, q = audio_engine.broadcaster.subscribe(maxlen=100000)
    th = threading.Thread(target=audio_engine._capture_loop_system, args=(stop,), daemon=True)
    th.start()
    time.sleep(0.7)            # idle: silence is being fed
    stream.feed(5)             # playback starts
    time.sleep(0.3)
    stop.set(); th.join(timeout=2)
    audio_engine.broadcaster.unsubscribe(sid)
    audio_engine._pa = _real_pa
    got = []
    while not q.empty():
        got.append(q.get_nowait())
    loud = [i for i, c in enumerate(got) if any(c)]
    assert len(loud) == 5, f"expected the 5 real chunks, got {len(loud)}"
    assert loud[0] > 0, "silence should have been fed before the audio started"
    assert not th.is_alive()
    print("  audio after an idle stretch comes through OK")

    # (e) fallbacks: every reason loopback can't be used ends up on the
    # recording device (with the reason recorded), never on silence
    fake = _CableFakePyAudio()
    del fake.devices[1]            # no loopback device at all (e.g. cable renamed)
    chunks, status, _ = _capture_for(fake, 0.2)
    assert fake.opened == [0] and status["method"] == "recording", (fake.opened, status)
    assert status["fallback_reason"] and "no loopback device" in status["fallback_reason"], status
    assert status["rate"] == 44100
    time.sleep(0.1)
    assert len(_restart_calls) == 2, "falling back to 44.1kHz changes the rate: downstream must restart"
    print("  no loopback device -> recording device, reason reported OK")

    fake = _CableFakePyAudio(cable_channels=6)   # cable switched to a surround format
    chunks, status, _ = _capture_for(fake, 0.2)
    assert fake.opened == [0] and status["method"] == "recording", (fake.opened, status)
    assert "6 channels" in status["fallback_reason"], status
    print("  non-stereo loopback -> recording device OK")

    fake = _CableFakePyAudio()
    fake.fail_loopback_open = True
    chunks, status, _ = _capture_for(fake, 1.0, fast_sleep=True)
    n_fail = audio_engine._LOOPBACK_OPEN_FAILURES_BEFORE_FALLBACK
    # the simulated error is "Invalid sample rate", so each attempt also tries the
    # other usual rates (the cable's format may have changed under us)
    n_tries = n_fail * len(audio_engine._CAPTURE_RATES)
    assert fake.opened == [1] * n_tries + [0], f"expected {n_fail} loopback attempts then the recording device, got {fake.opened}"
    assert status["method"] == "recording" and "would not open" in status["fallback_reason"], status
    assert chunks, "audio must flow on the fallback device"
    print("  loopback that won't open -> recording device after retries OK")

    # a loopback stream that keeps erroring is treated as dead and reopened,
    # not read forever (5 consecutive errors, same as the recording path)
    fake = _CableFakePyAudio()
    fake.loopback_read_fails = True
    chunks, status, stopped = _capture_for(fake, 1.5, fast_sleep=True)
    assert stopped and fake.opened.count(1) >= 2, \
        f"a dead loopback stream must be reopened, opened: {fake.opened}"
    print("  dead loopback stream is reopened OK")

    # (f) the explicit "recording" setting never touches loopback
    audio_engine.config["capture_method"] = "recording"
    fake = _CableFakePyAudio()
    chunks, status, _ = _capture_for(fake, 0.2)
    assert fake.opened == [0] and status["method"] == "recording" and status["fallback_reason"] is None, (fake.opened, status)
    print("  capture_method=recording opens only the recording device OK")

    # (g) dashboard API: validation, switching (which restarts capture), status
    audio_engine.config["capture_method"] = "loopback"
    fake = _CableFakePyAudio()
    fake.loopback_chunks = 10 ** 9
    audio_engine._pa = fake
    r = client.post("/api/capture_method", json={"method": "bogus"})
    assert r.status_code == 400
    r = client.post("/api/capture_method", json={"method": "recording"})
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] and body["configured"] == "recording", body
    assert body["capture"]["method"] == "recording", body
    assert webapp.config["capture_method"] == "recording"
    r = client.post("/api/capture_method", json={"method": "loopback"})
    body = r.get_json()
    assert body["configured"] == "loopback" and body["capture"]["method"] == "loopback", body
    assert body["capture"]["device"].endswith("[Loopback]") and body["capture"]["rate"] == 48000, body
    r = client.get("/api/capture_method")
    assert r.get_json()["supported"] is True
    r = client.get("/api/platform_status")
    assert r.get_json()["capture"]["method"] == "loopback"
    import diagnostics as _diagnostics_mod  # noqa: E402
    snap = _diagnostics_mod.system_snapshot()
    assert "Audio capture: loopback from 'CABLE Input" in snap and "capture_method=loopback" in snap, snap
    assert b'id="captureMethod"' in client.get("/").data
    print("  /api/capture_method, /api/platform_status, diagnostics OK")
finally:
    for _fake_stream in _all_loopback_fakes:
        _fake_stream.release()
    audio_engine._pa = _real_pa
    audio_engine.time = _real_engine_time
    audio_engine._restart_downstream = _real_restart_downstream
    audio_engine.config["sample_rate"], audio_engine.config["channels"] = _saved_format
    if audio_engine._capture_stop_event is not None:
        audio_engine._capture_stop_event.set()
    if audio_engine._capture_thread is not None:
        audio_engine._capture_thread.join(timeout=3)
    audio_engine._stop_all_render_sessions()
    audio_engine._silent_loopback_check = _real_silent_check
    for _k, _v in _saved_capture_cfg.items():
        audio_engine.config[_k] = _v

assert DEFAULT_CONFIG["capture_method"] == ("loopback" if sys.platform == "win32" else "recording"), \
    "Windows defaults to loopback (no microphone access); other platforms have no such option"

# the real downstream restart (render path + Sonos reconnect) must run cleanly with no speakers around
audio_engine._restart_downstream()
time.sleep(0.2)
audio_engine._stop_all_render_sessions()
print("  OK")

wav = webapp.wav_header(44100, 2, 2)
assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE" and b"fmt " in wav and b"data" in wav
print("  wav_header() OK")

# dashboard password: open by default, enforced once PASSWORD_PATH exists,
# stream endpoint always open (Sonos can't do HTTP auth)
def _test_dashboard_password():
    import base64
    from config import PASSWORD_PATH
    if PASSWORD_PATH.exists():
        print(f"  dashboard password test SKIPPED ({PASSWORD_PATH} exists -- won't touch a real one)")
        return
    assert webapp._dashboard_password() is None
    assert client.get("/").status_code == 200, "open when no password file"
    PASSWORD_PATH.parent.mkdir(parents=True, exist_ok=True)
    PASSWORD_PATH.write_text("  s3cret \n", encoding="utf-8")  # whitespace stripped
    try:
        assert webapp._dashboard_password() == "s3cret"
        assert client.get("/").status_code == 401, "protected once the file exists"
        assert client.get("/api/speakers").status_code == 401
        hdr = lambda u, p: {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}
        assert client.get("/", headers=hdr("x", "s3cret")).status_code == 200
        assert client.get("/", headers=hdr("x", "nope")).status_code == 401
        assert client.get("/stream/RINCON_X.wav", headers=hdr("x", "nope")).status_code != 401, \
            "stream endpoint must stay open for Sonos"
    finally:
        PASSWORD_PATH.unlink()
    assert webapp._dashboard_password() is None, "removing the file re-opens the dashboard"
    print("  dashboard password OK (open by default, enforced when set)")


_test_dashboard_password()

print("[test] requests from other websites are refused...")
_delay_before = webapp.config["local_delay_ms"]


def _post_delay(**headers):
    return client.post("/api/delay", json={"delay_ms": 1234},
                       headers={k.replace("_", "-"): v for k, v in headers.items()}).status_code


for _origin in ("https://evil.example", "null", "http://localhost:8000"):
    assert _post_delay(Origin=_origin) == 403, _origin
assert _post_delay(Sec_Fetch_Site="cross-site") == 403
# a text/plain post needs no CORS preflight, so it must be refused too
assert client.post("/api/delay", data='{"delay_ms": 1234}', content_type="text/plain",
                   headers={"Origin": "https://evil.example"}).status_code == 403
assert webapp.config["local_delay_ms"] == _delay_before, "a refused request must change nothing"
# DNS rebinding: someone else's domain pointed at this PC
for _path in ("/", "/api/speakers", "/stream/RINCON_X.wav"):
    assert client.get(_path, headers={"Host": "evil.example:5757"}).status_code == 403, _path
assert _post_delay(Host="evil.example:5757", Origin="http://evil.example:5757") == 403
# every way the dashboard is really opened keeps working
for _host in ("127.0.0.1:5757", "localhost:5757", "192.168.1.5:5757", "[::1]:5757",
              "my-pc:5757", "my-pc.local:5757", "my-pc.lan:5757"):
    assert client.get("/api/speakers", headers={"Host": _host}).status_code == 200, _host
    assert _post_delay(Host=_host, Origin=f"http://{_host}", Sec_Fetch_Site="same-origin") == 200, _host
assert _post_delay() == 200, "no Origin at all (a script, not a web page)"
webapp.config["dashboard_hostnames"] = ["pc.example.net"]
assert client.get("/api/speakers", headers={"Host": "pc.example.net:5757"}).status_code == 200
webapp.config["dashboard_hostnames"] = []
webapp.config["local_delay_ms"] = _delay_before
save_config(webapp.config)
print("  OK")

print("[test] a bad render_devices value is refused, and can't stop the app starting...")
_devices_before = list(webapp.config["render_devices"])
for _bad in ({"devices": 5}, {"devices": "Speakers"}, {"devices": [1]}, {"devices": None}, [1]):
    assert client.post("/api/render_device", json=_bad).status_code == 400, _bad
    assert webapp.config["render_devices"] == _devices_before, _bad
# a config.json that already holds one loads as auto-pick
for _bad in (5, "Speakers", [None]):
    save_config({**webapp.config, "render_devices": _bad})
    assert load_config()["render_devices"] == [], _bad
save_config(webapp.config)
print("  OK")

print("[test] watchdog restarts dropped streams, respects other sources + cooldown...")
import sonos_ctl  # noqa: E402


class FakeAV:
    def __init__(self, uri):
        self.uri = uri

    def GetMediaInfo(self, args):
        return {"CurrentURI": self.uri}

    def SetAVTransportURI(self, args):
        pass


class FakeZone:
    def __init__(self, uid, uri, state):
        self.uid = uid
        self.player_name = f"Fake {uid[-4:]}"
        self.avTransport = FakeAV(uri)
        self._state = state
        self.play_count = 0

    def get_current_transport_info(self):
        return {"current_transport_state": self._state}

    def play_uri(self, uri="", meta="", title="", **kw):
        self.play_count += 1
        self.avTransport.uri = uri
        self._state = "PLAYING"


mgr = sonos_ctl.SpeakerManager()
base = "http://192.168.1.5:5757"
_wd_saved_speakers = dict(webapp.config["speakers"])  # restored at end of this block

uid_a = "RINCON_AAAA0001"
za = FakeZone(uid_a, f"{base}/stream/{uid_a}.wav", "STOPPED")  # our stream, dropped
uid_b = "RINCON_BBBB0002"
zb = FakeZone(uid_b, "x-sonos-spotify:some_song", "PLAYING")   # user picked Spotify
mgr.speakers[uid_a] = za
mgr.speakers[uid_b] = zb
webapp.config["speakers"][uid_a] = {"enabled": True, "volume": 50}
webapp.config["speakers"][uid_b] = {"enabled": True, "volume": 50}

mgr.watchdog_tick(base)
assert za.play_count == 1, "watchdog should have restarted the dropped stream"
assert mgr.streams[uid_a] is True
assert zb.play_count == 0, "watchdog must NOT hijack a speaker playing another source"
assert mgr.streams[uid_b] is False

za._state = "STOPPED"  # drops again immediately
mgr.watchdog_tick(base)
assert za.play_count == 1, "cooldown should prevent an immediate second restart"
# simulate cooldown elapsed. Not a plain 0: the check is
# time.monotonic() - last >= 45, and monotonic() counts from boot, so on a
# freshly booted CI VM (uptime < 45s) 0 would look like "just restarted".
mgr._last_auto_restart[uid_a] = time.monotonic() - 3600
mgr.watchdog_tick(base)
assert za.play_count == 2, "watchdog should restart again after the cooldown"

webapp.config["speakers"][uid_a]["enabled"] = False
za._state = "STOPPED"
mgr._last_auto_restart[uid_a] = 0
mgr.watchdog_tick(base)
assert za.play_count == 2, "disabled speakers must never be auto-restarted"

# boot-claim: a newly-seen speaker sitting idle on some OLD source gets
# claimed for PC audio (this is the Windows-startup case), while one
# actively playing another source (zb, Spotify) stays untouched
uid_c = "RINCON_CCCC0003"
zc = FakeZone(uid_c, "x-sonos-spotify:stale_from_yesterday", "STOPPED")
mgr.speakers[uid_c] = zc
webapp.config["speakers"][uid_c] = {"enabled": True, "volume": 50}
mgr.watchdog_tick(base)
assert zc.play_count == 1, "idle speaker should be claimed at boot"
assert zb.play_count == 0, "actively-playing other source must stay untouched"
webapp.config["speakers"] = _wd_saved_speakers  # don't leak fake speakers to config.json
print("  OK")

print("[test] watchdog periodic resync: reconnects a long-running stream to reset drift...")
uid_d = "RINCON_DDDD0004"
zd = FakeZone(uid_d, f"{base}/stream/{uid_d}.wav", "PLAYING")  # already streaming ours
mgr2 = sonos_ctl.SpeakerManager()
mgr2.speakers[uid_d] = zd
mgr2._boot_started.add(uid_d)  # as if this speaker has been running for a while already
mgr2._last_auto_restart[uid_d] = time.monotonic()  # just (re)started -- fresh connection
webapp.config["speakers"][uid_d] = {"enabled": True, "volume": 50}
try:
    mgr2.watchdog_tick(base)
    assert zd.play_count == 0, "a freshly-(re)started stream must not be reconnected yet"
    assert mgr2.streams[uid_d] is True

    # a reconnect is a second of silence: while there is sound it waits
    # for a gap, however long ago the 10 minutes it used to fire at were
    import audio_engine as _ae_rs
    _silence, _sound = b"\x00" * 4096, (b"\x00\x20" * 2048)
    _ae_rs.broadcaster.publish(_sound)
    mgr2._last_auto_restart[uid_d] = time.monotonic() - sonos_ctl.RESYNC_QUIET_SECONDS - 1
    mgr2.watchdog_tick(base)
    assert zd.play_count == 0, "must not cut into playing audio for a routine reconnect"

    # silence only just started: not a gap yet
    _ae_rs.broadcaster.publish(_silence)
    mgr2.watchdog_tick(base)
    assert zd.play_count == 0, "a split second of silence is not a gap"

    # a real gap: reconnect now, where nobody hears it
    _ae_rs.broadcaster._quiet_since = time.monotonic() - sonos_ctl.RESYNC_QUIET_GAP - 0.1
    _ae_rs.broadcaster.publish(_silence)
    assert _ae_rs.broadcaster.quiet_for() >= sonos_ctl.RESYNC_QUIET_GAP
    mgr2.watchdog_tick(base)
    assert zd.play_count == 1, "an old connection should be reconnected in a silent gap"
    mgr2.watchdog_tick(base)
    assert zd.play_count == 1, "and not again straight after"

    # a young connection is left alone even in a gap
    mgr2._last_auto_restart[uid_d] = time.monotonic() - 60
    mgr2.watchdog_tick(base)
    assert zd.play_count == 1

    # sound that never pauses: reconnected anyway at the long limit
    _ae_rs.broadcaster.publish(_sound)
    assert _ae_rs.broadcaster.quiet_for() == 0
    mgr2._last_auto_restart[uid_d] = time.monotonic() - sonos_ctl.RESYNC_INTERVAL_SECONDS - 1
    mgr2.watchdog_tick(base)
    assert zd.play_count == 2, \
        "a stream running past RESYNC_INTERVAL_SECONDS should be silently reconnected"
    assert mgr2.streams[uid_d] is True
    assert sonos_ctl.RESYNC_INTERVAL_SECONDS >= 3600, "no routine cut-outs every few minutes"
finally:
    webapp.config["speakers"].pop(uid_d, None)
print("  OK")

print("[test] watchdog runs at once when a stream breaks, not at its next routine tick...")
_stop_wd = threading.Event()
mgr2._fast_until = 0.0
_t0 = time.monotonic()
threading.Timer(0.3, mgr2.check_soon).start()
mgr2.wait_for_next_tick(_stop_wd)
_waited = time.monotonic() - _t0
assert _waited < 2.0, f"check_soon() should cut the 8s wait short, waited {_waited:.1f}s"
_t0 = time.monotonic()
mgr2.wait_for_next_tick(_stop_wd)
assert 1.5 < time.monotonic() - _t0 < 3.5, "and the watchdog stays quick for a while after"
_stop_wd.set()
_t0 = time.monotonic()
mgr2.wait_for_next_tick(_stop_wd)
assert time.monotonic() - _t0 < 0.5, "quitting must not wait out the tick"
print("  OK")

print("[test] reconnect_all_streaming: only touches speakers actually streaming ours...")
uid_e = "RINCON_EEEE0005"
ze = FakeZone(uid_e, f"{base}/stream/{uid_e}.wav", "PLAYING")
uid_f = "RINCON_FFFF0006"
zf = FakeZone(uid_f, "x-sonos-spotify:some_song", "PLAYING")  # enabled, but playing something else
mgr3 = sonos_ctl.SpeakerManager()
mgr3.speakers[uid_e] = ze
mgr3.speakers[uid_f] = zf
mgr3.streams[uid_e] = True
mgr3.streams[uid_f] = False
mgr3.reconnect_all_streaming(base)
assert ze.play_count == 1, "a speaker actively streaming our audio must be reconnected"
assert zf.play_count == 0, "a speaker not currently streaming ours must be left alone"
print("  OK")

print("[test] watchdog: grouped speakers share one stream and aren't flagged as another source...")
uid_g, uid_h = "RINCON_GGGG0007", "RINCON_HHHH0008"
zg = FakeZone(uid_g, "", "STOPPED")  # the group's coordinator
zh = FakeZone(uid_h, f"x-rincon:{uid_g}", "STOPPED")
zg.group = zh.group = types.SimpleNamespace(coordinator=zg, members=[zg, zh])
mgr4 = sonos_ctl.SpeakerManager()
mgr4.speakers = {uid_g: zg, uid_h: zh}
_wd_saved_speakers = dict(webapp.config["speakers"])
for _u in (uid_g, uid_h):
    webapp.config["speakers"][_u] = {"enabled": True, "volume": 50}


def _group_state():
    return [(mgr4.streams.get(u), mgr4._other_source.get(u)) for u in (uid_g, uid_h)]


try:
    for _ in range(3):
        mgr4.watchdog_tick(base)
    assert zg.play_count == 1 and zh.play_count == 0, "one start for the whole group"
    assert _group_state() == [(True, None)] * 2, _group_state()

    # the stream may carry any member's uid (here: after reclaiming the
    # second one) and is still ours for all of them
    mgr4.reclaim(uid_h, base)
    mgr4.watchdog_tick(base)
    assert _group_state() == [(True, None)] * 2, _group_state()

    _plays = zg.play_count
    zg._state = "STOPPED"
    for _u in (uid_g, uid_h):
        mgr4._last_auto_restart[_u] = time.monotonic() - 3600
    mgr4.watchdog_tick(base)
    assert zg.play_count == _plays + 1, "a dropped group is restarted once"
    assert sum(mgr4._dropout_count.values()) == 1, "and counted as one dropout"

    zg.avTransport.uri = "x-sonos-htastream:RINCON_X:spdif"
    mgr4.watchdog_tick(base)
    assert _group_state() == [(False, "TV")] * 2, "a real source change shows on every member"

    # the big button: the group gets the stream once, and the TV note clears
    _plays = zg.play_count
    assert len(mgr4.reclaim_all(base)) == 1 and zg.play_count == _plays + 1, "one start for the group"
    mgr4.watchdog_tick(base)
    assert _group_state() == [(True, None)] * 2, _group_state()

    # a switched-off speaker is never taken over by it
    for _u in (uid_g, uid_h):
        webapp.config["speakers"][_u]["enabled"] = False
    _plays = zg.play_count
    assert mgr4.reclaim_all(base) == [] and zg.play_count == _plays
    for _u in (uid_g, uid_h):
        webapp.config["speakers"][_u]["enabled"] = True
finally:
    webapp.config["speakers"] = _wd_saved_speakers
print("  OK")

print("[test] startup: default speaker + new-speaker-enabled default...")
_cfg = sonos_ctl.config
_saved = {k: _cfg.get(k) for k in
          ("default_speaker_ip", "default_speaker_uid", "new_speakers_default_enabled")}
_saved_speakers = dict(_cfg["speakers"])  # these tests call save_config()
try:
    m2 = sonos_ctl.SpeakerManager()

    # _default_enabled_for: follows the config flag, but the default
    # speaker is always enabled
    _cfg["new_speakers_default_enabled"] = False
    _cfg["default_speaker_uid"] = "RINCON_DEFAULT"
    assert m2._default_enabled_for("RINCON_OTHER") is False
    assert m2._default_enabled_for("RINCON_DEFAULT") is True
    _cfg["new_speakers_default_enabled"] = True
    assert m2._default_enabled_for("RINCON_OTHER") is True

    # prime_default_speaker: reachable IP -> registered + uid recorded
    class FakeSoCo:
        def __init__(self, ip):
            if ip == "10.0.0.9":
                raise OSError("unreachable")
            self.ip_address = ip
            self.uid = "RINCON_PRIMED" if ip == "10.0.0.5" else "RINCON_SOMEONEELSE"
            self.player_name = "Primed"
        @property
        def group(self):
            return None
    _orig_soco = sonos_ctl.SoCo
    _orig_sleep = sonos_ctl.time.sleep
    sonos_ctl.SoCo = FakeSoCo
    sonos_ctl.time.sleep = lambda _s: None   # don't wait out the prime retry
    try:
        _cfg["default_speaker_ip"] = ""
        _cfg["default_speaker_uid"] = ""
        assert m2.prime_default_speaker() is None, "blank IP -> nothing"

        _cfg["default_speaker_ip"] = "10.0.0.5"
        _cfg["default_speaker_uid"] = ""
        assert m2.prime_default_speaker() == "RINCON_PRIMED"
        assert _cfg["default_speaker_uid"] == "RINCON_PRIMED", "uid auto-recorded"
        assert "RINCON_PRIMED" in m2.speakers
        assert _cfg["speakers"]["RINCON_PRIMED"]["enabled"] is True

        # IP now answers as a different device -> ignored
        m2b = sonos_ctl.SpeakerManager()
        _cfg["default_speaker_ip"] = "10.0.0.7"  # -> RINCON_SOMEONEELSE
        assert m2b.prime_default_speaker() is None, "uid mismatch -> ignore the IP"

        # unreachable IP -> None, no crash
        m2c = sonos_ctl.SpeakerManager()
        _cfg["default_speaker_uid"] = ""
        _cfg["default_speaker_ip"] = "10.0.0.9"
        assert m2c.prime_default_speaker() is None
    finally:
        sonos_ctl.SoCo = _orig_soco
        sonos_ctl.time.sleep = _orig_sleep

    # set_default_speaker: pin by uid (needs a known IP), and clear
    m3 = sonos_ctl.SpeakerManager()
    m3.speakers["RINCON_X"] = FakeZone("RINCON_X", "", "STOPPED")
    m3.speakers["RINCON_X"].ip_address = "10.0.0.42"
    assert m3.set_default_speaker("RINCON_X") is True
    assert _cfg["default_speaker_ip"] == "10.0.0.42"
    assert _cfg["default_speaker_uid"] == "RINCON_X"
    assert m3.set_default_speaker("RINCON_UNKNOWN") is False, "no IP -> refuse"
    assert m3.set_default_speaker(None) is True
    assert _cfg["default_speaker_ip"] == "" and _cfg["default_speaker_uid"] == ""
    print("  OK")
finally:
    _cfg.update(_saved)
    _cfg["speakers"] = _saved_speakers
    sonos_ctl.save_config(_cfg)

print("[test] on_demand discovery loop: one pass, then idle until asked...")
import main as _main  # noqa: E402
_calls = []
_orig_rd = sonos_ctl.speaker_mgr.rediscover
sonos_ctl.speaker_mgr.rediscover = lambda: _calls.append(1)
try:
    _stop = threading.Event()
    # shrink the 20s safety-net wait so the test is quick
    _t = threading.Thread(target=_main.sonos_discovery_loop, args=(_stop, True), daemon=True)
    # monkeypatch stop_event.wait so the initial 20s becomes instant
    _real_wait = _stop.wait
    _stop.wait = lambda t=None: _real_wait(0.05 if t == 20 else (t or 0))
    _t.start()
    time.sleep(0.6)
    assert len(_calls) == 1, f"on_demand should scan exactly once up front, got {len(_calls)}"
    sonos_ctl.speaker_mgr.rescan_requested.set()  # simulate the Rescan button
    time.sleep(0.4)
    assert len(_calls) == 2, "a rescan request should trigger exactly one more scan"
    _stop.set()
    sonos_ctl.speaker_mgr.rescan_requested.set()
finally:
    sonos_ctl.speaker_mgr.rediscover = _orig_rd
    sonos_ctl.speaker_mgr.rescan_requested.clear()
print("  OK")

print("[test] single-instance lock: second acquire is refused...")
# unique name so this doesn't collide with a real running PC2Sonos.exe
_lock_name = f"PC2Sonos-test-{os.getpid()}"
_h1 = _main.acquire_single_instance_lock(_lock_name)
assert _h1 is not None, "first acquire should succeed"
_h2 = _main.acquire_single_instance_lock(_lock_name)
if sys.platform == "win32":
    assert _h2 is None, "second acquire (same name) must be refused"
    import ctypes as _ct
    _ct.WinDLL("kernel32").CloseHandle(_h1)  # release so nothing wedges
else:
    assert _h2 is None, "second acquire (same name) must be refused (flock)"
    _h1.close()  # releases the flock so nothing wedges
print("  OK")

print("[test] update checker: version compare, and the route never touches the network...")
import updater  # noqa: E402
assert updater._parse_version("v1.2.10") > updater._parse_version("1.2.9"), \
    "1.2.10 must sort newer than 1.2.9 (a plain string compare gets this backwards)"
assert updater._parse_version("v1.2.5") == updater._parse_version("1.2.5")
assert not (updater._parse_version("1.2.5") > updater._parse_version("1.2.5"))
# check_for_update_async() is never called anywhere in this test run, so the
# cache must still be in its untouched default state -- and the route must
# just read that cache, not reach out to GitHub itself.
status = updater.get_status()
assert status["checked"] is False and status["update_available"] is False
r = client.get("/api/update_status")
assert r.status_code == 200 and r.get_json() == status
print("  OK")

# The release notes ride along in the SAME response the version check already
# fetches (no extra request), are capped, and reach the dashboard through the
# route -- so the changelog can be read without downloading anything.
class _FakeGitHubResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


_real_requests_get = updater.requests.get
_gh_calls = []


def _fake_github(url, **kw):
    _gh_calls.append(url)
    return _FakeGitHubResponse({
        "tag_name": "v99.0.0", "name": "PC2Sonos v99.0.0",
        "html_url": "https://github.com/Austinshu/PC2Sonos/releases/tag/v99.0.0",
        "body": "- **Fixed** a thing\r\n- second\r\n" + "x" * 20000,
        "assets": [{"name": updater._ASSET_NAME, "browser_download_url": "https://example.invalid/PC2Sonos-Setup.exe"}],
    })


try:
    updater.requests.get = _fake_github
    updater._check(5)
    _st = updater.get_status()
    assert len(_gh_calls) == 1, "the notes must come from the one request the version check already makes"
    assert _st["update_available"] and _st["latest_version"] == "v99.0.0"
    assert _st["notes"].startswith("- **Fixed** a thing") and len(_st["notes"]) == updater._MAX_NOTES_CHARS
    assert _st["release_url"].endswith("/tag/v99.0.0") and _st["download_url"].endswith("PC2Sonos-Setup.exe")
    assert client.get("/api/update_status").get_json()["notes"] == _st["notes"]
    updater.requests.get = lambda url, **kw: _FakeGitHubResponse({"tag_name": "v99.0.1", "assets": []})
    updater._check(5)  # a release with no body: empty string, never None
    assert updater.get_status()["notes"] == ""
finally:
    updater.requests.get = _real_requests_get
    with updater._lock:
        updater._status.update(checked=False, update_available=False, latest_version=None,
                               download_url=None, release_name=None, release_url=None, notes="")
_page = client.get("/").data.decode("utf-8")
assert 'id="updateNotes"' in _page and "function renderNotes" in _page and "function addInline" in _page
print("  release notes are captured from the one request, capped, and served to the dashboard OK")

print("[test] diagnostics module...")
import diagnostics  # noqa: E402

# system_snapshot() must never raise, even on a non-Windows box with no
# real Sonos/audio hardware -- every Windows-only lookup inside it is
# supposed to degrade to a "n/a (not Windows)" string instead. On an
# actual Windows box (every real PC2Sonos install, and this test suite's
# own dev machine), those same lookups correctly return real data
# instead -- so the assertion has to check for the opposite thing
# depending on which platform is actually running the suite.
snap = diagnostics.system_snapshot()
assert isinstance(snap, str) and "OS:" in snap and "LAN IP:" in snap
if sys.platform == "win32":
    assert "not Windows" not in snap, \
        "on Windows, every lookup should return real data, never the non-Windows placeholder"
elif sys.platform.startswith("linux"):
    assert "Sound server" in snap and "Windows network profile" not in snap, snap
else:
    assert "not Windows" in snap  # confirms the win32-only branches are hit and handled
print("  system_snapshot() OK")

zpath = diagnostics.export_diagnostics_zip()
assert zpath.exists(), "diagnostics zip was not created"
import zipfile as _zipfile
with _zipfile.ZipFile(zpath) as z:
    names = z.namelist()
    assert "snapshot.txt" in names, names
zpath.unlink()  # clean up -- this test doesn't get its own Desktop
print("  export_diagnostics_zip() OK")

# install_global_exception_logging() must not itself raise, and an
# uncaught exception in a background thread must not propagate/crash
# the process -- it should just print and let the thread die quietly.
diagnostics.install_global_exception_logging()


def _boom():
    raise RuntimeError("simulated crash for the excepthook test")


t = threading.Thread(target=_boom, daemon=True)
t.start()
t.join(timeout=2)
assert not t.is_alive()
print("  threading.excepthook installed and doesn't crash the process OK")

print("[test] discovery loop survives a bad rediscover() call...")


def _bad_rediscover():
    raise RuntimeError("simulated discovery failure")


orig_rediscover = sonos_ctl.speaker_mgr.rediscover
sonos_ctl.speaker_mgr.rediscover = _bad_rediscover
import main  # noqa: E402
loop_stop = threading.Event()
loop_thread = threading.Thread(target=main.sonos_discovery_loop, args=(loop_stop,), daemon=True)
loop_thread.start()
time.sleep(0.5)
assert loop_thread.is_alive(), "discovery loop must survive a single bad rediscover() call"
loop_stop.set()
loop_thread.join(timeout=2)
sonos_ctl.speaker_mgr.rediscover = orig_rediscover
print("  OK")

print("[test] discovery: a Sub bonded to a room is not listed as a speaker of its own...")


class _BondZone:
    def __init__(self, uid, name, visible):
        self.uid, self.player_name, self.is_visible = uid, name, visible
        self.ip_address = ""


_bm = sonos_ctl.SpeakerManager()
_bm._zone_meta = lambda zone: (zone.player_name, [])
_room, _sub = _BondZone("RINCON_ROOM", "Living Room", True), _BondZone("RINCON_SUB", "Sub", False)
_saved_speakers = dict(sonos_ctl.config["speakers"])
try:
    # an earlier version already listed the Sub and saved it as a speaker
    _bm.speakers["RINCON_SUB"] = _sub
    _bm.streams["RINCON_SUB"] = True
    sonos_ctl.config["speakers"]["RINCON_SUB"] = {"enabled": True, "volume": 50}
    _bm._discover_zones = lambda: {_room, _sub}
    assert _bm.rediscover() is True
    assert set(_bm.speakers) == {"RINCON_ROOM"}, f"only the room is a speaker, got {set(_bm.speakers)}"
    assert "RINCON_SUB" not in sonos_ctl.config["speakers"], "the saved Sub entry is dropped too"
    assert "RINCON_SUB" not in _bm.streams
finally:
    sonos_ctl.config["speakers"].clear()
    sonos_ctl.config["speakers"].update(_saved_speakers)
print("  OK")

print("[test] per-app mixer: a slow tick doesn't cost any audio...")


def _slow_sessions():
    time.sleep(0.08)  # the once-a-second rescan, on a busy PC
    return [{"name": "player.exe", "pid": 1}]


_fake_paa = types.ModuleType("per_app_audio")
_fake_paa.list_audio_sessions = _slow_sessions
_fake_paa.capture_loop = lambda pid, stop_event, on_chunk: stop_event.wait()
_saved_paa = sys.modules.get("per_app_audio")
_saved_publish = audio_engine.broadcaster.publish
_saved_fmt = audio_engine._publish_capture_format
_saved_targets = config.get("capture_target_names")
_mix_times, _mix_stop = [], threading.Event()
try:
    sys.modules["per_app_audio"] = _fake_paa
    audio_engine.broadcaster.publish = lambda chunk: _mix_times.append(time.monotonic())
    audio_engine._publish_capture_format = lambda rate, channels: None
    config["capture_target_names"] = ["player.exe"]
    _mix_thread = threading.Thread(target=audio_engine._capture_loop_apps, args=(_mix_stop,), daemon=True)
    _mix_thread.start()
    time.sleep(4.5)
    _mix_stop.set()
    _mix_thread.join(timeout=3)
finally:
    audio_engine.broadcaster.publish = _saved_publish
    audio_engine._publish_capture_format = _saved_fmt
    config["capture_target_names"] = _saved_targets
    if _saved_paa is None:
        sys.modules.pop("per_app_audio", None)
    else:
        sys.modules["per_app_audio"] = _saved_paa
# How far behind the clock each chunk went out. Right after a slow tick the
# mixer IS behind, until it has caught up, so what matters is the best it
# got back to over the last second: about nothing if late ticks are made up,
# a few hundred ms (and growing) if each one is lost for good. A stall of
# over half a second is deliberately not replayed, so on a test machine that
# froze for that long, that much doesn't count.
_chunk = 1024 / 48000
_frozen = sum(_b - _a - _chunk for _a, _b in zip(_mix_times, _mix_times[1:]) if _b - _a > 0.5)
_lags = [_t - _mix_times[0] - _i * _chunk for _i, _t in enumerate(_mix_times)]
_lost = min(_lags[-int(1.0 / _chunk):]) - _frozen
_wall = _mix_times[-1] - _mix_times[0]
assert _lost < 0.06, f"the mixer lost {_lost * 1000:.0f}ms of audio in {_wall:.1f}s"
print(f"  {_wall:.1f}s of wall time, {_lost * 1000:.0f}ms behind at best in the last second OK")

print("[test] silent cable loopback: noticed, and all programs captured instead...")
_check = audio_engine._SilentLoopbackCheck(lambda: 0.3)
assert not any(_check.check(100.0 + _i, 100.0 + _i) for _i in range(10)), "loopback that hears sound is left alone"
assert not any(_check.check(200.0 + _i, 200.0) for _i in range(5)), "not before it has lasted"
assert _check.check(205.0, 200.0), "silent for seconds while the cable's meter shows sound"
_idle = audio_engine._SilentLoopbackCheck(lambda: 0.0)
assert not any(_idle.check(300.0 + _i, 0.0) for _i in range(20)), "nothing playing is not a fault"
_levels = iter([0.3, 0.0, 0.3, 0.0, 0.3])
_gaps = audio_engine._SilentLoopbackCheck(lambda: next(_levels))
assert [_gaps.check(400.0 + _i, 0.0) for _i in range(5)] == [False] * 4 + [True], \
    "quiet moments in the music don't start the count again"

# found once, it is remembered: straight to all programs, no cable opened
_saved_flag = config.get("loopback_silent")
_saved_all, _saved_method = audio_engine._read_loop_everything_else, config.get("capture_method")
_saved_pa, _went = audio_engine._pa, []
_stop_mem = threading.Event()
try:
    config["loopback_silent"], config["capture_method"] = True, "loopback"
    audio_engine._pa = None  # touching the cable at all would blow up
    audio_engine._read_loop_everything_else = lambda ev: (_went.append(1), ev.set(), True)[-1]
    if audio_engine._loopback_wanted():
        audio_engine._capture_loop_system(_stop_mem)
        assert _went == [1]
finally:
    audio_engine._pa = _saved_pa
    audio_engine._read_loop_everything_else = _saved_all
    config["loopback_silent"], config["capture_method"] = _saved_flag, _saved_method


class _MuteStream:
    def read(self, n, exception_on_overflow=False):
        time.sleep(n / 48000)
        return b"\x01\x00" * (n * 2)  # the +-1 dither a silent loopback really returns


_after = audio_engine._SILENT_LOOPBACK_AFTER_S
_saved_publish = audio_engine.broadcaster.publish
_saved_paa = sys.modules.get("per_app_audio")
_saved_fmt = audio_engine._publish_capture_format
_heard, _asked, _stop = [], [], threading.Event()


def _everything(pid, stop_event, on_chunk, include_tree=True):
    _asked.append((pid, include_tree))
    while not stop_event.wait(0.02):
        on_chunk(b"\x00\x10" * 2048, 48000, 2, 2)


try:
    audio_engine.broadcaster.publish = lambda chunk: _heard.append(chunk)
    audio_engine._publish_capture_format = lambda rate, channels: None
    audio_engine._SILENT_LOOPBACK_AFTER_S = 0.2
    _check = audio_engine._SilentLoopbackCheck(lambda: 0.3)
    _guard = threading.Timer(15, _stop.set)
    _guard.start()
    assert audio_engine._read_loop_loopback(_MuteStream(), _stop, 48000, 2, _check) == 0
    _guard.cancel()
    assert _check.tripped and not _stop.is_set(), "the silent stream should have been given up on"

    _fake_paa = types.ModuleType("per_app_audio")
    _fake_paa.capture_loop = _everything
    sys.modules["per_app_audio"] = _fake_paa
    _heard.clear()
    threading.Timer(0.5, _stop.set).start()
    assert audio_engine._read_loop_everything_else(_stop) is True
    assert _asked == [(os.getpid(), False)], "everything EXCEPT ourselves"
    assert any(c.count(b"\x10") for c in _heard), "that audio reaches the streams"

    _fake_paa.capture_loop = lambda *a, **k: (_ for _ in ()).throw(OSError("not on this Windows"))
    assert audio_engine._read_loop_everything_else(threading.Event()) is False
finally:
    audio_engine.broadcaster.publish = _saved_publish
    audio_engine._publish_capture_format = _saved_fmt
    audio_engine._SILENT_LOOPBACK_AFTER_S = _after
    if _saved_paa is None:
        sys.modules.pop("per_app_audio", None)
    else:
        sys.modules["per_app_audio"] = _saved_paa
print("  OK")

print("[test] run_calibration_silent() fails clean with no Sonos speakers enabled...")
import calibration  # noqa: E402
import sonos_ctl as _sc  # noqa: E402
_sc.speaker_mgr.speakers.clear()
webapp.config["speakers"].clear()
calibration.run_calibration_silent()
st = calibration.get_status()
assert st["state"] == "error" and "Enable at least one Sonos speaker" in st["detail"], st
print("  OK")

print("[test] donation prompt: routes are always reachable (nothing is gated)...")
r = client.get("/")
assert r.status_code == 200 and b"Sonos speakers" in r.data, "PC2Sonos is free -- / must always show the real dashboard"
print("  / OK")

r = client.get("/stream/fake-uid.wav")
assert r.status_code == 200, "streaming must never be gated"
print("  /stream/<uid>.wav reachable OK")

def _publish_when_subscribed(chunks):
    """Hand `chunks` to the next stream the moment it starts listening. A timer
    can't: a stream that has heard nothing for ~0.27s sends silence filler, so
    on a slow CI runner a late timer put silence ahead of the audio."""
    real = webapp.broadcaster.subscribe

    def subscribe(*args, **kwargs):
        del webapp.broadcaster.subscribe  # once only
        sub = real(*args, **kwargs)
        for chunk in chunks:
            webapp.broadcaster.publish(chunk)
        return sub

    webapp.broadcaster.subscribe = subscribe


# "Reduced bandwidth" sends Sonos mono at the capture rate. It used to halve
# the sample rate to 22050Hz, which a real Sonos cut in and out on.
import struct as _st
import numpy as _np_rb
webapp.config["sonos_stream_quality"] = "reduced"
_rate, _ch = webapp.config["sample_rate"], webapp.config["channels"]
webapp.config["channels"] = 2
try:
    with webapp.app.test_request_context("/stream/rb-test.wav"):
        _gen = webapp.app.view_functions["stream_wav"]("rb-test").response
    _hdr = next(_gen)
    _fmt = _st.unpack("<IHHIIHH", _hdr[16:36])
    assert _fmt[2] == 1 and _fmt[3] == _rate, f"reduced = mono at the capture rate, got {_fmt}"
    _stereo = _np_rb.array([1000, 3000] * 64, dtype=_np_rb.int16).tobytes()
    _publish_when_subscribed([_stereo])
    _mono = _np_rb.frombuffer(next(_gen), dtype=_np_rb.int16)
    assert len(_mono) == 64 and _np_rb.all(_mono == 2000), "both channels averaged into one"
    _gen.close()
finally:
    webapp.config["sonos_stream_quality"] = "full"
    webapp.config["channels"] = _ch
print("  reduced bandwidth streams mono at the normal rate OK")

# A burst of audio (capture catching up, or a short stall on the way to the
# speaker) used to make the stream throw most of it away: an audible skip.
with webapp.app.test_request_context("/stream/burst-test.wav"):
    _gen = webapp.app.view_functions["stream_wav"]("burst-test").response
next(_gen)
_burst = [bytes([_i]) * 4096 for _i in range(30)]          # ~640ms arriving at once

_publish_when_subscribed(_burst)
_got = [next(_gen) for _ in _burst]
_gen.close()
assert _got == _burst, f"the stream dropped {len(_burst) - len(set(_got) & set(_burst))} of 30 chunks from a burst"
print("  a burst of audio reaches the speaker whole, in order OK")

# Low bandwidth: Sonos gets MP3, a sixth of the data, with filler up front
# so the speaker doesn't wait seconds before it starts. Uncompressed is the
# default (it is the one that lines up with PC speakers).
import io as _io_lb
import soundfile as _sf_lb
assert DEFAULT_CONFIG["sonos_stream_quality"] == "full", "uncompressed is the default"
assert DEFAULT_CONFIG["sonos_reserve_ms"] == 0, "no added delay by default"
_q_before = webapp.config["sonos_stream_quality"]
try:
    webapp.config["sonos_stream_quality"] = "compressed"
    assert sonos_ctl.stream_url("http://h:1", "U1") == "http://h:1/stream/U1.mp3"
    webapp.config["sonos_stream_quality"] = "full"
    assert sonos_ctl.stream_url("http://h:1", "U1") == "http://h:1/stream/U1.wav"
    with webapp.app.test_request_context("/stream/lb-test.mp3"):
        _resp = webapp.app.view_functions["stream_wav"]("lb-test", fmt="mp3")
    assert _resp.mimetype == "audio/mpeg"
    _gen = _resp.response
    _tone = (_np_rb.sin(_np_rb.arange(1024 * 150) * 2 * _np_rb.pi * 440 / 48000) * 12000).astype(_np_rb.int16)
    _pcm = _np_rb.repeat(_tone[:, None], 2, axis=1)
    _chunks = [_pcm[_i:_i + 1024].tobytes() for _i in range(0, len(_pcm), 1024)]

    def _publish_tone():
        for _c in _chunks:
            webapp.broadcaster.publish(_c)
            time.sleep(0.002)

    threading.Timer(0.2, _publish_tone).start()
    _mp3 = b""
    while len(_mp3) < webapp.STREAM_FORMATS["mp3"]["pad"] + 60000:
        _mp3 += next(_gen)
    _gen.close()
    _pad = webapp.STREAM_FORMATS["mp3"]["pad"]
    # more filler than this starts the speaker with almost no audio buffered:
    # it cut out constantly on a real speaker at 150KB, and was clean at 90KB
    assert 0 < _pad <= 90_000, _pad
    assert _mp3[:3] == b"ID3" and _mp3[10:10 + _pad] == bytes(_pad), "starts with filler a decoder skips"
    _audio_bytes = len(_mp3) - _pad - 10
    _dec = _sf_lb.SoundFile(_io_lb.BytesIO(_mp3))
    _got = _dec.read(48000, dtype="int16")
    assert _dec.samplerate == 48000 and _dec.channels == 2
    # the decoded sound must BE the tone: same level, nothing added (an
    # earlier version passed int16 to the encoder, which came out as a buzz)
    _seg = _got[12000:36000, 0].astype(_np_rb.float64)
    _spec = _np_rb.abs(_np_rb.fft.rfft(_seg * _np_rb.hanning(len(_seg)))) ** 2
    _k = int(round(440 * len(_seg) / 48000))
    _tone_part = _spec[_k - 3:_k + 4].sum() / _spec.sum()
    assert _tone_part > 0.999, f"only {_tone_part:.1%} of the decoded MP3 is the tone that went in"
    assert 10500 < _np_rb.abs(_seg).max() < 13500, f"level changed: peak {_np_rb.abs(_seg).max():.0f}, sent 12000"
    _fe = webapp._StreamEncoder("flac", 48000, 2)
    _fl_out = b"".join(_fe.encode(_c) for _c in _chunks)
    _fl_dec = _sf_lb.SoundFile(_io_lb.BytesIO(_fl_out)).read(1024 * 100, dtype="int16")
    assert _np_rb.array_equal(_fl_dec, _pcm[:len(_fl_dec)]), "FLAC must come back bit-for-bit"
    _secs = _audio_bytes / (256000 / 8)
    assert 1.5 < _secs < 3.2, f"256kbps: {_audio_bytes} bytes should be about 2s of audio, not {_secs:.1f}s"
    _qc = webapp.app.test_client()
    assert _qc.post("/api/stream_quality", json={"quality": "compressed"}).get_json()["ok"]
    assert _qc.get("/api/stream_quality").get_json()["quality"] == "compressed"
    assert _qc.post("/api/stream_quality", json={"quality": "best"}).status_code == 400
    _fl = webapp._pad_stream_start("flac", b"fLaC\x80\x00\x00\x22" + bytes(34) + b"\xff\xf8rest", 1000)
    assert _fl[4] == 0x00 and _fl[42:46] == b"\x81\x00\x03\xe8" and _fl.endswith(b"\xff\xf8rest"), "FLAC filler is a PADDING block"
finally:
    webapp.config["sonos_stream_quality"] = _q_before
print("  low bandwidth: MP3 at 256kbps with start-up filler, and it is the default OK")

# With nothing playing on the PC nothing is published. The stream must still
# flow (silence, at the real rate): an MP3 stream that sent nothing never
# even answered the speaker, which gave up and stopped.
for _f in ("mp3", "wav"):
    with webapp.app.test_request_context(f"/stream/idle-test.{_f}"):
        _gen = webapp.app.view_functions["stream_wav"]("idle-test", fmt=_f).response
    _t0, _n = time.monotonic(), 0
    _first = None
    while time.monotonic() - _t0 < 1.5:
        _n += len(next(_gen))
        _first = _first or time.monotonic() - _t0
    _gen.close()
    assert _first < 0.6, f"{_f}: first byte took {_first:.2f}s with nothing playing"
    if _f == "wav":
        _want = 1.5 * webapp.config["sample_rate"] * webapp.config["channels"] * 2
        assert 0.8 * _want < _n < 1.15 * _want, f"silence should flow at the real rate: {_n} vs {_want:.0f}"
    else:
        assert _n > webapp.STREAM_FORMATS["mp3"]["pad"], "the MP3 start-up filler and silence were sent"
print("  the stream keeps flowing (silence) while nothing is playing OK")

# A cable set to "studio quality" in Windows is captured at 96/176.4/192 kHz.
# MP3 can't hold that (the encoder refused to start, so Sonos got nothing and
# kept stopping -- seen in a user's diagnostics at 176400Hz); Sonos is sent
# 44.1/48 kHz instead, filtered first so nothing folds down into the audible
# range, and cutting cleanly across chunk boundaries.
print("[test] capture rates above 48kHz are brought down for Sonos...")


def _tone_at(rate, hz, seconds=1.0, amp=10000):
    t = _np_rb.arange(int(rate * seconds)) / rate
    mono = (_np_rb.sin(2 * _np_rb.pi * hz * t) * amp).astype(_np_rb.int16)
    return _np_rb.repeat(mono[:, None], 2, axis=1)


def _peak_level(pcm_bytes):
    """Amplitude of what is in the audio (a single tone, or what's left of one)."""
    x = _np_rb.frombuffer(pcm_bytes, dtype=_np_rb.int16).reshape(-1, 2)[2000:-2000, 0].astype(_np_rb.float64)
    return float(_np_rb.sqrt(_np_rb.mean(x ** 2)) * _np_rb.sqrt(2))


for _in_rate, _want_out in ((176400, 44100), (192000, 48000), (96000, 48000), (88200, 44100)):
    _rs = webapp._StreamResampler(_in_rate, 2)
    assert _rs.out_rate == _want_out, (_in_rate, _rs.out_rate)
    _pcm = _tone_at(_in_rate, 1000)
    _whole = _rs.process(_pcm.tobytes())
    assert abs(len(_whole) // 4 - _in_rate // (_in_rate // _want_out)) < 80, "one in, the right number out"
    assert 9700 < _peak_level(_whole) < 10300, f"the tone keeps its level, got {_peak_level(_whole):.0f}"
    _rs = webapp._StreamResampler(_in_rate, 2)
    _alias = _rs.process(_tone_at(_in_rate, 30000).tobytes())
    _folded = _peak_level(_alias)
    assert _folded < 100, f"{_in_rate}: a 30kHz tone folded down to {_folded:.0f} (should be gone)"
    # same result however the capture happens to be cut into chunks
    _rs = webapp._StreamResampler(_in_rate, 2)
    _flat = _pcm.tobytes()
    _pieces, _i, _sizes = [], 0, [1024, 777, 4096, 33, 2048]
    while _i < len(_flat) // 4:
        _n = _sizes[len(_pieces) % len(_sizes)]
        _pieces.append(_rs.process(_flat[_i * 4:(_i + _n) * 4]))
        _i += _n
    _a = _np_rb.frombuffer(b"".join(_pieces), dtype=_np_rb.int16).astype(_np_rb.int32)
    _b = _np_rb.frombuffer(_whole, dtype=_np_rb.int16).astype(_np_rb.int32)
    _m = min(len(_a), len(_b))
    assert _np_rb.abs(_a[:_m] - _b[:_m]).max() <= 1, "chunking must not change the sound"
_odd = webapp._StreamResampler(50000, 2)  # no whole ratio: still comes out at a legal MP3 rate
assert _odd.out_rate == 48000 and len(_odd.process(_tone_at(50000, 1000).tobytes())) > 0

_cfg_rate = webapp.config["sample_rate"]
try:
    webapp.config["sample_rate"] = 176400
    for _q in ("compressed", "full"):
        webapp.config["sonos_stream_quality"] = _q
        _f = "mp3" if _q == "compressed" else "wav"
        with webapp.app.test_request_context(f"/stream/hi-rate.{_f}"):
            _gen = webapp.app.view_functions["stream_wav"]("hi-rate", fmt=_f).response
        _first = next(_gen) if _f == "wav" else b""
        if _f == "wav":
            assert _st.unpack("<I", _first[24:28])[0] == 44100, "the WAV header says the rate Sonos is sent"
        _hi = _tone_at(176400, 440, seconds=3.0)
        _hi_chunks = [_hi[_i:_i + 1024].tobytes() for _i in range(0, len(_hi), 1024)]

        def _publish_hi():
            for _c in _hi_chunks:
                webapp.broadcaster.publish(_c)
                time.sleep(0.001)

        threading.Timer(0.2, _publish_hi).start()
        _body = b""
        _until = time.monotonic() + 8
        while len(_body) < (260000 if _f == "mp3" else 200000) and time.monotonic() < _until:
            _body += next(_gen)
        _gen.close()
        assert len(_body) > 100000, f"{_f}: the stream must carry sound at 176400Hz, got {len(_body)} bytes"
        if _f == "mp3":
            _dec = _sf_lb.SoundFile(_io_lb.BytesIO(_body))
            assert _dec.samplerate == 44100, _dec.samplerate
            _got = _dec.read(44100, dtype="int16")
            _seg = _got[12000:36000, 0].astype(_np_rb.float64)
            _spec = _np_rb.abs(_np_rb.fft.rfft(_seg * _np_rb.hanning(len(_seg)))) ** 2
            _k = int(round(440 * len(_seg) / 44100))
            assert _spec[_k - 3:_k + 4].sum() / _spec.sum() > 0.99, "the decoded MP3 is the 440Hz tone"
finally:
    webapp.config["sample_rate"] = _cfg_rate
    webapp.config["sonos_stream_quality"] = "full"
print("  OK")

print("[test] a cable whose format changed under us is reopened at its new rate...")
_saved_pa_rate = audio_engine._pa


class _FormatChangedPA:
    def __init__(self, real_rate=None, error="[Errno -9997] Invalid sample rate"):
        self.real_rate, self.error, self.tried = real_rate, error, []

    def open(self, **kw):
        self.tried.append(kw["rate"])
        if kw["rate"] != self.real_rate:
            raise OSError(self.error)
        return "stream"


try:
    audio_engine._pa = _FormatChangedPA(real_rate=176400)
    assert audio_engine._open_capture_stream(3, 2, 48000) == ("stream", 176400)
    assert audio_engine._pa.tried[0] == 48000, "the rate we were told is tried first"
    audio_engine._pa = _FormatChangedPA(real_rate=48000)
    assert audio_engine._open_capture_stream(3, 2, 48000) == ("stream", 48000) and audio_engine._pa.tried == [48000]
    audio_engine._pa = _FormatChangedPA(real_rate=None)
    try:
        audio_engine._open_capture_stream(3, 2, 48000)
        raise AssertionError("no rate works: it must still fail")
    except OSError:
        pass
    audio_engine._pa = _FormatChangedPA(real_rate=44100, error="[Errno -9999] Unanticipated host error")
    try:
        audio_engine._open_capture_stream(3, 2, 48000)
        raise AssertionError("an unrelated error must not trigger the guessing")
    except OSError:
        assert audio_engine._pa.tried == [48000]
finally:
    audio_engine._pa = _saved_pa_rate
print("  OK")


_saved_all = webapp.speaker_mgr.reclaim_all
try:
    webapp.speaker_mgr.reclaim_all = lambda base_url: ["Living Room"]
    _tc = webapp.app.test_client()
    assert _tc.post("/api/take_over").get_json() == {"ok": True, "speakers": ["Living Room"]}
    webapp.speaker_mgr.reclaim_all = lambda base_url: []
    assert _tc.post("/api/take_over").get_json()["ok"] is False
    _page = _tc.get("/").data
    assert b'id="takeBack"' in _page
    for _gone in (b"sync delay", b"Sync delay", b'id="delay', b"autoCalibrate", b"calibResult", b"statDelay"):
        assert _gone not in _page, f"the sync delay section was removed, found {_gone}"
finally:
    webapp.speaker_mgr.reclaim_all = _saved_all
print("  /api/take_over and its button OK")

print("[test] donation prompt: once-a-week throttling and permanent opt-out...")
webapp.config["donated"] = False
webapp.config["last_donate_prompt_at"] = 0

r = client.get("/api/donate/status")
body = r.get_json()
assert body["should_prompt"] is True, "never prompted before -- should prompt now"
print("  first check (never prompted) -> should_prompt True OK")

r = client.get("/api/donate/status")
assert r.get_json()["should_prompt"] is False, "checking again immediately shouldn't re-prompt within the same week"
print("  immediate re-check -> should_prompt False (marked shown) OK")

webapp.config["last_donate_prompt_at"] = time.time() - webapp.DONATE_PROMPT_INTERVAL_SECONDS - 1
r = client.get("/api/donate/status")
assert r.get_json()["should_prompt"] is True, "a full week later, should prompt again"
print("  a week later -> should_prompt True again OK")

r = client.post("/api/donate/dismiss", json={"donated": True})
assert r.status_code == 200 and webapp.config["donated"] is True
webapp.config["last_donate_prompt_at"] = 0  # even "never prompted" shouldn't matter now
r = client.get("/api/donate/status")
assert r.get_json()["should_prompt"] is False, "once donated=True, never prompt again regardless of timing"
print("  dismiss(donated=True) -> permanently suppressed OK")
webapp.config["donated"] = False  # reset for anything running after this
print("  OK")

print("\n[Party Mode]")
import numpy as np
import party_mode
assert party_mode.target_pct(0, 70, 140, 60) == 70, "silent room -> the minimum"
assert party_mode.target_pct(60, 70, 140, 60) == 140, "full-party level -> the maximum"
assert party_mode.target_pct(100, 70, 140, 60) == 140, "never above the maximum"
assert abs(party_mode.target_pct(30, 70, 140, 60) - 105) < 1e-9, "halfway -> halfway"
assert party_mode._step_toward(100, 140) == 100 + party_mode.MAX_STEP_PCT, "moves in small steps"
assert party_mode._step_toward(100, 102) == 102, "a small gap is closed exactly"
assert party_mode._step_toward(140, 70) == 140 - party_mode.MAX_STEP_PCT, "steps down too"
assert party_mode._level_from_block(np.zeros(1024, dtype=np.int16)) == 0.0
quiet = np.full(1024, 100, dtype=np.int16)
lvl0 = party_mode._level_from_block(quiet)
lvl20 = party_mode._level_from_block(quiet, 20.0)
assert abs((lvl20 - lvl0) - 20.0 * (100.0 / 60.0)) < 0.5, "+20 dB = 20 dB more on the meter"
assert party_mode.distance_boost_db(3) == 0 and party_mode.distance_boost_db(1) == 0
assert abs(party_mode.distance_boost_db(6) - 6.02) < 0.05, "doubling the distance = +6 dB"
assert abs(party_mode.distance_boost_db(30) - 20.0) < 0.01, "10x the distance = +20 dB"
webapp.config["party_distance_ft"], webapp.config["party_boost_db"] = 100, 30
assert party_mode.total_boost_db() == party_mode.MAX_TOTAL_BOOST_DB, "total boost is capped"
print("  target mapping, stepping, distance and mic-boost math OK")
_pc = webapp.app.test_client()
_pd = _pc.post("/api/party", json={"min_pct": 50, "max_pct": 30, "boost_db": 99, "distance_ft": 9999, "full_level": 60}).get_json()
assert _pd["max_pct"] >= _pd["min_pct"], "max can't be below min"
assert _pd["boost_db"] == 30 and _pd["distance_ft"] == 100, "boost and distance are capped"
assert "mics" in _pc.get("/api/party/mics").get_json()
assert party_mode.get_status()["active"] is False, "off unless switched on"
for _k, _v in (("party_min_pct", 70), ("party_max_pct", 140), ("party_boost_db", 0), ("party_distance_ft", 3)):
    webapp.config[_k] = _v
print("  /api/party clamps settings, stays off by default OK")

print("\n== 1.6: staying in step, priority, presets, shortcuts, calls, health ==")
# --- a speaker that fell behind is noticed and put back in step ---
class _TickZone:
    """A speaker whose position ticks over once a second of fake time."""
    def __init__(self, started, stalled=0.0):
        self.started, self.stalled, self.now = started, stalled, started + 10.3
        self.avTransport = self
    def GetPositionInfo(self, _args):
        played = int(self.now - self.started - self.stalled)
        return {"RelTime": "%d:%02d:%02d" % (played // 3600, played // 60 % 60, played % 60)}
_tz = _TickZone(started=100.0)
def _tz_sleep(sec): _tz.now += sec
_off = sonos_ctl.playback_offset(_tz, clock=lambda: _tz.now, sleep=_tz_sleep, poll=0.02)
assert abs(_off - 100.0) < 0.05, f"offset should be when the stream began, got {_off}"
_tz2 = _TickZone(started=100.0, stalled=0.5)
def _tz2_sleep(sec): _tz2.now += sec
_off2 = sonos_ctl.playback_offset(_tz2, clock=lambda: _tz2.now, sleep=_tz2_sleep, poll=0.02)
assert abs((_off2 - _off) - 0.5) < 0.05, "half a second of not playing shows as half a second"
class _DeadZone:
    avTransport = None
    def __init__(self): self.avTransport = self
    def GetPositionInfo(self, _a): return {"RelTime": "NOT_IMPLEMENTED"}
assert sonos_ctl.playback_offset(_DeadZone()) is None
assert sonos_ctl.OFFSET_MAX_BLUR_SECONDS < sonos_ctl.SLIP_HICCUP_SECONDS
import random as _rnd16
class _SlowZone:
    """Plays without a break; only its answers are slow and uneven (issue #9)."""
    def __init__(self, lo, hi): self.now, self.lo, self.hi, self.avTransport = 0.0, lo, hi, self
    def GetPositionInfo(self, _a):
        d = _rnd16.uniform(self.lo, self.hi); self.now += d / 2; t = int(self.now); self.now += d / 2
        return {"RelTime": "%d:%02d:%02d" % (t // 3600, t // 60 % 60, t % 60)}
_rnd16.seed(3)
for _lo16, _hi16, _reads in ((0.005, 0.02, True), (0.02, 0.15, False), (0.05, 0.3, False), (0.05, 0.5, False)):
    _z = _SlowZone(_lo16, _hi16); _tr = sonos_ctl.SlipTracker(); _got16 = 0
    def _zs(sec): _z.now += sec
    for _ in range(2000):
        _z.now += 20
        _o = sonos_ctl.playback_offset(_z, clock=lambda: _z.now, sleep=_zs)
        _got16 += _o is not None
        assert not _tr.feed(_o, _z.now), "a healthy speaker that answers slowly never counts as gone quiet"
        assert not _tr.wants_resync(_z.now, 0)
    assert _got16 > 200 or not _reads, "a speaker that answers normally is still measured"
_hz = _TickZone(started=100.0)
_hm = sonos_ctl.SpeakerManager(); _hm.check_soon = lambda: None
class _HP: player_name = "Bar"
_po = sonos_ctl.playback_offset
try:
    for _v in (10.0, 10.3, 10.6): 
        sonos_ctl.playback_offset = lambda _t, _v=_v: _v
        _hm._check_slip("H", _HP(), None, "http://h", 0)
finally:
    sonos_ctl.playback_offset = _po
import health as _hh; _hh._cutouts.clear()
assert "H" not in _hm._stalled, "position readings alone never trigger a recovery restart"
print("  playback position is read to a few hundredths of a second OK")

_st = sonos_ctl.SlipTracker()
assert _st.feed(None, 0) == 0.0 and _st.base is None
assert _st.feed(10.00, 0) == 0.0 and _st.wants_resync(1, 99) == "", "the first reading is the baseline"
assert _st.feed(10.03, 45) == 0.0 and _st.wants_resync(45, 99) == "", "measurement jitter is not a slip"
assert abs(_st.feed(10.33, 90) - 0.30) < 1e-6, "a sudden 0.3s jump is a hiccup"
assert _st.wants_resync(91, 0) == "", "music is playing: wait for a gap"
assert _st.wants_resync(91, sonos_ctl.RESYNC_QUIET_GAP) == "gap", "a silent moment: resync now"
assert _st.feed(10.48, 135) > 0 and _st.hiccups >= sonos_ctl.SLIP_FORCE_SECONDS
assert _st.wants_resync(136, 0) == "", "even badly behind, not straight away"
assert _st.wants_resync(90 + sonos_ctl.SLIP_MAX_WAIT_SECONDS + 1, 0) == "forced", "no gap for 5 minutes: do it anyway"
_st.feed(2.0, 200)
assert _st.slip == 0.0 and _st.wants_resync(201, 99) == "", "a restarted stream starts the count over"
_sd = sonos_ctl.SlipTracker(); _sd.feed(5.0, 0)
for _i in range(1, 9): _sd.feed(5.0 + 0.03 * _i, _i * 45)      # slow drift, no jumps
assert _sd.hiccups == 0.0 and _sd.wants_resync(400 + sonos_ctl.SLIP_MAX_WAIT_SECONDS, 0) == "", \
    "slow drift is never worth an audible restart"
assert _sd.wants_resync(400, sonos_ctl.RESYNC_QUIET_GAP) == "gap", "but it is fixed in a silent moment"
print("  hiccups are counted, resync waits for silence, forced only when badly behind OK")

# --- network priority ---
import socket as _sock16
import net_priority
_srv = _sock16.socket(); _srv.bind(("127.0.0.1", 0)); _srv.listen(1)
_cl = _sock16.socket(); _cl.connect(_srv.getsockname()); _acc, _ = _srv.accept()
assert "no-delay" in net_priority.prioritize(_acc)
assert _acc.getsockopt(_sock16.IPPROTO_TCP, _sock16.TCP_NODELAY), "audio is sent the moment it's ready"
assert net_priority.prioritize(None) == []
_cl.close(); _acc.close(); _srv.close()
assert net_priority.prioritize(_acc) == [], "a dead socket is not an error"
print("  speaker connections get no-delay; failures are harmless OK")

# --- recovery: a dropped connection is noticed and the stream restarted ---
_sw = net_priority.StallWatch(192000)            # 48kHz stereo: 192,000 bytes a second
_ok = {"in_flight": 4000, "timeouts": 0}
assert _sw.feed(None) == "" and _sw.feed(_ok) == "" and _sw.feed(_ok) == ""
assert _sw.feed({"in_flight": 30000, "timeouts": 0}) == "", "0.15s waiting is ordinary Wi-Fi"
assert "stopped receiving" in _sw.feed({"in_flight": 60000, "timeouts": 0}), "0.3s of audio undelivered = a drop"
assert "stalled" in _sw.feed({"in_flight": 0, "timeouts": 1}), "a connection timeout is a drop"
assert _sw.feed({"in_flight": 0, "timeouts": 1}) == "", "reported once, not for ever after"
_swc = net_priority.StallWatch(0)                # compressed: no byte rate to compare with
assert _swc.feed({"in_flight": 900000, "timeouts": 3}) == "", "timeouts before we connected aren't ours"
assert _swc.feed({"in_flight": 900000, "timeouts": 3}) == "" and _swc.feed({"in_flight": 0, "timeouts": 4})
assert net_priority.tcp_info(None) is None
_rm = sonos_ctl.SpeakerManager()
assert _rm.recovery_due("U", 100.0) == ""
_rm._stalled["U"] = (100.0, "it stopped receiving")
assert _rm.recovery_due("U", 100.2) == "", "still dropping out: restarting into a dead link does nothing"
assert _rm.recovery_due("U", 100.05 + sonos_ctl.RECOVER_SETTLE_SECONDS) == "it stopped receiving"
assert _rm.recoveries == 1 and _rm.recovery_due("U", 101.0) == "", "one restart per drop"
_rm._stalled["U"] = (103.0, "again")
assert _rm.recovery_due("U", 105.0) == "", "not twice within seconds: that would be worse than the stutter"
assert _rm.recovery_due("U", 100.7 + sonos_ctl.RECOVER_MIN_GAP_SECONDS + 0.1) == "again"
_rm._stalled["U"] = (200.0, "old")
assert _rm.recovery_due("U", 200.0 + sonos_ctl.RECOVER_FORGET_SECONDS + 1) == "" and "U" not in _rm._stalled, \
    "a stale report is dropped, not acted on much later"
_woke = []
_rm.check_soon = lambda: _woke.append(1)
_rm.note_stall("V", "x"); _rm.note_stall("V", "y")
assert _woke == [1] and _rm._stalled["V"][1] == "y", "the watchdog is woken once per drop"
print("  a dropped connection is detected and its stream restarted once, after it settles OK")

# --- the app's own sounds, mixed over the audio ---
import sounds
from audio_engine import Broadcaster as _B16
_ch = np.frombuffer(sounds.chime(48000, 2), dtype=np.int16)
assert 1.5 < len(_ch) / 2 / 48000 < 3.0, "the welcome chime is about two seconds"
assert 2000 < np.abs(_ch).max() < 12000, "clearly audible, never loud"
assert abs(int(_ch[0])) < 400 and abs(int(_ch[-1])) < 400, "starts and ends without a click"
assert len(sounds.chime(44100, 1)) < len(sounds.chime(44100, 2))
_b = _B16(); _sid, _bq = _b.subscribe(maxlen=50)
_b.play_over(np.full(960, 1000, dtype=np.int16).tobytes())
_b.publish(np.full(480, 100, dtype=np.int16).tobytes())
_b.publish(np.full(960, 100, dtype=np.int16).tobytes())
_m1 = np.frombuffer(_bq.get_nowait(), dtype=np.int16); _m2 = np.frombuffer(_bq.get_nowait(), dtype=np.int16)
assert (_m1 == 1100).all(), "our sound is added to what's playing, not instead of it"
assert (_m2[:480] == 1100).all() and (_m2[480:] == 100).all(), "and stops when it has all been played"
_b.play_over(np.full(480, 30000, dtype=np.int16).tobytes()); _b.publish(np.full(480, 30000, dtype=np.int16).tobytes())
assert np.frombuffer(_bq.get_nowait(), dtype=np.int16).max() == 32767, "loud + loud clips, never wraps"
_bps = 48000 * 4
_r = _B16()
assert _r.recent(0.5, _bps) == b"" 
for _i in range(10): _r.publish(bytes([_i]) * 19200)             # ten 0.1s chunks
_rec = _r.recent(0.25, _bps)
assert len(_rec) == 48000 and _rec[-1] == 9 and _rec[0] == 7, "the newest audio, oldest first"
assert len(_r.recent(5, _bps)) == 192000, "no more than there is"
assert _r.recent(0, _bps) == b""
print("  chime shape, mixing over live audio, recent-audio buffer OK")

# --- keyboard shortcuts ---
import hotkeys
assert hotkeys.parse("ctrl+alt+m") and hotkeys.parse("Ctrl + Alt + M") == hotkeys.parse("ctrl+alt+m")
assert hotkeys.parse("m") is None, "a bare letter would steal that key from every program"
assert hotkeys.parse("volumeup") is not None, "a media key needs no modifier"
for _bad in ("", None, "ctrl+", "hyper+m", "ctrl+alt+notakey", "ctrl+alt"):
    assert hotkeys.parse(_bad) is None, _bad
_hk_saved = {k: webapp.config.get(k) for k in ("hotkeys_enabled", "hotkeys", "presets", "media_volume_keys")}
webapp.config.update(hotkeys_enabled=False, media_volume_keys=False,
                     hotkeys={"mute": "ctrl+alt+m", "take_over": ""},
                     presets=[{"name": "Party", "speakers": {"U1": 20}, "hotkey": "ctrl+alt+1"}])
assert hotkeys.wanted() == [], "off by default: nothing is registered"
webapp.config["hotkeys_enabled"] = True
assert hotkeys.wanted() == [("mute", "ctrl+alt+m"), ("preset:Party", "ctrl+alt+1")], hotkeys.wanted()
webapp.config.update(hotkeys_enabled=False, media_volume_keys=True)
assert [a for a, _ in hotkeys.wanted()] == ["volume_up", "volume_down", "mute"]
print("  shortcut parsing and what gets registered OK")

# --- quiet for calls ---
import call_detect
assert call_detect.call_app([]) == ""
assert call_detect.call_app(["C:#Program Files#Zoom#bin#Zoom.exe".split("#")[-1]]) == "Zoom"
assert call_detect.call_app(["PC2Sonos.exe"]) == "", "our own Party Mode microphone is not a call"
assert call_detect.call_app(["deadlock.exe", "obs64.exe"]) == "", "a game using the mic is not a call"
assert call_detect.call_app(["notepad.exe", "Discord.exe"]) == "Discord"
assert isinstance(call_detect.apps_using_microphone(), list)
print("  call apps are recognised; games and PC2Sonos itself are not OK")

# --- health: cutting out, network verdicts ---
import health
health._cutouts.clear()
_q16 = webapp.config["sonos_stream_quality"]
webapp.config["sonos_stream_quality"] = "full"
health.note_cutout("UX", now=1000.0)
assert health.cutting_out(now=1001.0) == [], "one cut-out is not a pattern"
health.note_cutout("UX", now=1100.0)
assert len(health.cutting_out(now=1101.0)) == 1, "two in ten minutes: say so"
assert health.cutting_out(now=1100.0 + health.CUTOUT_WINDOW_S + 200) == [], "old ones are forgotten"
webapp.config["sonos_stream_quality"] = "compressed"
assert health.cutting_out(now=1101.0) == [], "already on Low bandwidth: nothing to offer"
webapp.config["sonos_stream_quality"] = "full"
_sp = [{"uid": "U1", "name": "Den", "ip": "10.0.0.9"}]
_n = health._check_network(_sp, pinger=lambda ip: (0, 3))[0]
assert _n["status"] == "ok" and not _n["fix"]
_n = health._check_network(_sp, pinger=lambda ip: (25, 4))[0]
assert _n["status"] == "warn" and _n["fix"] == "low_bandwidth", "lost messages: offer Low bandwidth"
_n = health._check_network(_sp, pinger=lambda ip: (0, 140))[0]
assert _n["status"] == "warn", "slow replies are a warning too"
_n = health._check_network(_sp, pinger=lambda ip: (100, None))[0]
assert _n["status"] == "bad"
assert health._check_network(_sp, pinger=lambda ip: None) == [], "ping unavailable: say nothing"
assert health._check_network([{"uid": "U2", "name": "x", "ip": ""}]) == []
assert health.summary([{"status": "ok"}, {"status": "warn"}])["status"] == "warn"
assert health.summary([{"status": "warn"}, {"status": "bad"}]) == {"bad": 1, "warn": 1, "status": "bad"}
assert health.summary([])["status"] == "ok"
webapp.config["sonos_stream_quality"] = _q16
health._cutouts.clear()
print("  cut-out pattern detection and connection verdicts OK")

# --- dashboard pieces and the 1.6 API ---
import extras_ui, whats_new
try:
    extras_ui.inject("<html><head></head><body>no markers</body></html>")
    raise SystemExit("inject() must refuse a page without its markers")
except ValueError:
    pass
for _piece in (extras_ui.STYLE, extras_ui.TOP, extras_ui.ROW, extras_ui.COL, extras_ui.END, extras_ui.TAKEBACK):
    assert "{{" not in _piece and "{%" not in _piece and "{#" not in _piece, "the page is a template: no doubled braces"
_xc = webapp.app.test_client()
_page = _xc.get("/").get_data(as_text=True)
assert "X16:" not in _page, "every marker is filled in"
for _id in ("cutoutBanner", "healthCard", "presetList", "sourcesCard", "shortcutsCard", "welcomeModal", "wizardModal", "muteBtn"):
    assert f'id="{_id}"' in _page, _id
assert "Switch to Low bandwidth" in _page
_ex = _xc.get("/api/extras").get_json()
for _k in ("muted", "hotkeys", "pause_on_calls", "cutting_out", "wizard", "whats_new", "whats_new_items", "can_install_update"):
    assert _k in _ex, _k
assert _ex["can_install_update"] is False, "a source checkout can't update itself"
assert len(_ex["whats_new_items"]) == len(whats_new.WHATS_NEW) >= 5
_r = _xc.post("/api/extras", json={"hotkeys": {"mute": "m"}})
assert _r.status_code == 400 and "shortcut" in _r.get_json()["error"], "an unusable shortcut is refused with a reason"
_r = _xc.post("/api/extras", json={"pause_on_calls": True, "hotkeys": {"mute": "Ctrl+Alt+Q"}}).get_json()
assert _r["pause_on_calls"] is True and _r["hotkeys"]["mute"] == "ctrl+alt+q" and _r["hotkeys"]["take_over"] == ""
_xc.post("/api/extras", json={"pause_on_calls": False})
webapp.config.update(wizard_done=False, last_seen_version="")
assert _xc.get("/api/extras").get_json()["wizard"] is True
assert _xc.get("/api/extras").get_json()["whats_new"] is False, "a new install gets the setup guide, not what's-new as well"
_xc.post("/api/wizard/done")
_ex = _xc.get("/api/extras").get_json()
assert _ex["wizard"] is False and _ex["whats_new"] is False
webapp.config["last_seen_version"] = "1.5"
assert _xc.get("/api/extras").get_json()["whats_new"] is True, "an updated install is shown what's new, once"
_xc.post("/api/whats_new/seen")
assert _xc.get("/api/extras").get_json()["whats_new"] is False
assert _xc.post("/api/presets", json={"name": "  "}).status_code == 400
assert _xc.post("/api/presets/apply", json={"name": "nope"}).status_code == 404
webapp.config["presets"] = [{"name": "Party", "speakers": {"GONE": 20}, "hotkey": ""}]
_pl = _xc.get("/api/presets").get_json()["presets"]
assert _pl[0]["name"] == "Party" and "off the network" in _pl[0]["speakers"][0]
assert _xc.post("/api/presets/delete", json={"name": "PARTY"}).get_json()["ok"] and webapp.config["presets"] == []
_h = _xc.get("/api/health?deep=0").get_json()
assert _h["status"] in ("ok", "warn", "bad") and isinstance(_h["items"], list)
assert _xc.post("/api/welcome_sound").get_json()["seconds"] > 1
for _k, _v in _hk_saved.items():
    webapp.config[_k] = _v
print("  dashboard pieces render; settings, presets, wizard and what's-new endpoints OK")

# --- the in-app updater only ever installs the real release file ---
import updater, hashlib as _hl16, tempfile as _tf16, os as _os16
_payload = b"MZ" + b"x" * 5000
class _Resp:
    def __init__(self, data): self.data = data; self.headers = {"Content-Length": str(len(data))}
    def raise_for_status(self): pass
    def iter_content(self, n):
        for i in range(0, len(self.data), n): yield self.data[i:i + n]
    def __enter__(self): return self
    def __exit__(self, *a): return False
_get = lambda url, **kw: _Resp(_payload)
_dir16 = _tf16.mkdtemp(); _dest = _os16.path.join(_dir16, "Setup.exe")
_url = updater._DOWNLOAD_PREFIX + "v9/PC2Sonos-Setup.exe"
_seen = []
updater.download_installer(_url, _dest, len(_payload), _hl16.sha256(_payload).hexdigest(), progress=_seen.append, get=_get)
assert open(_dest, "rb").read() == _payload and _seen and _seen[-1] == 99
for _args, _why in (((len(_payload) + 1, None), "wrong size"), ((len(_payload), "0" * 64), "wrong checksum")):
    _os16.remove(_dest) if _os16.path.exists(_dest) else None
    try:
        updater.download_installer(_url, _dest, *_args, get=_get)
        raise SystemExit(f"{_why} must be refused")
    except SystemExit: raise
    except Exception: pass
    assert not _os16.path.exists(_dest), f"{_why}: nothing may be left behind to run"
try:
    updater.download_installer("https://evil.example/PC2Sonos-Setup.exe", _dest, get=_get)
    raise SystemExit("a download from anywhere else must be refused")
except ValueError:
    pass
assert updater.can_install_in_app() is False
print("  update download is checked (source, size, checksum) before anything runs OK")

# --- the PC speaker delay: automatic per quality, or the number someone set ---
import config as _cfgmod
from config import effective_delay_ms as _eff, AUTO_DELAY_MS as _AUTO
assert DEFAULT_CONFIG["local_delay_auto"] is True, "new installs get the automatic delay"
assert 80 <= _AUTO["full"] <= 200 and _AUTO["reduced"] == _AUTO["full"] and 1000 <= _AUTO["compressed"] <= 2500
assert _eff({"local_delay_auto": True, "sonos_stream_quality": "full", "local_delay_ms": 999}) == _AUTO["full"]
assert _eff({"local_delay_auto": True, "sonos_stream_quality": "compressed"}) == _AUTO["compressed"]
assert _eff({"local_delay_auto": True, "sonos_stream_quality": "???"}) == _AUTO["full"]
assert _eff({"local_delay_auto": False, "local_delay_ms": 130}) == 130
assert _eff({"local_delay_auto": False, "local_delay_ms": "junk"}) == 0 and _eff({"local_delay_ms": -5}) == 0
_keep = CONFIG_PATH.read_bytes()
import json as _json16
for _stored, _want in (({"has_launched_before": True, "local_delay_ms": 130}, False),   # their number: keep it
                       ({"has_launched_before": True, "local_delay_ms": 0}, True),      # untouched 0: automatic
                       ({"has_launched_before": True, "local_delay_ms": 0, "local_delay_auto": False}, False),
                       ({}, True)):
    CONFIG_PATH.write_text(_json16.dumps(_stored))
    assert load_config()["local_delay_auto"] is _want, _stored
CONFIG_PATH.write_bytes(_keep)
_dsaved = (webapp.config.get("local_delay_ms"), webapp.config.get("local_delay_auto"), webapp.config["sonos_stream_quality"])
webapp.config["sonos_stream_quality"] = "full"
_dc = webapp.app.test_client()
_r = _dc.post("/api/delay", json={"delay_ms": 150}).get_json()
assert _r == {"ok": True, "auto": False, "delay_ms": 150}, "a number someone sets replaces automatic"
_e = _dc.get("/api/extras").get_json()
assert _e["delay_ms"] == 150 and _e["delay_auto"] is False and _e["delay_auto_ms"] == _AUTO["full"]
_r = _dc.post("/api/delay", json={"auto": True}).get_json()
assert _r["auto"] is True and _r["delay_ms"] == _AUTO["full"] and webapp.config["local_delay_ms"] == 150
webapp.config["sonos_stream_quality"] = "compressed"
assert _dc.get("/api/extras").get_json()["delay_ms"] == _AUTO["compressed"], "automatic follows the streaming quality"
assert _dc.post("/api/delay", json={"delay_ms": -40}).get_json()["delay_ms"] == 0
_pg = _dc.get("/").get_data(as_text=True)
assert 'id="syncCard"' in _pg and "I hear PC speakers first" in _pg and "I hear Sonos first" in _pg
webapp.config["local_delay_ms"], webapp.config["local_delay_auto"], webapp.config["sonos_stream_quality"] = _dsaved
save_config(webapp.config)
print("  automatic delay per quality, a set number wins, existing settings are kept OK")

# --- measuring the sync with a microphone ---
import sync_measure as _sm
_rng = np.random.default_rng(7); _R = _sm.RATE
_sent = _rng.normal(0, 3000, _R * 8)
def _room(delay_ms, echo_ms=None, level=0.5, noise=800):
    mic = _rng.normal(0, noise, _R * 8)
    d = int(delay_ms * _R / 1000); mic[d:] += level * _sent[:len(_sent) - d]
    if echo_ms:
        e = int(echo_ms * _R / 1000); mic[e:] += level * 0.8 * _sent[:len(_sent) - e]
    return mic
assert abs(_sm.first_arrival(_sm.arrivals(_room(165), _sent, 0, 0)) - 165) <= 1
assert abs(_sm.first_arrival(_sm.arrivals(_room(1700, 1735), _sent, 0, 0)) - 1700) <= 1, \
    "the direct sound, not the echo off the wall after it"
assert abs(_sm.first_arrival(_sm.arrivals(_room(300), _sent, 0.05, 0)) - 350) <= 1, \
    "a recording that started 50ms later heard it 50ms later"
assert abs(_sm.first_arrival(_sm.arrivals(_room(297, level=0.05), _sent, 0, 0)) - 297) <= 1, "a faint, far-off speaker still counts"
assert _sm.first_arrival(_sm.arrivals(_rng.normal(0, 800, _R * 8), _sent, 0, 0)) is None, \
    "a microphone that can't hear the speakers gives no answer, not a wrong one"
assert _sm.arrivals(np.zeros(10), _sent, 0, 0) == [] and _sm.first_arrival([]) is None
assert _sm.new_delay(0, 165, 297) == 130, "PC speakers 132ms ahead at no delay -> hold them back 130"
assert _sm.new_delay(130, 296, 300) == 130 and _sm.new_delay(130, 317, 302) == 130, "already together: left alone"
assert _sm.new_delay(130, 296, 336) == 170 and _sm.new_delay(130, 330, 296) == 95, "a real gap is corrected"
assert _sm.new_delay(200, 400, 250) == 50 and _sm.new_delay(0, 300, 200) == 0, "PC speakers late: less delay, never below 0"
assert _sm.new_delay(0, 168, 1701) == 1535, "Low bandwidth"
assert len(_sm._to_rate(np.zeros(48000), 48000)) == _R and len(_sm._to_rate(np.zeros(44100), 44100)) == _R
assert _sm.get_status()["state"] == "idle", "it never runs unless someone presses the button"
_mc = webapp.app.test_client()
assert _mc.get("/api/sync/status").get_json()["state"] == "idle"
assert "Measure with microphone" in _mc.get("/").get_data(as_text=True)
import audio_engine as _ae16
assert _ae16.hush_local is False
print("  microphone sync measurement: finds each speaker, ignores echoes, refuses to guess OK")

# --- the 1.6 dashboard script must parse: one stray quote stops ALL of it ---
import re as _re16, shutil as _sh16, subprocess as _sp16, tempfile as _tf17, os as _os17
import astral_ui
assert "{{" not in astral_ui.ASTRAL and "{%" not in astral_ui.ASTRAL and "{#" not in astral_ui.ASTRAL
_js = "\n".join(_re16.findall(r"<script>(.*?)</script>", extras_ui.END + astral_ui.ASTRAL, _re16.S))
assert _js.count("`") % 2 == 0
if _sh16.which("node"):
    _jsf = _os17.path.join(_tf17.mkdtemp(), "x16.js")
    open(_jsf, "w", encoding="utf-8").write(_js)
    _chk = _sp16.run(["node", "--check", _jsf], capture_output=True, text=True)
    assert _chk.returncode == 0, "the dashboard script has a syntax error:\n" + _chk.stderr[:600]
    print("  1.6 dashboard script parses OK")
else:
    print("  (node not installed: dashboard script syntax not checked)")

# --- the astral screen follows the music ---
import visuals as _vz
_tt = np.arange(4096) / 48000.0
def _vtone(hz, amp=8000, ch=2):
    return np.repeat((amp * np.sin(2 * np.pi * hz * _tt)).astype(np.int16)[:, None], ch, axis=1).tobytes()
_lo, _mi, _hi = (_vz.spectrum(_vtone(h), 48000, 2) for h in (60, 1000, 8000))
assert int(np.argmax(_lo["bands"])) < 4 < int(np.argmax(_mi["bands"])) < 11 <= int(np.argmax(_hi["bands"])), \
    "bass, middle and top land in the low, middle and high bands"
assert len(_lo["bands"]) == _vz.BANDS and all(0 <= b <= 1 for b in _lo["bands"]) and 0.5 < _lo["level"] <= 1
assert _vz.spectrum(_vtone(1000, amp=800), 48000, 2)["level"] < _mi["level"], "quieter music moves it less"
_sil = _vz.spectrum(b"\x00" * 8192, 48000, 2)
assert _sil["level"] == 0 and not any(_sil["bands"]), "silence is stillness"
assert _vz.spectrum(b"", 48000, 2) == _sil and _vz.spectrum(b"\x01\x00" * 10, 48000, 2) == _sil
assert _vz.spectrum(_vtone(1000, ch=1), 44100, 1)["level"] > 0.5, "mono and other rates work"
_vc = webapp.app.test_client()
_vf = _vc.get("/api/visuals").get_json()
assert len(_vf["bands"]) == _vz.BANDS and _vf["lag_ms"] >= 165, "frames say how much later the room hears them"
_vp = _vc.get("/").get_data(as_text=True)
assert 'id="astral"' in _vp and "Astral screen" in _vp
assert DEFAULT_CONFIG["astral_screen"] is False, "it costs graphics power: opt in"
_akeep = CONFIG_PATH.read_bytes()
for _stored, _want in (({"astral_screen": True}, False),                                # 1.6.0's default, never chosen
                       ({"astral_screen": True, "astral_hide_after_s": 15}, True),      # someone using it
                       ({"astral_screen": True, "astral_opt_in": True}, True),          # switched on since
                       ({"astral_screen": False}, False), ({}, False)):
    CONFIG_PATH.write_text(_json16.dumps(_stored))
    assert load_config()["astral_screen"] is _want, _stored
CONFIG_PATH.write_bytes(_akeep)
_acode = _re16.sub(r"/\*.*?\*/", "", astral_ui.ASTRAL, flags=_re16.S)
assert "shadowBlur" not in _acode and "backdrop-filter" not in _acode, "no per-frame blurs (issue #9)"
assert "FRAME_MS" in _acode
assert _vc.post("/api/extras", json={"astral_screen": False}).get_json()["astral_screen"] is False
assert _vc.post("/api/extras", json={"astral_screen": True}).get_json()["astral_screen"] is True
assert DEFAULT_CONFIG["astral_hide_after_s"] == 0, "the controls never hide unless someone asks"
assert _vc.post("/api/extras", json={"astral_hide_after_s": 30}).get_json()["astral_hide_after_s"] == 30
assert _vc.post("/api/extras", json={"astral_hide_after_s": "junk"}).get_json()["astral_hide_after_s"] == 30
assert _vc.post("/api/extras", json={"astral_hide_after_s": -5}).get_json()["astral_hide_after_s"] == 0
assert "Hide controls: never" in _vp
assert 'id="astralShow"' in _vp and "Show controls" in _vp, "there is always a button to bring the controls back"
print("  astral screen: bands follow the music, silence is still, it can be switched off OK")

# --- the default output plays by itself: no second copy; lookup never blocks ---
import threading as _th17, time as _t17
import windows_audio as _wa17
_wa_keep, _plat_keep = _wa17.current_default_playback_name, sys.platform
sys.platform = "win32"
for _name, _want in (("Speakers (Realtek)", "Speakers (Realtek)"), ("CABLE Input (VB)", None), ("", None)):
    _wa17.current_default_playback_name = lambda _n=_name: _n
    assert audio_engine._speaker_playing_by_itself() == _want, _name
_wa17.current_default_playback_name = lambda: "Speakers (Realtek)"
_done17 = _th17.Event()
_w17 = _th17.Thread(target=audio_engine._watch_default_output, args=(_done17,))
_w17.start(); _t17.sleep(0.2)
assert audio_engine._plays_by_itself == "Speakers (Realtek)"
_done17.set(); _w17.join(2)
assert not _w17.is_alive() and audio_engine._plays_by_itself is None
_wa17.current_default_playback_name, sys.platform = _wa_keep, _plat_keep
print("  a speaker Windows already plays gets no delayed copy OK")

# --- a speaker with a new address replaces the old entry, a silent one doesn't ---
import sonos_ctl as _sc17
class _Z17:
    is_visible, group = True, None
    def __init__(self, ip, name): self.uid, self.ip_address, self._n = "RINCON_MOVED", ip, name
    @property
    def player_name(self):
        if self._n is None: raise OSError("unreachable")
        return self._n
_mgr = _sc17.speaker_mgr
_keep17 = (dict(_mgr.speakers), _mgr._discover_zones, dict(config["speakers"]), set(_mgr._known_ips))
for _ip, _nm, _want in (("10.0.0.1", "Den", "10.0.0.1"), ("10.0.0.2", "Den", "10.0.0.2"), ("10.0.0.3", None, "10.0.0.2")):
    _mgr._discover_zones = lambda _z=_Z17(_ip, _nm): {_z}
    assert _mgr.rediscover()
    assert _mgr.speakers["RINCON_MOVED"].ip_address == _want, (_ip, _want)
_mgr.speakers.clear(); _mgr.speakers.update(_keep17[0]); _mgr._discover_zones = _keep17[1]
config["speakers"] = _keep17[2]; _mgr._known_ips = _keep17[3]
print("  a speaker that changed address is followed OK")

# --- every tray menu item builds and clicks, speakers and presets included ---
# Windows only: on Linux pystray needs a display just to be imported
if sys.platform == "win32":
    import pystray as _ps17, tray_icon as _ti17, extras as _ex17
    _calls17 = []
    _keep17 = (_mgr.list, _mgr.set_enabled, _ex17.apply_preset, config.get("presets"))
    _mgr.list = lambda: [{"uid": "u1", "name": "Den", "enabled": True}]
    _mgr.set_enabled = lambda uid, on, url: _calls17.append((uid, on))
    _ex17.apply_preset = lambda name: _calls17.append(name)
    config["presets"] = [{"name": "Party"}]
    _menu17 = _ti17._menu(config, lambda: None)
    _subs = {i.text: list(i.submenu) for i in _menu17 if i.submenu}
    for _items in _subs.values():
        for _i in _items:
            if _i.text in ("Den", "Party"):
                _i(None)
    _t17.sleep(0.3)
    assert ("u1", False) in _calls17 and "Party" in _calls17, (_subs.keys(), _calls17)
    _mgr.list, _mgr.set_enabled, _ex17.apply_preset, config["presets"] = _keep17
    print("  tray speaker and preset items build and click OK")

print("\nALL LOGIC TESTS PASSED")
