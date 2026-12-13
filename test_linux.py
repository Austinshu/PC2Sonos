"""
Tests for the Linux layer (linux_audio.py and what hangs off it) that need
no sound server: pactl, parec and pacat are replaced by a small fake one.
They run on any OS. test_linux_live.py is the counterpart that uses a real
PulseAudio/PipeWire server.

Run:  python test_linux.py
"""

import os
import sys
import tempfile
import time

# isolated data dir so this never touches a real install
_home = tempfile.mkdtemp(prefix="pc2sonos-test-")
os.environ["XDG_CONFIG_HOME"] = _home
os.environ["ProgramData"] = _home

# third-party modules load under the real platform; ours then see Linux
import flask  # noqa: E402,F401
import numpy  # noqa: E402,F401
import requests  # noqa: E402,F401
import soco  # noqa: E402,F401
import soundfile  # noqa: E402,F401
import subprocess  # noqa: E402

sys.platform = "linux"
sys.modules["pyaudiowpatch"] = None  # force the ImportError

import linux_audio  # noqa: E402


class FakeServer:
    """Enough of a sound server for pactl's commands."""

    def __init__(self):
        self.sinks = []    # dicts: number, name, desc, props
        self.sources = []
        self.modules = {}  # number -> (module, args)
        self.inputs = []   # playback streams: number, device, pid, app
        self.outputs = []  # capture streams
        self.default_sink = ""
        self.default_source = ""
        self._next = 100
        self.add_sink("alsa_output.pci.analog-stereo", "Built-in Audio Analog Stereo")
        self.add_source("alsa_input.pci.analog-stereo", "Built-in Microphone")
        self.default_sink = "alsa_output.pci.analog-stereo"
        self.default_source = "alsa_input.pci.analog-stereo"

    def number(self):
        self._next += 1
        return self._next

    def add_sink(self, name, desc, props=None, channels=2):
        self.sinks.append({"number": self.number(), "name": name, "desc": desc,
                           "props": props or {}, "channels": channels, "monitor_of": None})
        self.sources.append({"number": self.number(), "name": name + ".monitor",
                             "desc": "Monitor of " + desc, "props": {"device.class": "monitor"},
                             "channels": channels, "monitor_of": name})

    def add_source(self, name, desc, channels=2):
        self.sources.append({"number": self.number(), "name": name, "desc": desc, "props": {},
                             "channels": channels, "monitor_of": None})

    def remove_sink(self, name):
        self.sinks = [s for s in self.sinks if s["name"] != name]
        self.sources = [s for s in self.sources if s["monitor_of"] != name]

    def find(self, devices, name):
        return next(d for d in devices if d["name"] == name)

    def _list(self, header, devices):
        out = []
        for d in devices:
            out += [f"{header} #{d['number']}", "\tState: IDLE", f"\tName: {d['name']}",
                    f"\tDescription: {d['desc']}",
                    f"\tSample Specification: s16le {d['channels']}ch 48000Hz"]
            if header == "Source":
                out.append(f"\tMonitor of Sink: {d['monitor_of'] or 'n/a'}")
            out.append("\tProperties:")
            out += [f'\t\t{k} = "{v}"' for k, v in d["props"].items()]
            out.append("")
        return "\n".join(out)

    def _streams(self, header, field, streams):
        out = []
        for s in streams:
            out += [f"{header} #{s['number']}", f"\t{field}: {s['device']}", "\tProperties:"]
            if s["app"]:
                out.append(f'\t\tapplication.name = "{s["app"]}"')
            out.append(f'\t\tapplication.process.id = "{s["pid"]}"')
            out.append("")
        return "\n".join(out)

    def pactl(self, *args, timeout=10):
        cmd = args[0]
        if cmd == "info":
            return (f"Server Name: fake\nDefault Sink: {self.default_sink}\n"
                    f"Default Source: {self.default_source}\n")
        if args[:2] == ("list", "short"):
            if args[2] == "modules":
                return "".join(f"{n}\t{m}\t{a}\t\n" for n, (m, a) in self.modules.items())
            devices = self.sinks if args[2] == "sinks" else self.sources
            return "".join(f"{d['number']}\t{d['name']}\tfake\ts16le 2ch 48000Hz\tIDLE\n" for d in devices)
        if cmd == "list":
            if args[1] == "sinks":
                return self._list("Sink", self.sinks)
            if args[1] == "sources":
                return self._list("Source", self.sources)
            if args[1] == "sink-inputs":
                return self._streams("Sink Input", "Sink", self.inputs)
            return self._streams("Source Output", "Source", self.outputs)
        if cmd == "load-module":
            opts = dict(a.split("=", 1) for a in args[2:])
            number = self.number()
            self.modules[number] = (args[1], " ".join(args[2:]))
            self.add_sink(opts["sink_name"], opts["sink_name"],
                          {"device.class": "abstract", "factory.name": "support.null-audio-sink"})
            return f"{number}\n"
        if cmd == "unload-module":
            _, argline = self.modules.pop(int(args[1]))
            self.remove_sink(dict(a.split("=", 1) for a in argline.split())["sink_name"])
            return ""
        if cmd == "set-default-sink":
            self.find(self.sinks, args[1])
            self.default_sink = args[1]
            return ""
        if cmd == "move-sink-input":
            stream = next(s for s in self.inputs if s["number"] == int(args[1]))
            stream["device"] = self.find(self.sinks, args[2])["number"]
            return ""
        if cmd in ("set-sink-volume", "set-sink-mute"):
            return ""
        raise linux_audio.PulseError(f"unknown command {args}")


