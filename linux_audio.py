"""Debian/Ubuntu audio through the sound server (PulseAudio, or PipeWire's
pipewire-pulse), using its own command-line tools: pactl, parec and pacat
(the pulseaudio-utils package).

PortAudio, which the Windows and macOS builds go through, only speaks ALSA
on current Debian/Ubuntu, so it can't see the server's monitor sources --
the thing that carries "what is playing right now". The command-line tools
work the same against both servers and need no Python binding.

The design matches the other platforms: PC2Sonos adds a virtual output
(a null sink named "PC2Sonos", standing in for VB-CABLE / BlackHole), makes
it the default so apps play into it, captures its monitor, and plays the
delayed copy to the real output. No root, and nothing is written to the
system's sound configuration: the virtual output disappears on quit (or at
the latest when the sound server restarts).

Everything that manages devices fails soft and returns a status string.
"""

import os
import re
import subprocess
import sys
import threading
import time

SINK_NAME = "PC2Sonos"
MONITOR_NAME = SINK_NAME + ".monitor"
CLIENT_NAME = "PC2Sonos"  # application.name of our own streams

# PyAudio's constants, as audio_backend.py re-exports them
paInt16 = 8
paFloat32 = 1
paWASAPI = 13


class PulseError(RuntimeError):
    pass


