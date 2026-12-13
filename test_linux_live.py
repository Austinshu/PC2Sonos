"""
End-to-end test on Linux against a real PulseAudio or PipeWire server: the
whole app, with null sinks standing in for the speakers. No Sonos needed --
the stream a speaker would pull is fetched here instead.

It changes the server's default output and loads modules while it runs, so it
only runs when asked (CI does):  PC2SONOS_LIVE=1 python test_linux_live.py
"""

import array
import io
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

if not sys.platform.startswith("linux") or os.environ.get("PC2SONOS_LIVE") != "1":
    print("skipped: needs Linux, a sound server and PC2SONOS_LIVE=1")
    sys.exit(0)

import soundfile  # noqa: E402

import linux_audio  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 5799
RATE = 48000
DELAY_MS = 500
HOME = tempfile.mkdtemp(prefix="pc2sonos-live-")
LOG = os.path.join(HOME, "app.log")
ENV = dict(os.environ, XDG_CONFIG_HOME=HOME, PYTHONUNBUFFERED="1")
ENV.pop("PC2SONOS_LOG", None)


def pactl(*args):
    return linux_audio._pactl(*args).strip()


def wait_for(what, cond, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def rms(samples):
    return math.sqrt(sum(float(s) * s for s in samples) / len(samples)) if len(samples) else 0.0


class Tone(threading.Thread):
    """An "app" playing a 440Hz tone to whatever the default output is."""

    def __init__(self):
        super().__init__(daemon=True)
        self.proc = subprocess.Popen(
            ["pacat", "--playback", "--format=s16le", f"--rate={RATE}", "--channels=2",
             "--latency-msec=30", "--client-name=tone"], stdin=subprocess.PIPE)
        self.done = threading.Event()

    def run(self):
        chunk = array.array("h")
        for n in range(RATE // 10):  # 100ms = 44 whole periods
            v = int(16000 * math.sin(2 * math.pi * 440 * n / RATE))
            chunk.extend((v, v))
        try:
            while not self.done.is_set():
                self.proc.stdin.write(chunk.tobytes())
                self.proc.stdin.flush()
        except OSError:
            pass

    def stop(self):
        self.done.set()
        self.proc.kill()
        self.proc.wait()


class Recorder(threading.Thread):
    """Records a sink's monitor: what would come out of that speaker."""

    def __init__(self, sink):
        super().__init__(daemon=True)
        self.proc = subprocess.Popen(
            ["parec", f"--device={sink}.monitor", "--format=s16le", f"--rate={RATE}", "--channels=1",
             "--latency-msec=20", "--client-name=recorder"], stdout=subprocess.PIPE, bufsize=0)
        self.data = bytearray()
        self.start()

    def run(self):
        while True:
            chunk = self.proc.stdout.read(4096)
            if not chunk:
                return
            self.data.extend(chunk)

    def samples(self):
        return array.array("h", bytes(self.data[:len(self.data) // 2 * 2]))

    def stop(self):
        self.proc.kill()
        self.proc.wait()


def speaker_level(seconds=1.0):
    rec = Recorder("fake_speakers")
    time.sleep(seconds + 0.3)
    rec.stop()
    return rms(rec.samples()[-int(RATE * seconds):])


def our_streams(kind):
    """{stream number: sink/source name} of the app's own streams of a kind."""
    names = linux_audio._short_names("sinks" if kind == "sink-inputs" else "sources")
    return {s["number"]: names.get(s["device"]) for s in linux_audio._streams(kind) if s["app"] == "PC2Sonos"}


def fetch(path, seconds):
    """Read a stream the way a speaker does, for `seconds` of wall time."""
    data = bytearray()
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=10) as r:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            data.extend(r.read1(65536))
    return bytes(data)


def start_app():
    log = open(LOG, "a")
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "main.py")], cwd=HERE, env=ENV,
                            stdout=log, stderr=log)

    def up():
        assert proc.poll() is None, f"the app exited with {proc.returncode}"
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/level", timeout=1).read()
            return True
        except OSError:
            return False
    wait_for("the dashboard", up, 40)
    wait_for("capture", lambda: list(our_streams("source-outputs").values()) == ["PC2Sonos.monitor"])
    wait_for("delayed playback", lambda: list(our_streams("sink-inputs").values()) == ["fake_speakers"])
    return proc


def check_restored():
    assert linux_audio.default_sink() == "fake_speakers", linux_audio.default_sink()
    assert not linux_audio.sink_exists("PC2Sonos"), "the virtual output must be gone"


def run_tests():
    print(f"[live] server: {linux_audio.server_name()}")
    data_dir = os.path.join(HOME, "PC2Sonos")
    os.makedirs(data_dir)
    with open(os.path.join(data_dir, "config.json"), "w") as f:
        json.dump({"local_delay_ms": DELAY_MS, "http_port": PORT, "has_launched_before": True,
                   "donated": True}, f)

    print("[live] start: the virtual output becomes the default...")
    app = start_app()
    assert linux_audio.default_sink() == "PC2Sonos"
    with open(os.path.join(data_dir, "config.json")) as f:
        assert json.load(f)["previous_default_output"] == "fake_speakers"
    print("  OK")

    print("[live] audio reaches the speaker, held back by the sync delay...")
    time.sleep(2)
    rec = Recorder("fake_speakers")
    time.sleep(1.5)
    started_at = len(rec.data) // 2
    tone = Tone()
    tone.start()
    time.sleep(4)
    rec.stop()
    samples = rec.samples()
    assert rms(samples[:started_at]) < 100, "silence before the tone"
    onset = next((i for i in range(started_at, len(samples)) if abs(samples[i]) > 4000), None)
    assert onset is not None, "the tone never reached the speaker"
    delay = (onset - started_at) / RATE
    print(f"  arrived after {delay * 1000:.0f}ms (sync delay {DELAY_MS}ms)")
    assert DELAY_MS / 1000 - 0.05 <= delay <= DELAY_MS / 1000 + 1.5, delay
    level = rms(samples[-RATE:])
    assert level > 5000, f"level at the speaker is {level:.0f}"
    print("  OK")

    print("[live] the stream a Sonos speaker would pull...")
    wav = fetch("/stream/test.wav", 3)
    pcm = array.array("h", wav[44:44 + (len(wav) - 44) // 2 * 2])
    assert wav[:4] == b"RIFF" and rms(pcm[-RATE:]) > 3000, "WAV stream is silent"
    mp3 = fetch("/stream/test.mp3?pad=0", 3)
    decoded, rate = soundfile.read(io.BytesIO(mp3), dtype="int16", always_2d=True)
    assert len(decoded) > rate and rms(decoded[-rate:, 0].tolist()) > 3000, "MP3 stream is silent"
    tone.stop()
    time.sleep(1.5)
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/stream/test.wav", timeout=10) as r:
        rate = int.from_bytes(r.read(44)[24:28], "little")
    idle = fetch("/stream/test.wav", 4)
    seconds = (len(idle) - 44) / (rate * 4)
    print(f"  idle: {seconds:.1f}s of audio in 4s")
    assert 3.2 <= seconds <= 5.0, "with nothing playing the stream must still flow in real time"
    print("  OK")

    print("[live] delayed playback pushed onto our own output (an echo loop)...")
    number = next(iter(our_streams("sink-inputs")))
    try:
        pactl("move-sink-input", str(number), "PC2Sonos")
        print("  the server moved it")
    except linux_audio.PulseError as e:
        print(f"  the server refused: {e}")
    time.sleep(5)
    wait_for("playback back on the speaker",
             lambda: list(our_streams("sink-inputs").values()) == ["fake_speakers"])
    print("  OK")

    print("[live] capture pushed onto another source (e.g. a microphone)...")
    number = next(iter(our_streams("source-outputs")))
    try:
        pactl("move-source-output", str(number), "fake_other.monitor")
        print("  the server moved it")
    except linux_audio.PulseError as e:
        print(f"  the server refused: {e}")
    time.sleep(5)
    wait_for("capture back on the virtual output",
             lambda: list(our_streams("source-outputs").values()) == ["PC2Sonos.monitor"])
    tone = Tone()
    tone.start()
    time.sleep(3)
    level = speaker_level()
    tone.stop()
    assert level > 5000, f"audio did not come back after reopening ({level:.0f})"
    print("  OK")

    print("[live] quitting hands the default output back...")
    app.send_signal(signal.SIGTERM)
    assert app.wait(timeout=20) == 0, app.returncode
    check_restored()
    print("  OK")

    print("[live] a killed app leaves no streams behind, and the next run recovers...")
    app = start_app()
    app.kill()
    app.wait()
    wait_for("our streams to end",
             lambda: not our_streams("sink-inputs") and not our_streams("source-outputs"))
    app = start_app()
    app.send_signal(signal.SIGTERM)
    assert app.wait(timeout=20) == 0, app.returncode
    check_restored()
    print("  OK")


modules = []
try:
    for sink in ("fake_other", "fake_speakers"):
        modules.append(pactl("load-module", "module-null-sink", f"sink_name={sink}",
                             f"sink_properties=device.description={sink}"))
    pactl("set-default-sink", "fake_speakers")
    pactl("set-sink-volume", "fake_speakers", "100%")
    run_tests()
    print("\nall live Linux tests passed")
except BaseException:
    print("\n----- app log -----")
    if os.path.exists(LOG):
        print(open(LOG, errors="replace").read()[-8000:])
    print("----- server -----")
    for what in (("info",), ("list", "short", "sinks"), ("list", "short", "sources"),
                 ("list", "sink-inputs"), ("list", "source-outputs")):
        try:
            print(pactl(*what))
        except linux_audio.PulseError as e:
            print(e)
    raise
finally:
    subprocess.run(["pkill", "-KILL", "-f", os.path.join(HERE, "main.py")])
    for module in modules:
        try:
            pactl("unload-module", module)
        except linux_audio.PulseError:
            pass