def fresh():
    server = FakeServer()
    linux_audio._pactl = server.pactl
    return server


HW = "alsa_output.pci.analog-stereo"

print("[test] parsing flags the virtual devices...")
srv = fresh()
srv.add_sink("easyeffects_sink", "Easy Effects Sink", {"factory.name": "support.null-audio-sink"})
sinks = {s["name"]: s for s in linux_audio.list_sinks()}
assert not sinks[HW]["virtual"] and sinks["easyeffects_sink"]["virtual"]
assert sinks[HW]["rate"] == 48000 and sinks[HW]["channels"] == 2
sources = {s["name"]: s for s in linux_audio.list_sources()}
assert sources[HW + ".monitor"]["virtual"] and not sources["alsa_input.pci.analog-stereo"]["virtual"]
print("  OK")

print("[test] activate / deactivate hand the default output over and back...")
srv = fresh()
hw_number = srv.find(srv.sinks, HW)["number"]
srv.inputs = [{"number": 1, "device": hw_number, "pid": 11, "app": "Firefox"},
              {"number": 2, "device": hw_number, "pid": 12, "app": "PC2Sonos"},
              {"number": 3, "device": hw_number, "pid": 13, "app": ""}]  # a loopback module
cfg, saved = {"manage_default_output": True}, []
status = linux_audio.activate(cfg, saved.append)
assert srv.default_sink == "PC2Sonos" and cfg["previous_default_output"] == HW and saved, status
ours = srv.find(srv.sinks, "PC2Sonos")["number"]
assert [s["device"] for s in srv.inputs] == [ours, hw_number, hw_number], \
    "only the apps move: never our own playback or a server module"
linux_audio.activate(cfg, saved.append)  # again (a restart after a crash)
assert len(srv.modules) == 1 and cfg["previous_default_output"] == HW
status = linux_audio.deactivate(cfg)
assert srv.default_sink == HW and not srv.modules and srv.inputs[0]["device"] == hw_number, status
assert linux_audio.deactivate(cfg) == "no PC2Sonos output to remove"

srv = fresh()
cfg = {"manage_default_output": False}
linux_audio.activate(cfg, saved.append)
assert srv.default_sink == HW and srv.modules, "unmanaged: the output exists, the default is untouched"
linux_audio.activate(cfg, saved.append, manage=True)  # the dashboard's Revert button
assert srv.default_sink == "PC2Sonos"

srv.add_sink("usb", "USB Headset")
srv.default_sink = "usb"  # the person switched output themselves
linux_audio.deactivate(cfg)
assert srv.default_sink == "usb", "quitting must not override a default chosen since"

srv = fresh()
cfg = {"previous_default_output": "unplugged_since"}
linux_audio.ensure_virtual_sink()
srv.default_sink = "PC2Sonos"
linux_audio.deactivate(cfg)
assert srv.default_sink == HW, "the old output is gone: fall back to a real one"
print("  OK")