def _pactl(*args, timeout=10):
    env = dict(os.environ, LC_ALL="C", LANG="C")  # the listings are parsed
    try:
        r = subprocess.run(["pactl", *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, env=env)
    except FileNotFoundError:
        raise PulseError("pactl not found -- install the pulseaudio-utils package")
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PulseError(f"pactl {args[0]} failed: {e}")
    if r.returncode != 0:
        raise PulseError(f"pactl {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout or ""


# --- reading the server's state ----------------------------------------------

def _blocks(text, header):
    """[(number, [lines])] for each "<header> #N" block of a pactl listing."""
    out = []
    current = None
    for line in text.splitlines():
        m = re.match(rf"^{header} #(\d+)", line)
        if m:
            current = (int(m.group(1)), [])
            out.append(current)
        elif current is not None:
            current[1].append(line)
    return out


def _field(lines, key):
    prefix = f"\t{key}: "
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return ""


def _prop(lines, key):
    for line in lines:
        m = re.match(rf'^\s+{re.escape(key)} = "(.*)"$', line)
        if m:
            return m.group(1)
    return ""


def parse_devices(text, header):
    """Parse `pactl list sinks` / `pactl list sources` (header "Sink" or
    "Source")."""
    devices = []
    for number, lines in _blocks(text, header):
        name = _field(lines, "Name")
        if not name:
            continue
        spec = _field(lines, "Sample Specification")  # "s16le 2ch 48000Hz"
        channels = re.search(r"(\d+)ch", spec)
        rate = re.search(r"(\d+)Hz", spec)
        monitor = header == "Source" and _field(lines, "Monitor of Sink") not in ("", "n/a")
        monitor = monitor or (header == "Source" and name.endswith(".monitor"))
        virtual = (monitor or name in (SINK_NAME, "auto_null")
                   or _prop(lines, "device.class") in ("abstract", "filter", "monitor")
                   or _prop(lines, "factory.name") == "support.null-audio-sink"
                   or _prop(lines, "node.virtual") == "true")
        devices.append({
            "number": number,
            "name": name,
            "description": _field(lines, "Description") or name,
            "channels": int(channels.group(1)) if channels else 2,
            "rate": int(rate.group(1)) if rate else 48000,
            "virtual": virtual,
        })
    return devices


def list_sinks():
    return parse_devices(_pactl("list", "sinks"), "Sink")


def list_sources():
    return parse_devices(_pactl("list", "sources"), "Source")


def _short_names(kind):
    """{number: name} from `pactl list short sinks|sources`."""
    out = {}
    for line in _pactl("list", "short", kind).splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit():
            out[int(parts[0])] = parts[1]
    return out


def _info(key):
    for line in _pactl("info").splitlines():
        if line.startswith(key + ": "):
            return line[len(key) + 2:].strip()
    return ""


def server_name():
    try:
        return _info("Server Name") or "unknown"
    except PulseError as e:
        return f"not reachable ({e})"


def default_sink():
    name = _info("Default Sink")
    return "" if name.startswith("@") else name


def default_source():
    name = _info("Default Source")
    return "" if name.startswith("@") else name


def current_default_output():
    """(node name, description) of the default output, or ('', '')."""
    try:
        name = default_sink()
        for sink in list_sinks():
            if sink["name"] == name:
                return name, sink["description"]
        return name, name
    except PulseError:
        return "", ""


def sink_exists(name=SINK_NAME):
    return name in _short_names("sinks").values()


def _streams(kind):
    """The server's playback ("sink-inputs") or capture ("source-outputs")
    streams: [{number, device, pid, app}] where device is the sink/source
    number it is connected to."""
    header, field = (("Sink Input", "Sink") if kind == "sink-inputs" else ("Source Output", "Source"))
    out = []
    for number, lines in _blocks(_pactl("list", kind), header):
        device = _field(lines, field)
        pid = _prop(lines, "application.process.id")
        out.append({
            "number": number,
            "device": int(device) if device.isdigit() else None,
            "pid": int(pid) if pid.isdigit() else None,
            "app": _prop(lines, "application.name"),
        })
    return out


def stream_location(kind, pid):
    """Name of the sink (kind "sink-inputs") or source ("source-outputs")
    that process `pid`'s stream is connected to: "" if the server has the
    stream but hasn't connected it to anything, None if it has no stream."""
    for stream in _streams(kind):
        if stream["pid"] == pid:
            devices = _short_names("sinks" if kind == "sink-inputs" else "sources")
            return devices.get(stream["device"], "")
    return None


# --- the virtual output --------------------------------------------------------

def ensure_virtual_sink():
    """Create the "PC2Sonos" virtual output if it isn't there. Returns True
    if it was created now."""
    if sink_exists():
        return False
    _pactl("load-module", "module-null-sink", f"sink_name={SINK_NAME}",
           f"sink_properties=device.description={SINK_NAME}")
    # the server remembers volumes per device name; a turned-down or muted
    # virtual output would silently turn down everything that is captured
    for args in (("set-sink-volume", SINK_NAME, "100%"), ("set-sink-mute", SINK_NAME, "0")):
        try:
            _pactl(*args)
        except PulseError as e:
            print(f"[audio] {e}")
    return True


def _remove_virtual_sink():
    for line in _pactl("list", "short", "modules").splitlines():
        parts = line.split("\t")
        if (len(parts) >= 3 and parts[1] == "module-null-sink"
                and f"sink_name={SINK_NAME}" in parts[2].split()):
            _pactl("unload-module", parts[0])


def _move_app_streams(from_sink, to_sink):
    """Move the apps' playback streams (never our own) between two outputs.
    PipeWire does this itself when the default changes; PulseAudio may not."""
    sinks = _short_names("sinks")
    for stream in _streams("sink-inputs"):
        # no application name = a server module (loopback, combine...),
        # which must stay where it is or it can feed back on itself
        if not stream["app"] or stream["app"] == CLIENT_NAME:
            continue
        if sinks.get(stream["device"]) == from_sink:
            try:
                _pactl("move-sink-input", str(stream["number"]), to_sink)
            except PulseError:
                pass  # some streams refuse to be moved; leave them


def activate(config, save, manage=None):
    """Make sure the virtual output exists and, unless the person turned it
    off, is the default -- remembering the previous default so quitting can
    put it back. Returns a status line."""
    try:
        created = ensure_virtual_sink()
        prefix = "created the PC2Sonos virtual output; " if created else ""
        if manage is None:
            manage = config.get("manage_default_output", True)
        if not manage:
            return prefix + "leaving the default output alone (turned off in the dashboard)"
        previous = default_sink()
        if previous == SINK_NAME:
            return prefix + "default output already OK (PC2Sonos)"
        if previous and previous != "auto_null":
            config["previous_default_output"] = previous
            save(config)
        _pactl("set-default-sink", SINK_NAME)
        if previous:
            _move_app_streams(previous, SINK_NAME)
        return prefix + f"default output switched to PC2Sonos (was '{previous or 'unknown'}')"
    except PulseError as e:
        return f"couldn't set up the PC2Sonos output: {e}"


def deactivate(config):
    """Hand the default output back and remove the virtual output. Returns
    a status line."""
    try:
        if not sink_exists():
            return "no PC2Sonos output to remove"
        sinks = list_sinks()
        names = [s["name"] for s in sinks]
        target = config.get("previous_default_output", "")
        if target == SINK_NAME or target not in names:
            target = next((s["name"] for s in sinks if not s["virtual"]),
                          next((n for n in names if n != SINK_NAME), ""))
        status = "removed the PC2Sonos output"
        if target:
            if default_sink() == SINK_NAME:  # not if the person changed it since
                _pactl("set-default-sink", target)
                status = f"default output restored to '{target}'; " + status
            _move_app_streams(SINK_NAME, target)
        _remove_virtual_sink()
        return status
    except PulseError as e:
        return f"restore failed: {e}"


# --- PyAudio-shaped backend ----------------------------------------------------

_GUARD_INTERVAL_S = 1.0
_SNAPSHOT_TTL_S = 1.0


class _Stream:
    """One parec (capture) or pacat (playback) process with PyAudio's
    read/write/stop/close surface.

    A guard thread checks where the server has the stream connected: when a
    device goes away, the server moves its streams to the default one. For
    playback that default is our own virtual output (an endless echo), and
    for capture it can be a microphone (the room, sent to the speakers). In
    both cases the process is stopped instead, and the engine reopens on the
    right device.

    It also stops a stream the server never connected: PipeWire can leave
    one that way when it is opened just as its device appears, and with
    nothing to reconnect it a capture then waits for audio forever."""

    def __init__(self, argv, device, capture, frame_bytes):
        self._capture = capture
        self._device = device
        self._frame_bytes = frame_bytes
        self._closed = threading.Event()
        self._unconnected = 0  # checks in a row
        try:
            self._proc = subprocess.Popen(
                argv, bufsize=0,
                stdin=subprocess.DEVNULL if capture else subprocess.PIPE,
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL)
        except FileNotFoundError:
            raise IOError(f"{argv[0]} not found -- install the pulseaudio-utils package")
        if not capture:
            # a full 64KB pipe would be a third of a second of extra delay
            try:
                import fcntl
                fcntl.fcntl(self._proc.stdin.fileno(), 1031, 4096)  # F_SETPIPE_SZ
            except (ImportError, OSError, ValueError):
                pass
        threading.Thread(target=self._guard, daemon=True).start()

    def _moved(self):
        """Why the stream must stop, or None."""
        kind = "source-outputs" if self._capture else "sink-inputs"
        devices = _short_names("sources" if self._capture else "sinks").values()
        if self._device not in devices:
            return f"'{self._device}' is gone"
        now = stream_location(kind, self._proc.pid)
        if now == "":
            # twice in a row: a stream is briefly unconnected while it starts
            self._unconnected += 1
            if self._unconnected < 2:
                return None
            return f"the sound server never connected the stream to '{self._device}'"
        self._unconnected = 0
        if now is None or now == self._device:
            return None
        if self._capture or now == SINK_NAME:
            return f"the sound server moved the stream from '{self._device}' to '{now}'"
        return None  # the person moved playback to another real output

    def _guard(self):
        while not self._closed.wait(_GUARD_INTERVAL_S):
            if self._proc.poll() is not None:
                return
            try:
                why = self._moved()
            except PulseError:
                continue
            if why:
                print(f"[audio] {why}; reopening")
                self._proc.kill()
                return

    def read(self, frames, exception_on_overflow=True):
        wanted = frames * self._frame_bytes
        data = bytearray()
        while len(data) < wanted:
            chunk = self._proc.stdout.read(wanted - len(data))
            if not chunk:
                raise IOError(f"capture from '{self._device}' stopped")
            data.extend(chunk)
        return bytes(data)

    def write(self, data):
        view = memoryview(data)
        while view:
            written = self._proc.stdin.write(view)
            view = view[written or 0:]

    def stop_stream(self):
        self._closed.set()
        if self._proc.poll() is None:
            self._proc.terminate()

    def close(self):
        self.stop_stream()
        try:
            self._proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=2)
        for pipe in (self._proc.stdin, self._proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


class PyAudio:
    """Just enough of pyaudio.PyAudio over the sound server. Sinks are output
    devices and sources are input devices; a device keeps its index for the
    life of the process, and one that has gone away reports no channels."""

    def __init__(self):
        self._lock = threading.RLock()
        self._slots = []      # [("sink"|"source", node name)]
        self._present = {}    # slot key -> parsed device
        self._names = {}      # slot key -> display name
        self._stamp = None

    def _refresh(self, force=False):
        with self._lock:
            now = time.monotonic()
            if not force and self._stamp is not None and now - self._stamp < _SNAPSHOT_TTL_S:
                return
            self._stamp = now
            try:
                listed = ([("sink", d) for d in list_sinks()]
                          + [("source", d) for d in list_sources()])
            except PulseError as e:
                if self._present:
                    print(f"[audio] sound server not reachable: {e}")
                self._present = {}
                return
            present = {}
            for kind, device in listed:
                key = (kind, device["name"])
                present[key] = device
                if key not in self._names:
                    self._slots.append(key)
                    label = device["description"]
                    if any(k[0] == kind and v == label for k, v in self._names.items()):
                        label = f"{label} [{device['name']}]"  # two identical sound cards
                    self._names[key] = label
            self._present = present

    def get_device_count(self):
        self._refresh()
        return len(self._slots)

    def get_device_info_by_index(self, index):
        with self._lock:
            self._refresh()
            key = self._slots[index]
            device = self._present.get(key)
            channels = device["channels"] if device else 0
            return {
                "index": index,
                "name": self._names[key],
                "nodeName": key[1],
                "maxInputChannels": channels if key[0] == "source" else 0,
                "maxOutputChannels": channels if key[0] == "sink" else 0,
                "defaultSampleRate": float(device["rate"] if device else 48000),
                "hostApi": 0,
                "isVirtualDevice": bool(device and device["virtual"]),
            }

    def _index_of(self, kind, name):
        self._refresh()
        key = (kind, name)
        return self._slots.index(key) if key in self._present else None

    def preferred_output_index(self):
        """Which output "auto-pick" should mean: the one that was the default
        before PC2Sonos took over, i.e. what the person was listening to."""
        try:
            name = default_sink()
        except PulseError:
            return None
        if name == SINK_NAME:
            from config import config
            name = config.get("previous_default_output", "")
        if name in ("", SINK_NAME, "auto_null"):
            return None
        return self._index_of("sink", name)

    def get_default_input_device_info(self):
        """The default microphone, for Party Mode."""
        self._refresh(force=True)
        try:
            preferred = default_source()
        except PulseError:
            preferred = ""
        real = [k[1] for k, d in self._present.items() if k[0] == "source" and not d["virtual"]]
        if not real:
            raise IOError("no microphone found")
        name = preferred if preferred in real else real[0]
        return self.get_device_info_by_index(self._index_of("source", name))

    def get_host_api_info_by_type(self, host_type):
        raise ValueError(f"host API type {host_type} not available on this platform")

    def get_host_api_info_by_index(self, index):
        return {"index": index, "name": "PulseAudio"}

    def open(self, format=paInt16, channels=2, rate=44100, input=False, output=False,
             input_device_index=None, output_device_index=None, frames_per_buffer=1024):
        if format not in (paInt16, paFloat32):
            raise ValueError("only 16-bit and float PCM are supported")
        if input == output:
            raise ValueError("open() needs input=True or output=True")
        index = input_device_index if input else output_device_index
        with self._lock:
            self._refresh(force=True)
            key = self._slots[index]
            if key not in self._present or key[0] != ("source" if input else "sink"):
                raise IOError(f"audio device '{key[1]}' is not available")
        sample = "s16le" if format == paInt16 else "float32le"
        argv = ["parec" if input else "pacat", f"--device={key[1]}", f"--format={sample}",
                f"--rate={rate}", f"--channels={channels}",
                f"--latency-msec={30 if input else 60}",
                f"--client-name={CLIENT_NAME}",
                f"--stream-name={'capture' if input else 'delayed playback'}",
                # PipeWire: don't move this stream to another device (the guard
                # thread covers PulseAudio, which has no such switch)
                "--property=node.dont-reconnect=true"]
        frame_bytes = channels * (2 if format == paInt16 else 4)
        return _Stream(argv, key[1], bool(input), frame_bytes)

    def terminate(self):
        pass


if __name__ == "__main__":  # used by uninstall_linux.sh
    if sys.argv[1:] == ["restore"]:
        from config import config
        print(deactivate(config))