print("[test] no sound server: everything fails soft...")


def _down(*args, timeout=10):
    raise linux_audio.PulseError("pactl not found -- install the pulseaudio-utils package")


linux_audio._pactl = _down
assert "couldn't set up" in linux_audio.activate({}, saved.append)
assert "restore failed" in linux_audio.deactivate({})
assert linux_audio.current_default_output() == ("", "")
pa = linux_audio.PyAudio()
assert pa.get_device_count() == 0 and pa.preferred_output_index() is None
print("  OK")

print("[test] the PyAudio surface: stable indexes, vanished and duplicate devices...")
srv = fresh()
linux_audio._SNAPSHOT_TTL_S = 0
srv.add_sink("usb1", "USB Audio")
srv.add_sink("usb2", "USB Audio")
pa = linux_audio.PyAudio()


def devices():
    return [pa.get_device_info_by_index(i) for i in range(pa.get_device_count())]


outs = {d["name"]: d for d in devices() if d["maxOutputChannels"]}
assert set(outs) == {"Built-in Audio Analog Stereo", "USB Audio", "USB Audio [usb2]"}, outs
usb2 = outs["USB Audio [usb2]"]["index"]
srv.remove_sink("usb1")
assert pa.get_device_info_by_index(usb2)["nodeName"] == "usb2", "an index keeps meaning the same device"
assert sum(1 for d in devices() if d["maxOutputChannels"]) == 2
assert pa.get_default_input_device_info()["name"] == "Built-in Microphone"
srv.default_source = HW + ".monitor"
assert pa.get_default_input_device_info()["name"] == "Built-in Microphone", "Party Mode never gets a monitor"
assert pa.preferred_output_index() == outs["Built-in Audio Analog Stereo"]["index"]
srv.default_sink = "usb2"
assert pa.preferred_output_index() == usb2
print("  OK")

print("[test] parec / pacat streams...")


class _Pipe:
    def __init__(self, proc):
        self.proc = proc
        self.written = bytearray()

    def read(self, n):
        if self.proc.returncode is not None:
            return b""
        return b"\x01" * min(n, 1000)  # pipes return short reads

    def write(self, data):
        if self.proc.returncode is not None:
            raise BrokenPipeError()
        self.written += bytes(data[:700])  # and short writes
        return min(len(data), 700)

    def fileno(self):
        return -1

    def close(self):
        pass


class FakePopen:
    made = []

    def __init__(self, argv, **kw):
        self.argv, self.returncode, self.pid = argv, None, 500 + len(FakePopen.made)
        self.stdin, self.stdout = _Pipe(self), _Pipe(self)
        FakePopen.made.append(self)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    kill = terminate

    def wait(self, timeout=None):
        return self.returncode


_real_popen = subprocess.Popen
linux_audio.subprocess.Popen = FakePopen
linux_audio._GUARD_INTERVAL_S = 0.02


def _wait_for(cond):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


srv = fresh()
linux_audio.ensure_virtual_sink()
pa = linux_audio.PyAudio()


def index_of(node, kind):
    key = "maxInputChannels" if kind == "input" else "maxOutputChannels"
    for i in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(i)
        if info["nodeName"] == node and info[key]:
            return i
    raise AssertionError(node)


def open_capture():
    stream = pa.open(format=linux_audio.paInt16, channels=2, rate=48000, input=True,
                     input_device_index=index_of("PC2Sonos.monitor", "input"))
    srv.outputs = [{"number": 1, "device": srv.find(srv.sources, "PC2Sonos.monitor")["number"],
                    "pid": FakePopen.made[-1].pid, "app": "PC2Sonos"}]
    return stream, FakePopen.made[-1]


def open_playback():
    stream = pa.open(format=linux_audio.paFloat32, channels=2, rate=48000, output=True,
                     output_device_index=index_of(HW, "output"))
    srv.inputs = [{"number": 2, "device": srv.find(srv.sinks, HW)["number"],
                   "pid": FakePopen.made[-1].pid, "app": "PC2Sonos"}]
    return stream, FakePopen.made[-1]


s, proc = open_capture()
assert proc.argv[0] == "parec" and "--device=PC2Sonos.monitor" in proc.argv and "--format=s16le" in proc.argv
assert len(s.read(1024, exception_on_overflow=False)) == 4096
time.sleep(0.1)
assert proc.returncode is None, "on the right device: left alone"
srv.outputs[0]["device"] = srv.find(srv.sources, "alsa_input.pci.analog-stereo")["number"]
assert _wait_for(lambda: proc.returncode is not None), "moved to a microphone: stopped"
try:
    s.read(1024)
    raise AssertionError("a stopped capture must raise")
except IOError:
    pass
s.stop_stream()
s.close()

s, proc = open_capture()
srv.outputs[0]["device"] = 4294967295  # PipeWire: opened, never connected
assert _wait_for(lambda: proc.returncode is not None), "an unconnected capture: stopped, to be reopened"
s.close()

o, proc = open_playback()
assert proc.argv[0] == "pacat" and f"--device={HW}" in proc.argv and "--format=float32le" in proc.argv
o.write(b"\x02" * 8192)
assert len(proc.stdin.written) == 8192, "short writes are completed"
srv.add_sink("usb", "USB Headset")
srv.inputs[0]["device"] = srv.find(srv.sinks, "usb")["number"]
time.sleep(0.1)
assert proc.returncode is None, "moved to another real speaker by the person: respected"
srv.inputs[0]["device"] = srv.find(srv.sinks, "PC2Sonos")["number"]
assert _wait_for(lambda: proc.returncode is not None), "moved onto our own output (an echo loop): stopped"
o.close()

o, proc = open_playback()
srv.remove_sink(HW)
assert _wait_for(lambda: proc.returncode is not None), "speaker unplugged: stopped"
o.close()
linux_audio.subprocess.Popen = _real_popen
print("  OK")

print("[test] engine and dashboard on the Linux backend...")
srv = fresh()
linux_audio.ensure_virtual_sink()
srv.default_sink = "PC2Sonos"
import audio_backend  # noqa: E402
assert audio_backend.BACKEND == "pulse", audio_backend.BACKEND
from config import APP_DIR, DEFAULT_CONFIG, config  # noqa: E402
assert str(APP_DIR).startswith(_home) and DEFAULT_CONFIG["capture_device_substr"] == "PC2Sonos"
config["previous_default_output"] = HW
import audio_engine  # noqa: E402
idx, info = audio_engine.find_device_index("PC2Sonos", want_input=True)
assert info["nodeName"] == "PC2Sonos.monitor", info
idx, info = audio_engine.auto_pick_render_device()
assert info["nodeName"] == HW, "auto-pick = the output in use before PC2Sonos"
shown = [d["name"] for d in audio_engine.list_output_devices() if not d["likely_virtual"]]
assert shown == ["Built-in Audio Analog Stereo"], shown
assert [d["name"] for d in audio_engine.list_input_devices()] == ["Built-in Microphone"]

import webapp  # noqa: E402
webapp.app.testing = True
client = webapp.app.test_client()
page = client.get("/").data.decode("utf-8")
for windows, _ in webapp._LINUX_WORDING:
    assert windows == "</head>" or windows in webapp.DASHBOARD_HTML, \
        f"a dashboard text changed; update _LINUX_WORDING: {windows[:60]}"
assert "Sound output" in page and "Windows sound output" not in page
assert "Windows is currently playing to" not in page and 'id="appSourceBlock"' in page
assert "VB-CABLE" not in page.split("Uses the PulseAudio")[-1]
body = client.get("/api/default_output").get_json()
assert body["is_cable"] and body["current"] == "PC2Sonos", body
body = client.get("/api/platform_status").get_json()
assert body["platform"] == "linux" and body["capture_device_present"], body

import diagnostics  # noqa: E402
snap = diagnostics.system_snapshot()
assert "Sound server: fake" in snap and "PC2Sonos virtual output: present" in snap, snap
assert "Windows network profile" not in snap and "VB-CABLE" not in snap, snap

import updater  # noqa: E402
assert not updater._ASSET_NAME.endswith(".exe"), "Linux must not be offered the Windows installer"
print("  OK")

print("\nall Linux-layer tests passed")
