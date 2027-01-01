"""
Audio capture / delay / render engine.

Pipeline:
  Windows apps -> "CABLE Input" (virtual device, becomes your Windows
  default output) -> we capture what's playing into it via WASAPI
  loopback (or, if loopback can't be used, from "CABLE Output", the
  matching virtual recording device -- see _capture_loop_system for why
  loopback is preferred) -> fan out to:
      (a) a delayed render thread that writes to your REAL speakers,
          held back by config['local_delay_ms'] so it lines up with
      (b) one HTTP stream per enabled Sonos speaker (undelayed on our
          end -- Sonos adds its own delay on the receiving side).

We never write anything to your real speakers except through this
delayed path, so there is exactly one "instant" copy (Sonos, delayed by
Sonos itself) and one deliberately-delayed copy (your PC speakers) --
tune local_delay_ms until they land together.
"""

import audioop
import collections
import math
import os
import queue
import re
import socket
import sys
import threading
import time

import numpy as np
import audio_backend as pyaudio  # pyaudiowpatch on Windows, linux_audio on Linux

from config import config, effective_delay_ms

CHUNK = 1024  # frames per buffer

_pa = pyaudio.PyAudio()


class Broadcaster:
    """Fans out raw PCM chunks to any number of subscribers without
    letting a slow subscriber stall audio capture."""

    def __init__(self):
        self._subs = {}
        self._next_id = 0
        self._lock = threading.Lock()
        # 0-100 meter reading of the last published chunk, for the
        # dashboard's live level indicator. Computed here rather than in
        # each capture loop so every capture mode (whole-system, per-app)
        # gets it for free from the one point they all already funnel
        # through -- no lock needed, a single float assignment is atomic
        # under the GIL and this is a best-effort UI reading, not
        # something anything downstream depends on being exact.
        self.level_pct = 0.0
        # monotonic time the audio went silent, None while there is sound
        # -- lets the Sonos watchdog do its routine reconnect in a gap
        # nobody can hear (see sonos_ctl.RESYNC_QUIET_SECONDS)
        self._quiet_since = None
        self._last_publish = time.monotonic()
        # sound of our own (the welcome chime, the setup test sound) waiting
        # to be mixed over whatever is being captured -- see play_over()
        self._overlay = bytearray()
        self._overlay_lock = threading.Lock()
        # the last couple of seconds published, for giving a speaker that
        # just connected a reserve of audio to start with -- see recent()
        self._recent = collections.deque(maxlen=128)

    def recent(self, seconds, bytes_per_second):
        """The most recent `seconds` of audio, oldest first, as one bytes
        object (less if that much hasn't been published yet)."""
        want = int(seconds * bytes_per_second)
        if want <= 0:
            return b""
        chunks, have = [], 0
        for chunk in reversed(list(self._recent)):
            chunks.append(chunk)
            have += len(chunk)
            if have >= want:
                break
        data = b"".join(reversed(chunks))
        return data[len(data) - want:] if len(data) > want else data

    def play_over(self, pcm):
        """Mixes 16-bit PCM in the current capture format over the audio
        from here on, so it comes out of Sonos and the PC speakers along
        with (not instead of) whatever is playing."""
        with self._overlay_lock:
            self._overlay += pcm

    def _mix_overlay(self, chunk):
        with self._overlay_lock:
            part = bytes(self._overlay[:len(chunk)])
            del self._overlay[:len(chunk)]
        if len(part) < len(chunk):
            part += b"\x00" * (len(chunk) - len(part))
        try:
            return audioop.add(chunk, part, 2)
        except Exception:
            return chunk

    def quiet_for(self):
        """Seconds the audio has been silent for; 0 while there is sound.
        Nothing being captured at all counts as silence too."""
        now = time.monotonic()
        since = self._quiet_since
        if since is None:
            idle = now - self._last_publish
            return idle if idle > 0.5 else 0.0
        return now - since

    def subscribe(self, maxlen=200):
        q = queue.Queue(maxsize=maxlen)
        with self._lock:
            sid = self._next_id
            self._next_id += 1
            self._subs[sid] = q
        return sid, q

    def unsubscribe(self, sid):
        with self._lock:
            self._subs.pop(sid, None)

    def publish(self, chunk):
        if self._overlay:
            chunk = self._mix_overlay(chunk)
        self._recent.append(chunk)
        self._update_level(chunk)
        with self._lock:
            subs = list(self._subs.items())
        for sid, q in subs:
            try:
                q.put_nowait(chunk)
            except queue.Full:
                # subscriber falling behind (e.g. flaky wifi speaker) --
                # drop the oldest sample rather than build up latency
                try:
                    q.get_nowait()
                    q.put_nowait(chunk)
                except Exception:
                    pass

    def _update_level(self, chunk):
        """RMS loudness of this chunk as a 0-100 meter reading. -50dBFS
        (quiet) maps to 0, 0dBFS (full scale) maps to 100 -- audio level
        is perceived logarithmically, so this reads far more like a real
        VU meter than a linear amplitude scale would."""
        try:
            rms = audioop.rms(chunk, 2)  # 2 = 16-bit PCM, the only format used anywhere in this app
        except Exception:
            rms = 0
        if rms <= 0:
            self.level_pct = 0.0
        else:
            dbfs = 20 * math.log10(rms / 32768.0)
            self.level_pct = max(0.0, min(100.0, (dbfs + 50.0) * 2.0))
        self._last_publish = time.monotonic()
        if self.level_pct > 0:
            self._quiet_since = None
        elif self._quiet_since is None:
            self._quiet_since = time.monotonic()


broadcaster = Broadcaster()


def find_device_index(substr, want_input):
    """Look up a device by (substring of) name, as picked from the
    dashboard's dropdown.

    Windows exposes the same physical device once per host API it
    supports (MME, DirectSound, WASAPI, WDM-KS) -- PyAudio enumerates
    all of them under the same name. For output, the dropdown only ever
    shows WASAPI devices (see list_output_devices), so the lookup here
    must stay within WASAPI too, or a name match can silently resolve to
    a different host API's copy of the device (e.g. the legacy MME
    entry, which on some driver stacks opens and writes without error
    but produces no audible output)."""
    substr_l = substr.lower()
    wasapi_info = None
    if not want_input:
        try:
            wasapi_info = _pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        except Exception:
            wasapi_info = None
    for i in range(_pa.get_device_count()):
        info = _pa.get_device_info_by_index(i)
        if wasapi_info and info.get("hostApi") != wasapi_info["index"]:
            continue
        name = info.get("name", "")
        if substr_l in name.lower():
            # pyaudiowpatch lists every playback device's loopback endpoint
            # as an input too. That's find_loopback_device's job -- this
            # lookup is for real recording devices, and opening a loopback
            # one through the blocking recording read would hang whenever
            # nothing is playing to it.
            if want_input and info.get("maxInputChannels", 0) > 0 and not info.get("isLoopbackDevice"):
                return i, info
            if not want_input and info.get("maxOutputChannels", 0) > 0:
                return i, info
    return None, None


def find_loopback_device(substr):
    """The WASAPI loopback endpoint of the playback device whose name
    contains `substr`. pyaudiowpatch lists one of these next to every
    playback device, named "<device> [Loopback]" and flagged
    isLoopbackDevice; there is no such flag on the Linux backend, so
    this simply finds nothing there."""
    substr_l = substr.lower()
    for i in range(_pa.get_device_count()):
        info = _pa.get_device_info_by_index(i)
        if (info.get("isLoopbackDevice") and info.get("maxInputChannels", 0) > 0
                and substr_l in info.get("name", "").lower()):
            return i, info
    return None, None


# Substrings of known VIRTUAL/software output devices that are never what
# a user means by "my speakers" -- these have caused real, confusing bugs
# before (e.g. Steam's virtual mic silently getting picked as the render
# device). Auto-pick skips anything matching these; the dashboard's device
# dropdown lets the user override explicitly regardless of this list.
_VIRTUAL_DEVICE_BLOCKLIST = [
    "cable", "vb-audio", "steam streaming", "voicemeeter", "virtual",
    "voicemod", "nvidia broadcast", "wave link", "loopback",
    # other virtual/software outputs
    "aggregate", "multi-output", "zoomaudio", "microsoft teams audio",
    "pc2sonos",  # Linux: our own virtual output
]


def _looks_virtual(name, info=None):
    # Linux's backend knows from the sound server which devices are virtual
    if info and info.get("isVirtualDevice"):
        return True
    name_l = name.lower()
    return any(bad in name_l for bad in _VIRTUAL_DEVICE_BLOCKLIST)


def list_output_devices():
    """All real WASAPI output devices, for the dashboard's device picker."""
    try:
        wasapi_info = _pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    except Exception:
        wasapi_info = None
    out = []
    for i in range(_pa.get_device_count()):
        info = _pa.get_device_info_by_index(i)
        if wasapi_info and info.get("hostApi") != wasapi_info["index"]:
            continue
        if info.get("maxOutputChannels", 0) <= 0:
            continue
        name = info.get("name", "")
        out.append({"index": i, "name": name, "likely_virtual": _looks_virtual(name, info)})
    return out


def list_input_devices():
    """All real (non-virtual, non-loopback) input-capable devices -- the
    external-input device picker's list. A USB audio interface, mixer, or
    capture card shows up here the same way a real speaker shows up in
    list_output_devices()."""
    try:
        wasapi_info = _pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    except Exception:
        wasapi_info = None
    out = []
    for i in range(_pa.get_device_count()):
        info = _pa.get_device_info_by_index(i)
        if wasapi_info and info.get("hostApi") != wasapi_info["index"]:
            continue
        if info.get("maxInputChannels", 0) <= 0 or info.get("isLoopbackDevice"):
            continue
        name = info.get("name", "")
        if _looks_virtual(name, info):
            continue
        out.append({"index": i, "name": name})
    return out


def auto_pick_render_device():
    """First real (non-virtual) WASAPI output device -- i.e. your
    physical speakers/headphones, not the CABLE virtual device or other
    known virtual/software outputs. Best-effort only -- if this picks
    wrong, use the dashboard's device dropdown to override it."""
    try:
        wasapi_info = _pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    except Exception:
        wasapi_info = None
    # Linux: the output that was the default before PC2Sonos took over
    preferred = getattr(_pa, "preferred_output_index", lambda: None)()
    if preferred is not None:
        return preferred, _pa.get_device_info_by_index(preferred)
    for i in range(_pa.get_device_count()):
        info = _pa.get_device_info_by_index(i)
        if wasapi_info and info.get("hostApi") != wasapi_info["index"]:
            continue
        if info.get("maxOutputChannels", 0) <= 0:
            continue
        if _looks_virtual(info.get("name", ""), info):
            continue
        return i, info
    return None, None


def _source_ip_for(target):
    """The local IP the OS would use as the source address to reach
    `target`. No packet is actually sent -- connect() on a UDP socket
    just does the route lookup."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 80))
        return s.getsockname()[0]
    finally:
        s.close()


def get_lan_ip():
    """This PC's LAN IP -- the address Sonos speakers fetch the stream
    from, so it has to be the one reachable FROM the speakers.

    When the speakers sit on another subnet/VLAN and this PC has more
    than one interface (Wi-Fi + Ethernet, a VPN, Docker, etc.), the
    route to the internet and the route to the speakers can leave from
    different NICs with different IPs. Ask the routing table which
    source IP it would use to reach an actual speaker first, and only
    fall back to the internet-facing IP when we don't know one yet."""
    targets = []
    if config.get("default_speaker_ip"):
        targets.append(config["default_speaker_ip"])
    targets += list(config.get("sonos_seed_ips") or [])
    try:
        from sonos_ctl import speaker_mgr
        targets += speaker_mgr.known_ips()
    except Exception:
        pass
    targets.append("8.8.8.8")
    for target in targets:
        target = str(target).strip()
        if not target:
            continue
        try:
            return _source_ip_for(target)
        except Exception:
            continue
    return "127.0.0.1"


# True while sync_measure needs the PC speakers silent for a few seconds
hush_local = False

_scheduling_status = {"throttling_opt_out": None, "timer_1ms": None, "mmcss_threads": 0}
_scheduling_lock = threading.Lock()


def _harden_audio_scheduling():
    """Windows only: stop Windows treating this as the background app it looks
    like. PC2Sonos has no window, and Windows 11 deprioritises windowless
    background processes -- runs them on slow efficiency cores and coalesces
    their timers -- which is fine for most apps and fatal for one that has to
    finish a chunk of audio every 21ms, forever. On a real PC it made the
    speaker path run a fraction of a percent slower than real time, so the PC
    speakers slid further behind the audio every second (and glitched whenever
    they ran dry), with no window on screen to explain it.

    Three things, all of which audio apps are expected to declare: opt this
    process out of execution-speed throttling, keep its 1ms timer request
    honoured even while it is windowless, and ask for that 1ms timer
    resolution in the first place (the default is 15.6ms, which also makes
    Windows hand the loopback stream over in uneven bursts -- see
    _read_loop_loopback). Every step is best-effort: an older Windows without
    them just carries on as before."""
    if sys.platform != "win32":
        return
    with _scheduling_lock:
        if _scheduling_status["throttling_opt_out"] is not None:
            return  # once per process
        _scheduling_status["throttling_opt_out"] = False
        _scheduling_status["timer_1ms"] = False
        try:
            import ctypes
            from ctypes import wintypes

            class _PowerThrottling(ctypes.Structure):
                _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                            ("StateMask", wintypes.ULONG)]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                       ctypes.c_void_p, wintypes.DWORD]
            # ProcessPowerThrottling = 4; control both EXECUTION_SPEED (0x1) and
            # IGNORE_TIMER_RESOLUTION (0x4) and set neither = throttling off
            state = _PowerThrottling(1, 0x1 | 0x4, 0)
            _scheduling_status["throttling_opt_out"] = bool(kernel32.SetProcessInformation(
                kernel32.GetCurrentProcess(), 4, ctypes.byref(state), ctypes.sizeof(state)))
        except Exception as e:
            print(f"[audio] couldn't opt out of Windows background throttling: {e}")
        try:
            import ctypes
            _scheduling_status["timer_1ms"] = ctypes.WinDLL("winmm").timeBeginPeriod(1) == 0
        except Exception as e:
            print(f"[audio] couldn't request a 1ms timer: {e}")
        try:
            # One step above ordinary programs, so a game or a big download
            # using every core can't hold up the audio on its way to the
            # speaker: uncompressed, the speaker has only a tenth of a
            # second in hand. PC2Sonos itself uses very little processor.
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            ABOVE_NORMAL_PRIORITY_CLASS = 0x8000
            _scheduling_status["above_normal"] = bool(kernel32.SetPriorityClass(
                kernel32.GetCurrentProcess(), ABOVE_NORMAL_PRIORITY_CLASS))
        except Exception as e:
            print(f"[audio] couldn't raise PC2Sonos's priority: {e}")
    print(f"[audio] scheduling: background throttling opt-out "
          f"{'on' if _scheduling_status['throttling_opt_out'] else 'unavailable'}, "
          f"1ms timer {'on' if _scheduling_status['timer_1ms'] else 'unavailable'}, "
          f"priority {'above normal' if _scheduling_status.get('above_normal') else 'normal'}")


def _register_audio_thread():
    """Windows only: register the calling thread with the multimedia
    scheduler as a "Pro Audio" thread, the way any real-time audio thread is
    meant to (PortAudio does it for its own threads; our capture and render
    threads are separate Python threads and need it too). It keeps them
    running on time when the machine is busy. Best-effort, and a no-op
    anywhere else."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        avrt = ctypes.WinDLL("avrt", use_last_error=True)
        avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
        avrt.AvSetMmThreadCharacteristicsW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        task_index = wintypes.DWORD(0)
        if avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(task_index)):
            with _scheduling_lock:
                _scheduling_status["mmcss_threads"] += 1
    except Exception:
        pass


def get_scheduling_status():
    with _scheduling_lock:
        return dict(_scheduling_status)


def capture_loop(stop_event):
    """Dispatches to whole-system or per-application capture based on
    config['capture_mode'], and re-dispatches every time the underlying
    loop returns (no selected app running yet, or the last one just
    closed) so switching modes or waiting for an app to launch doesn't
    require restarting the thread from outside."""
    _register_audio_thread()
    while not stop_event.is_set():
        if config.get("capture_mode") == "apps" and config.get("capture_target_names"):
            _capture_loop_apps(stop_event)
            if stop_event.is_set():
                return
            time.sleep(2)  # nothing selected is running (yet) -- keep checking
            continue
        _capture_loop_system(stop_event)
        return  # only returns on stop_event or a permanently-missing cable


# Every process-loopback capture uses this same hardcoded format (see
# activate_process_loopback_client in per_app_audio.py -- GetMixFormat()
# isn't available on this kind of stream, so Windows' own internal mix
# format is used for all of them) -- meaning multiple selected apps can
# always be mixed by simple sample-by-sample addition, with no resampling
# step needed between sources.
_APP_CAPTURE_RATE = 48000
_APP_CAPTURE_CHANNELS = 2
_APP_CAPTURE_WIDTH = 2  # bytes (16-bit PCM, after per_app_audio's own float->int16 conversion)


class _AppSource:
    """One selected app's live capture: its own background thread reading
    from per_app_audio, feeding a small jitter buffer that _capture_loop_apps'
    mixer drains at a fixed cadence. Kept separate per app so one app
    stalling, closing, or never having been capturable in the first place
    can't affect any of the others still in the mix."""

    def __init__(self, name):
        self.name = name
        self.buf = bytearray()
        self.buf_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None

    def on_chunk(self, pcm, *_rate_channels_width):
        with self.buf_lock:
            self.buf.extend(pcm)
            # If the mixer ever falls behind (shouldn't happen in normal
            # operation), don't let one slow/stalled source grow without
            # bound -- cap at ~1s and drop the oldest audio.
            max_bytes = _APP_CAPTURE_RATE * _APP_CAPTURE_CHANNELS * _APP_CAPTURE_WIDTH
            if len(self.buf) > max_bytes:
                del self.buf[:len(self.buf) - max_bytes]

    def take(self, n_bytes):
        """Returns exactly n_bytes, silence-padding if this source hasn't
        buffered enough yet (e.g. it just started) rather than stalling
        the whole mix waiting for it."""
        with self.buf_lock:
            if len(self.buf) >= n_bytes:
                data = bytes(self.buf[:n_bytes])
                del self.buf[:n_bytes]
                return data
            data = bytes(self.buf) + b"\x00" * (n_bytes - len(self.buf))
            self.buf.clear()
            return data


_APP_RESCAN_INTERVAL_S = 1.0  # how often to check for selected apps launching/closing


def _capture_loop_apps(stop_event):
    """Per-application capture of one or more selected apps at once (see
    config['capture_target_names']), mixed together into a single stream.
    Each configured app gets its own dedicated per_app_audio capture
    thread that starts as soon as that app is found running and stops
    (without affecting any others still active) when it exits or its
    capture fails -- so, unlike whole-system capture, a missing or
    uncapturable app is never a fatal error, just one fewer source in the
    mix. Falls back to whole-system capture if per-app capture isn't
    available on this system at all.

    Returns (without raising, exactly like _capture_loop_process used to)
    as soon as NONE of the selected apps are currently running/capturable
    -- both right at the start, and later if every source that had joined
    the mix has since dropped out -- so the caller's retry-every-2s loop
    takes over instead of this busy-polling session lists on its own
    forever."""
    try:
        import per_app_audio
    except Exception as e:
        print(f"[audio] per-app capture unavailable on this system ({e}); "
              f"switching back to whole-system capture")
        config["capture_mode"] = "system"
        return

    targets = list(config.get("capture_target_names") or [])
    if not targets:
        return

    try:
        sessions = per_app_audio.list_audio_sessions()
    except Exception as e:
        # a real (importable, otherwise working) per_app_audio hit a
        # transient error listing sessions -- e.g. a COM hiccup -- don't
        # punish that by disabling the feature; just retry like "not
        # found yet" does
        print(f"[audio] couldn't list audio sessions: {e}")
        return
    live_pids = {s["name"].lower(): s["pid"] for s in sessions}

    _publish_capture_format(_APP_CAPTURE_RATE, _APP_CAPTURE_CHANNELS)

    def run_source(src, pid):
        try:
            per_app_audio.capture_loop(pid, src.stop_event, src.on_chunk)
        except Exception as e:
            print(f"[audio] per-app capture of '{src.name}' failed: {e}")

    def _try_start(name, sources):
        key = name.lower()
        if key in sources:
            return
        pid = live_pids.get(key)
        if pid is None:
            return
        src = _AppSource(name)
        src.thread = threading.Thread(target=run_source, args=(src, pid), daemon=True)
        sources[key] = src
        src.thread.start()
        print(f"[audio] '{name}' (pid {pid}) joined the mix")

    sources = {}  # lowercased exe name -> _AppSource
    for name in targets:
        _try_start(name, sources)
    if not sources:
        return  # none of the selected apps are running (yet) -- caller retries shortly

    frame_bytes = _APP_CAPTURE_CHANNELS * _APP_CAPTURE_WIDTH
    chunk_bytes = CHUNK * frame_bytes
    chunk_seconds = CHUNK / _APP_CAPTURE_RATE

    print(f"[audio] mixing {len(sources)}/{len(targets)} selected app(s) into the Sonos "
          f"stream -- everything else on this PC stays out of it")
    _set_capture_status("apps", "selected apps (process loopback)",
                        _APP_CAPTURE_RATE, _APP_CAPTURE_CHANNELS)
    try:
        next_tick = time.monotonic()
        next_rescan = next_tick + _APP_RESCAN_INTERVAL_S
        while not stop_event.is_set():
            now = time.monotonic()
            if now >= next_rescan:
                next_rescan = now + _APP_RESCAN_INTERVAL_S
                try:
                    live_pids = {s["name"].lower(): s["pid"]
                                 for s in per_app_audio.list_audio_sessions()}
                except Exception as e:
                    print(f"[audio] couldn't list audio sessions: {e}")
                    live_pids = {}
                for name in targets:
                    _try_start(name, sources)
                for key in list(sources):
                    src = sources[key]
                    if not src.thread.is_alive():
                        del sources[key]
                        print(f"[audio] '{src.name}' dropped out of the mix")
                if not sources:
                    return  # every source that was in the mix is gone -- caller retries

            mixed = np.zeros(CHUNK * _APP_CAPTURE_CHANNELS, dtype=np.int32)
            for src in sources.values():
                mixed += np.frombuffer(src.take(chunk_bytes), dtype=np.int16).astype(np.int32)
            # Summing multiple full-scale sources can exceed int16 range --
            # soft-limit (see _soft_limit) rather than hard-clip, the same
            # treatment already used for the local gain/EQ path.
            normalized = mixed.astype(np.float32) / 32768.0
            broadcaster.publish((_soft_limit(normalized) * 32767.0).astype(np.int16).tobytes())

            next_tick += chunk_seconds
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.5:
                next_tick = time.monotonic()  # we were suspended: don't replay the gap
            # otherwise a late tick: go straight round and catch up. This
            # used to restart the clock on ANY late tick (the once-a-second
            # rescan above is enough to cause one), and the time lost that
            # way was audio never sent -- the speakers got a little less
            # than real time, drained their buffer and stopped every few
            # minutes.
    finally:
        _set_capture_status()
        for src in sources.values():
            src.stop_event.set()
        for src in sources.values():
            if src.thread:
                src.thread.join(timeout=2)


# What the system-capture loop is reading from right now, for the
# dashboard and the diagnostics snapshot. "method" is what is actually in
# use ("loopback", "recording", or "apps"), which differs from
# config["capture_method"] whenever loopback had to fall back -- and
# "fallback_reason" says why.
_capture_status = {"method": None, "device": None, "rate": None,
                   "channels": None, "fallback_reason": None}


def _set_capture_status(method=None, device=None, rate=None, channels=None, fallback_reason=None):
    _capture_status.update(method=method, device=device, rate=rate,
                           channels=channels, fallback_reason=fallback_reason)


def _restart_downstream():
    """Restart everything that latched the capture format when it started:
    the delayed local render session (it reads config['sample_rate'] and
    ['channels'] once per session) and every Sonos stream currently
    playing ours (its WAV header was written from the format at the moment
    THAT connection began, and can't be corrected mid-stream). Without
    this, they'd keep decoding the new capture bytes as the old format.

    Sonos goes first. At startup nothing is streaming yet, so that's a
    no-op, and doing it BEFORE the slower render restart means a stream the
    launch sequence is just about to start begins with the right format,
    instead of being knocked over halfway through starting."""
    try:
        from sonos_ctl import speaker_mgr
        speaker_mgr.reconnect_all_streaming(f"http://{get_lan_ip()}:{config['http_port']}")
    except Exception as e:
        print(f"[audio] couldn't resync Sonos streams after a capture format change: {e}")
    try:
        restart_render()
    except Exception as e:
        print(f"[audio] couldn't restart the local speaker path after a capture format change: {e}")


def _publish_capture_format(rate, channels):
    """Record the sample rate/channel count the capture stream is really
    delivering, once it is actually open. If that differs from what
    config held a moment ago, whatever already started (the local render
    path, a Sonos stream) latched the old format -- restart those.

    This is the one place the format changes, and it matters more now than
    it used to: the recording device always arrived at 44.1kHz, matching
    the value config.json was left holding, but WASAPI loopback arrives at
    the cable's own mix rate (48kHz here), and a fallback from one method
    to the other changes the rate mid-run."""
    changed = config.get("sample_rate") != rate or config.get("channels") != channels
    config["sample_rate"] = rate
    config["channels"] = channels
    if changed:
        # saved, so only the first launch after a change (e.g. upgrading from
        # the 44.1kHz recording device to 48kHz loopback) has anything to
        # restart -- every later launch already finds the right format here
        from config import save_config
        try:
            save_config(config)
        except Exception as e:
            print(f"[audio] couldn't save the capture format: {e}")
        print(f"[audio] capture format is {rate}Hz x{channels}ch -- restarting the local "
              f"speaker path and Sonos streams so they use it")
        threading.Thread(target=_restart_downstream, daemon=True).start()


def get_capture_status():
    status = dict(_capture_status)
    status["configured"] = config.get("capture_method", "recording")
    return status


def _loopback_wanted():
    # Only pyaudiowpatch can do WASAPI loopback.
    return pyaudio.BACKEND == "pyaudiowpatch" and config.get("capture_method") == "loopback"


def _loopback_render_substr():
    """The playback side of the cable whose recording side is named by
    capture_device_substr: VB-Audio pairs "CABLE Output" (recording) with
    "CABLE Input" (playback), and the same naming holds for its other
    cables ("CABLE-A Output" / "CABLE-A Input")."""
    return re.sub("output", "Input", config["capture_device_substr"], flags=re.IGNORECASE)


def _pick_loopback_device():
    """(index, info, None) for the cable's loopback endpoint, or
    (None, None, why-not)."""
    substr = _loopback_render_substr()
    idx, info = find_loopback_device(substr)
    if idx is None:
        return None, None, f"no loopback device matching '{substr}'"
    channels = int(info.get("maxInputChannels", 0))
    if channels not in (1, 2):
        # Windows hands loopback capture the endpoint's own channel layout
        # (unlike the recording device, which it converts to stereo for
        # us). The virtual cable is stereo unless someone changed its
        # format in the Sound control panel; not worth a surround downmix.
        return None, None, f"'{info['name']}' is set to {channels} channels (needs stereo)"
    return idx, info, None


# Loopback only: how long the reader can go without a packet from Windows
# before we start feeding the streams silence ourselves, and how often the
# watcher checks.
_LOOPBACK_IDLE_GRACE_S = 0.3
# How often the watcher looks. While audio is flowing, a look every 50ms is
# plenty to notice the stream going quiet within the grace period above --
# and every look is a thread wake-up that has to take the interpreter lock
# off the render loop, so on a busy background process fewer is better.
# Once it IS idle it is feeding silence in real time and needs the finer
# tick to keep that on schedule.
_LOOPBACK_WATCH_BUSY_S = 0.05
_LOOPBACK_WATCH_S = 0.01
_LOOPBACK_OPEN_FAILURES_BEFORE_FALLBACK = 3


def _read_loop_recording(stream, stop_event):
    """Blocking reads from the cable's recording device, which always
    delivers -- a stream of silence when nothing is playing. Returns the
    number of consecutive read errors it ended on (5 = the stream is dead)."""
    consecutive_errors = 0
    while not stop_event.is_set() and consecutive_errors < 5:
        try:
            data = stream.read(CHUNK, exception_on_overflow=False)
        except Exception as e:
            consecutive_errors += 1
            print(f"[audio] capture error: {e}")
            time.sleep(0.5)
            continue
        consecutive_errors = 0
        broadcaster.publish(data)
    return consecutive_errors


class _LoopbackReader(threading.Thread):
    """Blocking reads of one WASAPI loopback stream, on a thread of their own.

    Blocking reads are the only way of reading this stream that loses
    nothing. Polling it with get_read_available() instead delivered only
    ~99.3% of real time on a real PC with no overflow ever reported --
    which drained each Sonos speaker's buffer about every 100 seconds (the
    speaker then stops and has to be restarted) and put faint clicks in the
    PC speakers -- where blocking reads delivered 99.9%+.

    A blocking read has two hazards, hence the separate thread and the
    watcher in _read_loop_loopback: Windows only sends loopback data while
    something is playing to that endpoint (real playback devices send
    nothing at all when idle, and a read on one never returns), and a read
    stuck inside PortAudio can't be interrupted -- closing the stream from
    another thread returns at once but leaves that read, and this thread,
    stuck for good."""

    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream = stream
        self.last_data = time.monotonic()
        self.errors = 0          # consecutive read errors; 5 = the stream is dead
        self.abandoned = False   # set when nobody is listening any more
        self.last_heard = self.last_data  # last time it carried more than dither

    def run(self):
        _register_audio_thread()
        while not self.abandoned and self.errors < 5:
            try:
                data = self.stream.read(CHUNK, exception_on_overflow=False)
            except Exception as e:
                if self.abandoned:
                    return
                self.errors += 1
                print(f"[audio] capture error: {e}")
                time.sleep(0.5)
                continue
            if self.abandoned:
                return  # a read that finally returned after we moved on: drop it
            self.errors = 0
            self.last_data = time.monotonic()
            if audioop.max(data, 2) > 4:
                self.last_heard = self.last_data
            broadcaster.publish(data)


# Some PCs hand out pure silence when the cable is read by loopback while
# programs are plainly playing into it (the cable's recording device and the
# per-app capture hear them fine). How long it must go on before we stop
# trusting loopback, and how loud the cable's own meter must be meanwhile.
_SILENT_LOOPBACK_AFTER_S = 3.0
_SILENT_LOOPBACK_METER = 0.02


class _SilentLoopbackCheck:
    """Notices a loopback stream that says "silence" while the Windows level
    meter of the very device it is reading says sound is being played."""

    def __init__(self, meter):
        self.meter = meter  # () -> 0.0 to 1.0, the playback device's peak
        self.tripped = False
        self._hits = 0
        self._next = 0.0

    def check(self, now, last_heard):
        if now < self._next or self.meter is None:
            return self.tripped
        self._next = now + 1.0
        try:
            if now - last_heard < _SILENT_LOOPBACK_AFTER_S:
                self._hits = 0  # it does hear sound
            elif self.meter() >= _SILENT_LOOPBACK_METER:
                # a quiet moment in between proves nothing either way, so
                # only hearing sound starts the count again
                self._hits += 1
        except Exception as e:
            print(f"[audio] can't read the cable's level meter: {e}")
            self.meter = None
            return False
        self.tripped = self._hits >= 3
        return self.tripped


def _silent_loopback_check(loopback_name):
    try:
        import per_app_audio
        meter = per_app_audio.playback_meter(loopback_name.replace(" [Loopback]", ""))
    except Exception as e:
        print(f"[audio] can't watch for a silent loopback stream: {e}")
        meter = None
    return _SilentLoopbackCheck(meter)


# While all programs are captured directly, the Windows default output can be
# a real speaker, which then already plays everything itself: our delayed copy
# on it would be an echo. Its name while that is so, else None.
_plays_by_itself = None


def _speaker_playing_by_itself():
    if sys.platform != "win32":
        return None
    try:
        from windows_audio import current_default_playback_name
        name = current_default_playback_name()
    except Exception:
        return None
    return name if name and "cable in" not in name.lower() else None


def _watch_default_output(done):
    """Keeps _plays_by_itself current until `done` is set. On its own thread:
    asking Windows takes a few hundred ms, far too long for the loop that
    feeds the speakers."""
    global _plays_by_itself
    while not done.is_set():
        _plays_by_itself = _speaker_playing_by_itself()
        done.wait(3.0)
    _plays_by_itself = None


def _read_loop_everything_else(stop_event):
    """Whole-system sound without the cable: Windows' process loopback asked
    for every program's audio except our own (so the delayed copy we play on
    the PC speakers isn't captured again). No microphone access either.
    Returns False if this Windows can't do it, True otherwise."""
    try:
        import per_app_audio
    except Exception as e:
        print(f"[audio] process loopback unavailable on this system ({e})")
        return False
    src = _AppSource("all programs")
    heard_from = threading.Event()

    def on_chunk(pcm, *_fmt):
        heard_from.set()
        src.on_chunk(pcm)

    def run():
        try:
            per_app_audio.capture_loop(os.getpid(), src.stop_event, on_chunk, include_tree=False)
        except Exception as e:
            print(f"[audio] capturing all programs failed: {e}")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    _publish_capture_format(_APP_CAPTURE_RATE, _APP_CAPTURE_CHANNELS)
    chunk_bytes = CHUNK * _APP_CAPTURE_CHANNELS * _APP_CAPTURE_WIDTH
    chunk_seconds = CHUNK / _APP_CAPTURE_RATE
    _set_capture_status("process", "all programs (process loopback)",
                        _APP_CAPTURE_RATE, _APP_CAPTURE_CHANNELS,
                        "Windows returned silence from the cable")
    watch_done = threading.Event()
    threading.Thread(target=_watch_default_output, args=(watch_done,), daemon=True).start()
    try:
        next_tick = time.monotonic()
        while not stop_event.is_set() and thread.is_alive():
            broadcaster.publish(src.take(chunk_bytes))
            next_tick += chunk_seconds
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.5:
                next_tick = time.monotonic()  # we were suspended: don't replay the gap
    finally:
        watch_done.set()
        src.stop_event.set()
        thread.join(timeout=1.0)
        _set_capture_status()
    return stop_event.is_set() or heard_from.is_set()


def _read_loop_loopback(stream, stop_event, rate, channels, silent_check=None):
    """Publishes a WASAPI loopback stream, feeding real-time silence
    whenever Windows has sent nothing for a moment (see _LoopbackReader) so
    every Sonos stream and the local render path stay alive on an idle
    system. Returns the number of consecutive errors it ended on, like
    _read_loop_recording (5 = the stream is dead)."""
    reader = _LoopbackReader(stream)
    reader.start()
    silence = b"\x00" * (CHUNK * channels * 2)  # 16-bit samples
    chunk_seconds = CHUNK / float(rate)
    next_silence = None
    announced_idle = False
    try:
        while not stop_event.is_set() and reader.errors < 5 and reader.is_alive():
            now = time.monotonic()
            if silent_check is not None and silent_check.check(now, reader.last_heard):
                break
            if now - reader.last_data >= _LOOPBACK_IDLE_GRACE_S:
                if not announced_idle:
                    announced_idle = True
                    print("[audio] loopback stream is idle (Windows sends no audio while nothing "
                          "is playing) -- feeding silence so the speakers' streams stay alive")
                if next_silence is None or now - next_silence > 0.5:
                    next_silence = now  # first idle chunk, or we were suspended: don't replay the gap
                while next_silence <= now:
                    broadcaster.publish(silence)
                    next_silence += chunk_seconds
                nap = _LOOPBACK_WATCH_S
            else:
                next_silence = None
                nap = _LOOPBACK_WATCH_BUSY_S
            time.sleep(nap)
    finally:
        reader.abandoned = True
        # A healthy reader returns from its current read within ~20ms and
        # exits, after which closing the stream is safe. One stuck in a read
        # on a silent device won't; give up on it after a moment rather than
        # hold up a restart (it's a daemon thread and exits with the app).
        reader.join(timeout=0.5)
    if silent_check is not None and silent_check.tripped:
        return 0
    if reader.errors >= 5 or (not reader.is_alive() and not stop_event.is_set()):
        return 5
    return reader.errors


# The rates Windows lets a sound device run at, most likely first.
_CAPTURE_RATES = (48000, 44100, 96000, 88200, 192000, 176400, 32000)


def _open_capture_stream(idx, channels, rate):
    """Opens the capture stream and returns (stream, rate it really runs at).
    If Windows says the rate is wrong -- someone changed the cable's format
    in Sound settings while we were running, so the rate we were told earlier
    is stale -- the other usual rates are tried before giving up, rather than
    failing on the same stale rate until the app is restarted."""
    def open_at(r):
        return _pa.open(format=pyaudio.paInt16, channels=channels, rate=r,
                        input=True, input_device_index=idx, frames_per_buffer=CHUNK)
    try:
        return open_at(rate), rate
    except Exception as first:
        if not any(sign in str(first) for sign in ("-9997", "-9992", "Invalid sample rate")):
            raise
        for alt in _CAPTURE_RATES:
            if alt == rate:
                continue
            try:
                stream = open_at(alt)
            except Exception:
                continue
            print(f"[audio] the device would not open at {rate}Hz ({first}); "
                  f"it is running at {alt}Hz now")
            return stream, alt
        raise


def _remember_silent_loopback(silent):
    config["loopback_silent"] = silent
    from config import save_config
    try:
        save_config(config)
    except Exception as e:
        print(f"[audio] couldn't save that loopback is silent here: {e}")


def _capture_loop_system(stop_event):
    """Reads PCM from the virtual cable and publishes it to the
    broadcaster -- the single source both the Sonos streams and the local
    delayed-render path draw from, so if this stops, everything downstream
    goes silent no matter what any setting (including the delay) is.

    On Windows there are two ways to read the cable, chosen by
    config["capture_method"]:

      * "loopback" (default): WASAPI loopback of "CABLE Input", the
        playback device Windows apps are already sending audio to.
        Windows does not count this as microphone access.
      * "recording": open "CABLE Output", the cable's *recording* device.
        It carries exactly the same audio, but Windows treats every
        recording device as a microphone -- listing the app under
        Privacy > Microphone and showing the mic as in use for as long
        as PC2Sonos runs, which people rightly find alarming. This is
        also what loopback falls back to if it can't be used (no such
        loopback device, it won't open, or it isn't stereo), so audio
        never stops working just because the newer method didn't.

    On Linux the monitor is read as an input device, the "recording" path.

    Self-healing: if the capture stream ever errors out for good (a
    driver hiccup, the device briefly grabbed elsewhere, sleep/wake),
    reopen it from scratch instead of retrying reads against an
    already-dead stream object forever. That used to be exactly what
    happened -- one "Unanticipated host error" and every subsequent read
    just raised "Stream closed" in an infinite loop, silently killing all
    audio (to both Sonos and the local speakers) for the rest of the run
    with no recovery short of relaunching the whole app by hand."""
    attempt = 0
    warned_missing = False
    loopback_open_failures = 0
    loopback_gave_up = None  # why this run stopped trying loopback, if it did
    # loopback opens but hears nothing (see _SilentLoopbackCheck). Remembered,
    # so it only has to be found out once rather than after every switch.
    loopback_silent = bool(config.get("loopback_silent"))
    while not stop_event.is_set():
        if loopback_silent and _loopback_wanted() and loopback_gave_up is None:
            if not _read_loop_everything_else(stop_event):
                loopback_gave_up = "it only returns silence on this PC"
                _remember_silent_loopback(False)
            elif not stop_event.is_set():
                time.sleep(0.5)  # that stream ended by itself: reopen it
            continue
        fallback_reason = None
        use_loopback = _loopback_wanted() and loopback_gave_up is None
        if use_loopback:
            idx, info, fallback_reason = _pick_loopback_device()
            use_loopback = idx is not None
        elif _loopback_wanted():
            fallback_reason = loopback_gave_up
        if not use_loopback:
            idx, info = find_device_index(config["capture_device_substr"], want_input=True)

        if idx is None:
            _set_capture_status()
            if sys.platform.startswith("linux"):
                # the sound server restarted, or wasn't up yet at login
                import linux_audio
                from config import save_config
                status = linux_audio.activate(config, save_config)
                hint = f"is PulseAudio or PipeWire running? ({status})"
            else:
                hint = ("install VB-Audio Virtual Cable and set it as your Windows "
                        "default playback device")
            if not warned_missing:
                warned_missing = True
                print(f"[audio] capture device matching '{config['capture_device_substr']}' "
                      f"not found -- {hint} (see README.md)")
            # Keep checking rather than giving up for the whole run: audio
            # should start as soon as the device appears, no restart needed.
            stop_event.wait(5)
            continue

        warned_missing = False
        rate = int(info.get("defaultSampleRate", config["sample_rate"]))
        channels = min(int(info.get("maxInputChannels", 2)), 2)

        try:
            stream, rate = _open_capture_stream(idx, channels, rate)
        except Exception as e:
            attempt += 1
            if use_loopback:
                loopback_open_failures += 1
                if loopback_open_failures >= _LOOPBACK_OPEN_FAILURES_BEFORE_FALLBACK:
                    loopback_gave_up = f"'{info['name']}' would not open ({e})"
                    print(f"[audio] loopback capture failed {loopback_open_failures} times "
                          f"({e}); switching to the recording device for this run")
                    continue
            wait = min(2 * attempt, 10)
            print(f"[audio] capture device open failed ({e}); retrying in {wait}s (attempt {attempt})")
            time.sleep(wait)
            continue

        if use_loopback:
            print(f"[audio] capturing from: {info['name']} @ {rate}Hz x{channels}ch (WASAPI loopback)")
        else:
            why = f" -- loopback unavailable: {fallback_reason}" if fallback_reason else ""
            print(f"[audio] capturing from: {info['name']} @ {rate}Hz x{channels}ch{why}")
        _publish_capture_format(rate, channels)
        _set_capture_status("loopback" if use_loopback else "recording",
                            info["name"], rate, channels, fallback_reason)
        attempt = 0
        loopback_open_failures = 0

        if use_loopback:
            silent_check = _silent_loopback_check(info["name"])
            consecutive_errors = _read_loop_loopback(stream, stop_event, rate, channels, silent_check)
            if silent_check.tripped:
                loopback_silent = True
                _remember_silent_loopback(True)
                print("[audio] programs are playing but the cable's loopback only returns "
                      "silence; capturing all programs' audio directly instead")
        else:
            consecutive_errors = _read_loop_recording(stream, stop_event)

        try:
            stream.stop_stream()
            stream.close()
        except Exception:
            pass
        _set_capture_status()

        if consecutive_errors >= 5:
            print("[audio] capture stream looks dead after repeated errors; reopening it")
            time.sleep(0.5)


_current_render_device_names = {}  # device_substr -> resolved name, not persisted
_render_names_lock = threading.Lock()  # guards the dict above -- one per-device render thread each read/write it


def get_current_render_device_names():
    """Names of whichever local device(s) are actually playing right now,
    whether auto-picked or explicitly chosen -- distinct from
    config['render_devices'], which stays empty unless the user picked
    devices by hand (so a bad auto-pick, like grabbing a virtual device,
    never silently becomes 'sticky')."""
    with _render_names_lock:
        return list(_current_render_device_names.values())


class _NoRenderDevice(Exception):
    """Raised by _render_session when there's no real output device to use
    at all -- distinct from a transient open/write failure, this shouldn't
    be retried."""


_GAIN_KNEE = 0.7  # start compressing at 70% of full scale (~ -3dBFS)


_OUTPUT_KNEE = 0.95  # the float output stage's last-resort limiter (see _levels_to_float_out)


def _soft_limit(normalized, knee=None):
    """normalized: a float array of samples roughly in [-1, 1] but
    possibly well beyond it (e.g. after a large gain or EQ boost).
    Returns a float array softly compressed back toward [-1, 1] instead
    of hard-clipped.

    A plain hard clip -- flattening anything over the ceiling straight
    to the ceiling -- turns the INSTANT any sample crosses it into a
    jump from clean to harshly distorted, disproportionately loud/harsh
    to the ear regardless of how small the push past the ceiling was.
    This is shared by every stage that can push a sample past full scale
    (the volume boost, and the EQ boosting a band hard enough to do the
    same on its own) so nothing downstream ever has to clean up after a
    hard clip that already happened upstream -- once a signal's been
    hard-clipped, that distortion can't be undone later in the chain.

    Uses excess/(excess+width) rather than tanh(excess/width): tanh
    saturates to (numerically) exactly 1.0 within about 3-4x the knee
    width, so anything past that -- easily reached by a large EQ boost
    stacked on already-loud audio, verified directly: a +24dB bass boost
    on a 90%-of-full-scale tone pinned 77% of all samples to the exact
    same ceiling value with tanh -- collapses to one repeated value for
    a long stretch, which is audibly indistinguishable from a hard clip
    no matter how smooth the math generating it was. The rational curve
    below never actually reaches 1.0 for any finite input, so it keeps
    differentiating samples (and therefore keeps sounding like
    compression, not a flat top) even at extreme gain."""
    knee = _GAIN_KNEE if knee is None else knee
    mag = np.abs(normalized)
    over = mag > knee
    out = np.array(normalized, copy=True)
    if np.any(over):
        width = 1.0 - knee
        excess = mag[over] - knee
        compressed = knee + (excess / (excess + width)) * width
        out[over] = np.sign(normalized[over]) * compressed
    return np.clip(out, -1.0, 1.0)


def _apply_local_levels(pcm_bytes, volume, boost):
    """The PC-speaker level chain, in the order a real amplifier has it: the
    BOOST first (config['local_render_gain'], >=1, under Advanced -- for an
    aux speaker too quiet even at full volume), soft-limited so it can't
    hard-clip, and THEN the VOLUME (config['local_volume'], 0-1, the plain
    slider on the main page) as a straight linear scale of whatever came out.

    Volume comes last on purpose. The two used to be multiplied into a single
    gain that went through the limiter, and with a big boost the limiter
    squashed the signal so hard that dragging the volume down changed the
    loudness by only a couple of dB -- the slider looked like it did nothing.
    After the limiter, 50% is always exactly half the amplitude, whatever the
    boost is set to."""
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    if boost > 1.0:
        samples = _soft_limit(samples * (boost / 32768.0)) * 32767.0
    if volume < 1.0:
        samples = samples * volume
    return np.clip(samples, -32768, 32767).astype(np.int16).tobytes()


def _levels_to_float_out(pcm, volume, boost, prev_volume, channels):
    """_apply_local_levels, but producing 32-bit float output (for a render
    stream opened as paFloat32) with the volume ramped smoothly from
    `prev_volume` to `volume` across the chunk. `pcm` is 16-bit bytes, or
    float32 samples straight from _ThreeBandEQ.process_float, which may go
    past full scale: those are only limited if they're still over after the
    volume, so an EQ boost with the volume turned down stays clean.

    Float because a digital volume applied to 16-bit output throws away
    resolution: at 6% only about 12 of the 16 bits are left, and with the
    device's own knob turned up to make up the level (a headset whose
    Windows volume is fixed, like the Arctis Nova Pro), that grainy
    quantization is audible as static. Windows mixes in float anyway, so
    handing it float loses nothing. The ramp stops a volume change from
    stepping mid-waveform, which clicks."""
    if isinstance(pcm, (bytes, bytearray)):
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    else:
        samples = np.asarray(pcm, dtype=np.float32)
    if boost > 1.0:
        samples = _soft_limit(samples * boost)
    if volume != 1.0 or prev_volume != 1.0:
        frames = len(samples) // channels
        if prev_volume != volume and frames > 0:
            ramp = np.linspace(prev_volume, volume, frames, endpoint=False, dtype=np.float32)
            samples = (samples[:frames * channels].reshape(frames, channels) * ramp[:, None]).reshape(-1)
        else:
            samples = samples * volume
    # the only limiting an EQ boost gets, and only in a chunk that would
    # otherwise clip -- with a knee just under full scale, so everything
    # that fits passes untouched (and the edge between a limited chunk and
    # the next can't step by more than a hair)
    if np.abs(samples).max(initial=0.0) > 1.0:
        samples = _soft_limit(samples, knee=_OUTPUT_KNEE)
    return samples.astype(np.float32).tobytes()


def _apply_local_gain(pcm_bytes, gain):
    """Amplifies 16-bit PCM by `gain`, soft-limiting (see _soft_limit)
    instead of hard-clipping as the signal approaches full scale. Real
    source audio commonly already sits close to full scale (apps master
    near 0dBFS), so even a modest boost could push a meaningful chunk of
    samples straight into a hard ceiling -- the soft knee means raising
    the slider actually feels like a smooth volume increase across its
    whole range instead of clean, then suddenly blown out.

    At or below 1.0 this is the dashboard's plain volume control, so it is
    a straight linear scale: nothing can exceed full scale when turning
    down, and running the limiter anyway would squash loud peaks even
    while making the sound quieter (a 90% volume would still compress a
    full-scale peak to about 82%)."""
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    if gain <= 1.0:
        return np.clip(samples * gain, -32768, 32767).astype(np.int16).tobytes()
    return (_soft_limit(samples * (gain / 32768.0)) * 32767.0).astype(np.int16).tobytes()


# Bass/mid/treble EQ for the LOCAL speaker path only. Sonos speakers
# already have their own Bass/Treble controls in the Sonos app and
# hardware, so this never touches what gets sent to Sonos -- only what
# audio_engine.py plays out to your real PC speakers/headphones.
_EQ_BASS_HZ = 200.0
_EQ_MID_HZ = 1000.0
_EQ_MID_Q = 0.9
_EQ_TREBLE_HZ = 5000.0
_EQ_SHELF_SLOPE = 0.9  # S in the RBJ cookbook shelf formulas -- a gentle, musical slope


class _Biquad:
    """One second-order IIR filter section (direct form I). Stateful --
    each instance remembers the last two input/output samples, so a
    single instance must never be shared between channels (that would
    smear the stereo image) or reused across a totally different filter
    without resetting."""
    __slots__ = ("b0", "b1", "b2", "a1", "a2", "x1", "x2", "y1", "y2")

    def __init__(self):
        self.b0, self.b1, self.b2 = 1.0, 0.0, 0.0
        self.a1, self.a2 = 0.0, 0.0
        self.x1 = self.x2 = self.y1 = self.y2 = 0.0

    def set_coeffs(self, b0, b1, b2, a0, a1, a2):
        self.b0, self.b1, self.b2 = b0 / a0, b1 / a0, b2 / a0
        self.a1, self.a2 = a1 / a0, a2 / a0

    def process(self, x):
        y = (self.b0 * x + self.b1 * self.x1 + self.b2 * self.x2
             - self.a1 * self.y1 - self.a2 * self.y2)
        self.x2, self.x1 = self.x1, x
        self.y2, self.y1 = self.y1, y
        return y


def _low_shelf_coeffs(freq, rate, gain_db):
    """RBJ Audio EQ Cookbook low-shelf -- boosts/cuts everything below
    `freq`. This is the standard, decades-old textbook biquad formula
    used throughout DSP (not derived from or copied out of any specific
    project's source)."""
    a = 10 ** (gain_db / 40.0)
    w0 = 2 * np.pi * freq / rate
    cos_w0, sin_w0 = np.cos(w0), np.sin(w0)
    alpha = sin_w0 / 2.0 * np.sqrt((a + 1 / a) * (1.0 / _EQ_SHELF_SLOPE - 1) + 2)
    sqrt_a = np.sqrt(a)
    b0 = a * ((a + 1) - (a - 1) * cos_w0 + 2 * sqrt_a * alpha)
    b1 = 2 * a * ((a - 1) - (a + 1) * cos_w0)
    b2 = a * ((a + 1) - (a - 1) * cos_w0 - 2 * sqrt_a * alpha)
    a0 = (a + 1) + (a - 1) * cos_w0 + 2 * sqrt_a * alpha
    a1 = -2 * ((a - 1) + (a + 1) * cos_w0)
    a2 = (a + 1) + (a - 1) * cos_w0 - 2 * sqrt_a * alpha
    return b0, b1, b2, a0, a1, a2


def _high_shelf_coeffs(freq, rate, gain_db):
    """RBJ Audio EQ Cookbook high-shelf -- boosts/cuts everything above `freq`."""
    a = 10 ** (gain_db / 40.0)
    w0 = 2 * np.pi * freq / rate
    cos_w0, sin_w0 = np.cos(w0), np.sin(w0)
    alpha = sin_w0 / 2.0 * np.sqrt((a + 1 / a) * (1.0 / _EQ_SHELF_SLOPE - 1) + 2)
    sqrt_a = np.sqrt(a)
    b0 = a * ((a + 1) + (a - 1) * cos_w0 + 2 * sqrt_a * alpha)
    b1 = -2 * a * ((a - 1) + (a + 1) * cos_w0)
    b2 = a * ((a + 1) + (a - 1) * cos_w0 - 2 * sqrt_a * alpha)
    a0 = (a + 1) - (a - 1) * cos_w0 + 2 * sqrt_a * alpha
    a1 = 2 * ((a - 1) - (a + 1) * cos_w0)
    a2 = (a + 1) - (a - 1) * cos_w0 - 2 * sqrt_a * alpha
    return b0, b1, b2, a0, a1, a2


def _peaking_coeffs(freq, rate, gain_db, q):
    """RBJ Audio EQ Cookbook peaking (bell) filter -- boosts/cuts a band
    centered on `freq`, width controlled by `q`."""
    a = 10 ** (gain_db / 40.0)
    w0 = 2 * np.pi * freq / rate
    cos_w0, sin_w0 = np.cos(w0), np.sin(w0)
    alpha = sin_w0 / (2 * q)
    b0 = 1 + alpha * a
    b1 = -2 * cos_w0
    b2 = 1 - alpha * a
    a0 = 1 + alpha / a
    a1 = -2 * cos_w0
    a2 = 1 - alpha / a
    return b0, b1, b2, a0, a1, a2


# How far the EQ's impulse response is followed before it is cut off: never
# shorter than the minimum, stops as soon as a whole block of it has decayed
# below the floor (relative to its peak -- ~-180dB, far below what 16-bit
# audio can even represent), never longer than the maximum. A 200Hz shelf at
# 48kHz needs on the order of a thousand taps to get there.
_EQ_IR_MIN_TAPS = 256
_EQ_IR_MAX_TAPS = 4096
_EQ_IR_BLOCK = 256
_EQ_IR_FLOOR = 1e-9


def _cascade_impulse_response(coeff_sets):
    """The response of the given biquads in series to a single unit impulse,
    computed with exactly the recursion _Biquad runs (direct form I), so the
    FIR built from it IS the same filter, just evaluated all at once instead
    of one sample at a time. Cut off where what's left has decayed away --
    see _EQ_IR_FLOOR. Runs only when the EQ settings change."""
    sections = [(b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)
                for b0, b1, b2, a0, a1, a2 in coeff_sets]
    state = [[0.0, 0.0, 0.0, 0.0] for _ in sections]  # x1, x2, y1, y2 per section
    out = []
    peak = 0.0
    while len(out) < _EQ_IR_MAX_TAPS:
        block = []
        for i in range(len(out), len(out) + _EQ_IR_BLOCK):
            x = 1.0 if i == 0 else 0.0
            for (b0, b1, b2, a1, a2), st in zip(sections, state):
                y = b0 * x + b1 * st[0] + b2 * st[1] - a1 * st[2] - a2 * st[3]
                st[1], st[0] = st[0], x
                st[3], st[2] = st[2], y
                x = y
            block.append(x)
        out.extend(block)
        tail = max(abs(v) for v in block)
        peak = max(peak, tail)
        if len(out) >= _EQ_IR_MIN_TAPS and tail < _EQ_IR_FLOOR * max(peak, 1.0):
            break
    return np.array(out, dtype=np.float64)


class _ThreeBandEQ:
    """Bass/mid/treble EQ, one independent filter per channel so stereo
    channels never share (and smear) filter state.

    The three bands are biquads in series. They used to be run one sample at a
    time in a Python loop -- about 6000 filter steps per 21ms of audio, which
    on a fast PC is 10% of a core and is exactly what fell behind real time
    whenever Windows deprioritised the app (it runs windowless in the
    background): the speakers then slid further and further behind the audio,
    and the backlog never cleared. The same filter is now evaluated in one go
    per chunk: the cascade's impulse response is computed once whenever the
    settings change, and each chunk is convolved with it by FFT (overlap-save,
    keeping the last few thousand input samples from the previous chunk so
    the result is continuous across chunk boundaries). It matches the
    sample-by-sample filter to within a single 16-bit step on real music, and
    costs about a fifteenth as much."""

    def __init__(self, rate, channels):
        self.rate = rate
        self.channels = channels
        self._last = (0.0, 0.0, 0.0)
        self._ir = None
        self._spectra = {}  # FFT size -> the impulse response's spectrum at that size
        self._hist = np.zeros((0, channels))

    def _update(self, bass_db, mid_db, treble_db):
        self._ir = _cascade_impulse_response((
            _low_shelf_coeffs(_EQ_BASS_HZ, self.rate, bass_db),
            _peaking_coeffs(_EQ_MID_HZ, self.rate, mid_db, _EQ_MID_Q),
            _high_shelf_coeffs(_EQ_TREBLE_HZ, self.rate, treble_db)))
        self._spectra = {}
        need = len(self._ir) - 1  # input history the new response looks back over
        if len(self._hist) < need:
            self._hist = np.concatenate(
                [np.zeros((need - len(self._hist), self.channels)), self._hist], axis=0)
        else:
            self._hist = self._hist[len(self._hist) - need:]
        self._last = (bass_db, mid_db, treble_db)

    def process_float(self, pcm_bytes, bass_db, mid_db, treble_db):
        """process(), but returning float32 samples (full scale = 1.0) that
        are NOT limited: a band boost can take them past 1.0, and it's left
        to the output stage to limit only if the final level (after the PC
        speaker volume) would really exceed full scale. Limiting here
        instead meant a +11dB bass boost on ordinary music pushed ~5% of all
        samples through the limiter -- audible as crackle/static -- even
        with the volume turned right down, where there was plenty of room."""
        return self.process(pcm_bytes, bass_db, mid_db, treble_db, limit=False)

    def process(self, pcm_bytes, bass_db, mid_db, treble_db, limit=True):
        if bass_db == 0.0 and mid_db == 0.0 and treble_db == 0.0:
            # flat -- skip the work, and start from silence when it is next
            # switched on rather than filtering audio from long ago
            self._hist = np.zeros((0, self.channels))
            self._last = (0.0, 0.0, 0.0)
            if not limit:
                return np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            return pcm_bytes
        if (bass_db, mid_db, treble_db) != self._last:
            self._update(bass_db, mid_db, treble_db)
        arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float64)
        frames = len(arr) // self.channels
        if frames == 0:
            return b"" if limit else np.zeros(0, dtype=np.float32)
        x = arr[:frames * self.channels].reshape(frames, self.channels)
        taps = len(self._ir)
        seg = np.concatenate([self._hist, x], axis=0)
        size = 1 << (len(seg) - 1).bit_length()
        spectrum = self._spectra.get(size)
        if spectrum is None:
            spectrum = self._spectra[size] = np.fft.rfft(self._ir, size)
        filtered = np.fft.irfft(np.fft.rfft(seg, size, axis=0) * spectrum[:, None], size, axis=0)
        out = filtered[taps - 1:taps - 1 + frames]
        self._hist = seg[len(seg) - (taps - 1):]
        if not limit:
            return (out / 32768.0).astype(np.float32).reshape(-1)
        # soft-limit, not hard-clip: a large boost on one band can push
        # samples well past full scale on its own, and a hard clip here
        # would introduce harsh distortion before the gain stage's own
        # soft limiter (_apply_local_gain) ever gets a chance to help --
        # once a sample's been hard-clipped, nothing downstream can
        # undo it, so this has to be soft-limited at the source
        limited = _soft_limit((out / 32768.0).astype(np.float32))
        return (limited * 32767.0).astype(np.int16).tobytes()


class _StandingBacklogGuard:
    """Notices when a queue has stopped draining, as opposed to merely
    arriving in bursts.

    Audio reaches the render loop in bursts (Windows hands the loopback stream
    over in chunks on its own timer), so the queue is routinely two or three
    chunks deep for a moment and then empty again. A queue that NEVER gets
    anywhere near empty is different: the loop has fallen behind real time (a
    stall, the app being deprioritised, sleep/resume) and every chunk in the
    queue is lag the speakers are adding on top of the audio. Nothing ever
    gives that lag back -- audio arrives and is consumed at the same rate --
    so without this the PC speakers stayed behind (by seconds, in the worst
    case) until the app was restarted, and every underrun on the way there
    was an audible glitch.

    Feed it the depth left behind after each get(); every `window_s` it
    answers how many chunks to throw away to get back to (nearly) real time:
    the low-water mark of that window, less one. Zero in normal operation."""

    def __init__(self, min_backlog=3, window_s=0.5):
        self.min_backlog = min_backlog
        self.window_s = window_s
        self._low = None
        self._window_end = None

    def check(self, depth_left, now):
        if self._window_end is None:
            self._window_end = now + self.window_s
        self._low = depth_left if self._low is None else min(self._low, depth_left)
        if now < self._window_end:
            return 0
        low, self._low, self._window_end = self._low, None, now + self.window_s
        return low - 1 if low >= self.min_backlog else 0


class _StreamBacklogGuard:
    """Decides when a Sonos stream's queue has to skip ahead to "now".

    Every chunk thrown away here is audio the speaker never receives: an
    audible skip, and that much less in the speaker's own buffer for good.
    Enough of those and the speaker runs dry and stops. So this only drops
    when keeping the audio would be worse:

      * a queue that is deep for a moment is NOT a reason. Capture hands
        audio over in bursts, and a short stall (a wifi retry, the GIL) is
        followed by the speaker reading the backlog straight back out,
        which refills its buffer. The old check dropped on any single
        reading over ~200ms and turned each of those into a skip.
      * a queue that stays at least `standing_ms` deep for a whole
        `window_s` is lag that will never clear itself: trim it.
      * a backlog over `hard_ms` means the speaker stopped reading for so
        long that it has already gone quiet; sending it all late would
        only add that much delay, so skip it at once.

    Feed it the depth left behind after each get(); it answers how many
    chunks to throw away. Zero in normal operation."""

    def __init__(self, chunk_ms, standing_ms=200, window_s=1.0, hard_ms=1000, keep_ms=50):
        self.keep = max(1, int(keep_ms / chunk_ms))
        self.min_standing = max(self.keep + 1, int(standing_ms / chunk_ms))
        self.hard = max(self.min_standing + 1, int(hard_ms / chunk_ms))
        self.window_s = window_s
        self._low = None
        self._window_end = None

    def check(self, depth_left, now):
        if depth_left > self.hard:
            self._low, self._window_end = None, now + self.window_s
            return depth_left - self.keep
        if self._window_end is None:
            self._window_end = now + self.window_s
        self._low = depth_left if self._low is None else min(self._low, depth_left)
        if now < self._window_end:
            return 0
        low, self._low, self._window_end = self._low, None, now + self.window_s
        return low - self.keep if low >= self.min_standing else 0


def render_loop(stop_event, device_substr):
    """Plays the SAME audio back out to one real local speaker (device_substr,
    or '' to auto-pick), held behind by config['local_delay_ms'] milliseconds,
    so it lines up with the (slower) Sonos playback instead of echoing ahead
    of it. One of these runs per entry in config['render_devices'] (see
    restart_render) -- entirely independent of any others, so one device
    failing or being unplugged never affects another still playing, or the
    Sonos streams.

    Opening/writing to the real-speaker WASAPI stream can fail at any
    point -- e.g. "Invalid sample rate" right at app startup if the device
    hasn't finished settling into shared-mode format yet, or a write error
    later if the device sleeps/disconnects. Previously any such exception
    just killed this thread for the rest of the run, so local delayed
    playback silently stayed off unless the user happened to nudge the
    delay slider or device picker (which calls restart_render() and got a
    fresh, usually-successful attempt). Retry here instead, the same
    self-healing pattern used elsewhere in the app (Sonos discovery, the
    stream watchdog)."""
    _register_audio_thread()
    attempt = 0
    while not stop_event.is_set():
        try:
            _render_session(stop_event, device_substr)
            return  # clean stop_event exit
        except _NoRenderDevice:
            with _render_names_lock:
                _current_render_device_names.pop(device_substr, None)
            return
        except Exception as e:
            attempt += 1
            wait = min(2 * attempt, 10)
            with _render_names_lock:
                _current_render_device_names.pop(device_substr, None)
            print(f"[audio] render loop error ({e}); retrying in {wait}s (attempt {attempt})")
            time.sleep(wait)


def _render_session(stop_event, device_substr):
    if device_substr:
        idx, info = find_device_index(device_substr, want_input=False)
    else:
        idx, info = auto_pick_render_device()

    if idx is None:
        if sys.platform.startswith("linux"):
            # at login the sound server or a USB/Bluetooth output can arrive
            # after us: keep retrying (see render_loop) instead of giving up
            raise IOError("no local output device found yet")
        print("[audio] no local render device found; delayed local playback disabled")
        raise _NoRenderDevice()

    # wait for capture_loop to settle sample rate/channels
    time.sleep(0.5)
    capture_rate = config["sample_rate"]
    capture_channels = config["channels"]
    sample_width = config["sample_width"]

    # The capture device (the virtual cable) and this render device (your
    # real speakers) are two different endpoints and can have different
    # native sample rates (e.g. the cable at 44100Hz, real speakers at
    # 48000Hz). Windows' WASAPI flatly refuses to open a shared-mode stream
    # at a rate the device doesn't natively run at ("Invalid sample rate"),
    # so we always open at THIS device's own native rate and resample the
    # audio to match before writing to it.
    render_rate = int(info.get("defaultSampleRate", capture_rate))
    render_channels = min(capture_channels, int(info.get("maxOutputChannels", capture_channels)) or capture_channels)

    # Windows and Linux: float output, so a volume below 100% keeps its
    # resolution (see _levels_to_float_out).
    float_out = pyaudio.BACKEND in ("pyaudiowpatch", "pulse")
    stream = _pa.open(format=pyaudio.paFloat32 if float_out else pyaudio.paInt16,
                       channels=render_channels, rate=render_rate,
                       output=True, output_device_index=idx, frames_per_buffer=CHUNK)
    with _render_names_lock:
        _current_render_device_names[device_substr] = info["name"]
    try:
        host_api_name = _pa.get_host_api_info_by_index(info["hostApi"])["name"]
    except Exception:
        host_api_name = "unknown"
    print(f"[audio] rendering (delayed) to: {info['name']} "
          f"@ {render_rate}Hz x{render_channels}ch (capture is {capture_rate}Hz x{capture_channels}ch) "
          f"[hostApi={host_api_name}]")

    needs_resample = (render_rate != capture_rate)
    needs_downmix = (render_channels == 1 and capture_channels == 2)
    resample_state = None
    eq = _ThreeBandEQ(render_rate, render_channels)

    sid, q = broadcaster.subscribe(maxlen=4000)
    # buffering/delay timing is tracked in terms of the CAPTURE stream's
    # byte rate, since that's the rate audio arrives at from the broadcaster
    bytes_per_ms = capture_rate * capture_channels * sample_width / 1000.0
    buf = bytearray()
    frame_bytes = CHUNK * capture_channels * sample_width
    backlog_guard = _StandingBacklogGuard()
    chunk_ms = CHUNK / float(capture_rate) * 1000.0
    last_catch_up_log = 0.0
    prev_volume = None  # the volume the last chunk ended on, for the ramp

    try:
        while not stop_event.is_set():
            target_bytes = int(bytes_per_ms * effective_delay_ms())
            # Windows' volume keys and taskbar slider control the DEFAULT
            # playback device, which is the virtual cable -- not the speakers
            # this path plays to (those have their own Windows volume,
            # applied after this), so the dashboard needs its own controls
            # for them. Boost then volume are applied (see
            # _apply_local_levels) here, after resampling, right before the
            # device write.
            volume = config.get("local_volume", 1.0) * \
                config.get("local_device_volumes", {}).get(info["name"], 1.0)
            if hush_local:
                volume = 0.0     # sync_measure is listening to Sonos alone
            if info["name"] == _plays_by_itself:
                volume = 0.0     # a second copy here would be an echo
            boost = max(1.0, config.get("local_render_gain", 1.0))
            bass_db = config.get("local_eq_bass_db", 0.0)
            mid_db = config.get("local_eq_mid_db", 0.0)
            treble_db = config.get("local_eq_treble_db", 0.0)
            try:
                chunk = q.get(timeout=1)
            except queue.Empty:
                continue

            # The delay above is held in `buf`, which the loop below always
            # empties down to it -- so the drift guard after this can never
            # see lag that piled up in the QUEUE, which is where it actually
            # collects when the loop falls behind. This is the one that
            # bounds it.
            now = time.monotonic()
            skip = backlog_guard.check(q.qsize(), now)
            if skip:
                for _ in range(skip):
                    try:
                        chunk = q.get_nowait()
                    except queue.Empty:
                        break
                if now - last_catch_up_log > 5:
                    last_catch_up_log = now
                    print(f"[audio] the local speaker path had fallen ~{skip * chunk_ms:.0f}ms behind "
                          f"real time; skipped ahead to catch up")
            buf.extend(chunk)

            # drift guard: if we've drifted more than ~200ms above target
            # (capture outrunning render), trim the excess so the delay
            # doesn't silently grow over a long playback session
            overflow = len(buf) - target_bytes
            if overflow > bytes_per_ms * 200:
                trim = int(overflow - bytes_per_ms * 50)
                trim -= trim % (capture_channels * sample_width)
                if trim > 0:
                    del buf[:trim]

            while len(buf) >= max(target_bytes, 0) + frame_bytes:
                out = bytes(buf[:frame_bytes])
                del buf[:frame_bytes]
                if needs_downmix:
                    out = audioop.tomono(out, sample_width, 0.5, 0.5)
                if needs_resample:
                    out, resample_state = audioop.ratecv(
                        out, sample_width, render_channels,
                        capture_rate, render_rate, resample_state)
                if out and float_out:
                    out = _levels_to_float_out(eq.process_float(out, bass_db, mid_db, treble_db),
                                               volume, boost,
                                               volume if prev_volume is None else prev_volume,
                                               render_channels)
                    prev_volume = volume
                elif out:
                    out = eq.process(out, bass_db, mid_db, treble_db)
                    if out and (volume != 1.0 or boost != 1.0):
                        out = _apply_local_levels(out, volume, boost)
                if out:
                    stream.write(out)
    finally:
        broadcaster.unsubscribe(sid)
        stream.stop_stream()
        stream.close()


_render_sessions = {}  # device_substr -> (stop_event, thread)
_render_lock = threading.Lock()

_capture_stop_event = None
_capture_thread = None
_capture_lock = threading.Lock()


def _active_device_substrs():
    """config['render_devices'], or [''] (auto-pick, exactly today's
    single-device default) when the user hasn't picked anything explicit.
    De-duplicated (order-preserving) -- two identical entries would both
    try to occupy the same _render_sessions key, and the second start
    would silently orphan the first thread instead of ever stopping it."""
    devices = config.get("render_devices") or []
    return list(dict.fromkeys(devices)) if devices else [""]


def _start_render_session(device_substr):
    stop_event = threading.Event()
    thread = threading.Thread(target=render_loop, args=(stop_event, device_substr), daemon=True)
    _render_sessions[device_substr] = (stop_event, thread)
    thread.start()


def _stop_all_render_sessions():
    for stop_event, _ in _render_sessions.values():
        stop_event.set()
    for _, thread in _render_sessions.values():
        thread.join(timeout=3)
    _render_sessions.clear()
    with _render_names_lock:
        _current_render_device_names.clear()


def fold_local_volume_into_windows():
    """Windows: the PC speaker Volume is now the speakers' own Windows
    volume (see windows_audio), no longer a digital volume applied in
    _render_session. A digital volume left below 100% by an older version
    is carried over once, by lowering each speaker's Windows volume by the
    same amount, so nothing gets suddenly louder -- then it's set back to
    100% and left there. If any speaker can't be adjusted the digital
    volume stays as it was (still applied), and this is tried again next
    launch."""
    volume = config.get("local_volume", 1.0)
    if sys.platform != "win32" or pyaudio.BACKEND != "pyaudiowpatch" or volume >= 1.0:
        return
    import windows_audio
    names = []
    for substr in _active_device_substrs():
        idx, info = find_device_index(substr, want_input=False) if substr else auto_pick_render_device()
        if idx is None:
            print(f"[audio] PC speaker volume: '{substr}' isn't available; keeping the "
                  f"{round(volume * 100)}% digital volume for now")
            return
        names.append(info["name"])
    # all or nothing: a speaker lowered in Windows while the digital volume
    # still applies (because another one failed) would be turned down twice
    vols = {n: windows_audio.get_endpoint_volume(n) for n in names}
    missing = [n for n, v in vols.items() if v is None]
    if missing:
        print(f"[audio] PC speaker volume: can't read the Windows volume of {', '.join(missing)}; "
              f"keeping the {round(volume * 100)}% digital volume for now")
        return
    # a device Windows can't turn down keeps the level as PC2Sonos's own
    # volume for that device instead
    device_volumes = dict(config.get("local_device_volumes", {}))
    for name in names:
        if not vols[name].get("adjustable", True):
            device_volumes[name] = device_volumes.get(name, 1.0) * volume
            continue
        ok, detail = windows_audio.fold_gain_into_endpoint(name, volume)
        if not ok:
            print(f"[audio] PC speaker volume: couldn't move {round(volume * 100)}% into "
                  f"{name}'s Windows volume ({detail}); keeping it digital for now")
            return
    config["local_volume"] = 1.0
    config["local_device_volumes"] = device_volumes
    from config import save_config
    save_config(config)
    print(f"[audio] PC speaker volume: moved the {round(volume * 100)}% digital volume into the "
          f"Windows volume of {', '.join(names)}; the dashboard's Volume slider now controls that directly")


def start_audio_engine(stop_event):
    global _capture_stop_event, _capture_thread
    _harden_audio_scheduling()
    try:
        fold_local_volume_into_windows()
    except Exception as e:
        print(f"[audio] PC speaker volume carry-over failed: {e}")
    with _capture_lock:
        _capture_stop_event = threading.Event()
        _capture_thread = threading.Thread(target=capture_loop, args=(_capture_stop_event,), daemon=True)
        _capture_thread.start()

    with _render_lock:
        for substr in _active_device_substrs():
            _start_render_session(substr)


def restart_capture(new_mode=None, new_target_names=None, new_method=None):
    """Stop the current capture thread and start a new one, picking up a
    newly-chosen audio source (whole system vs. one or more selected
    apps) or capture method (Windows loopback vs. the recording device).
    Used by the dashboard's audio-source picker and capture-method switch.

    Whole-system and per-app capture run at different sample rates (see
    per_app_audio.py), and loopback at the cable's own mix rate rather than
    the 44.1kHz Windows converts the recording device to -- so switching
    can change the actual PCM format on the fly. That is handled where the
    new format is actually known, once the new stream is open (see
    _publish_capture_format): it restarts the local render path and the
    Sonos streams only if the format really changed, so a switch between
    two sources with the same format doesn't interrupt anything.

    Also the one place that hands the capture slot back from file playback
    or external-input capture to live audio, since this is the single
    function every "go back to live" path (their own end-of-source hand-
    back, and this function being called directly for an unrelated reason
    like switching Audio source or Capture method while one of them
    happens to be active) ultimately funnels through -- without this, live
    capture had no way to know it needed to evict them first, and a second
    capture thread would start up alongside whichever alternate source was
    still running."""
    import file_playback

    global _capture_stop_event, _capture_thread
    from config import save_config
    if new_mode is not None:
        config["capture_mode"] = new_mode
    if new_target_names is not None:
        config["capture_target_names"] = new_target_names
    if new_method is not None:
        config["capture_method"] = new_method
        config["loopback_silent"] = False  # asked for again: find out afresh
    if new_mode is not None or new_target_names is not None or new_method is not None:
        save_config(config)
    with _source_lock:
        file_playback.stop(resume_capture=False)
        stop_external_input(resume_capture=False)
        with _capture_lock:
            if _capture_stop_event is not None:
                _capture_stop_event.set()
            if _capture_thread is not None:
                _capture_thread.join(timeout=3)
            _capture_stop_event = threading.Event()
            _capture_thread = threading.Thread(target=capture_loop, args=(_capture_stop_event,), daemon=True)
            _capture_thread.start()


_external_status = {"active": False, "device": ""}
_external_stop_event = None
_external_thread = None
_external_lock = threading.Lock()

# Serializes every transition between the three things that can own the
# capture slot -- live capture, file playback, and this external-input
# capture -- so "evict whichever of the others is active, then take over"
# can never interleave across two of them at once (e.g. Play-file and
# Start-external-input arriving as two near-simultaneous dashboard clicks).
_source_lock = threading.Lock()


def _external_input_loop(device_substr, stop_event):
    """Reads a real external input device (e.g. a USB audio interface, a
    mixer, a turntable's USB output) exactly like _read_loop_recording
    already reads the virtual cable's recording side -- that loop doesn't
    care what device it's handed, so it's reused as-is here.

    Every exit -- the device not being found, failing to open, a read
    error, or an explicit stop_event.set() -- funnels through the same
    tail below, so "was this an unrequested exit?" is decided in exactly
    one place instead of once per early-return."""
    stream = None
    try:
        idx, info = find_device_index(device_substr, want_input=True)
        if idx is None:
            raise RuntimeError(f"external input device matching '{device_substr}' not found")
        rate = int(info.get("defaultSampleRate", config["sample_rate"]))
        channels = min(int(info.get("maxInputChannels", 2)), 2)
        stream = _pa.open(format=pyaudio.paInt16, channels=channels, rate=rate,
                           input=True, input_device_index=idx, frames_per_buffer=CHUNK)
        print(f"[audio] capturing external input from: {info['name']} @ {rate}Hz x{channels}ch")
        _publish_capture_format(rate, channels)
        _set_capture_status("external", info["name"], rate, channels)
        with _external_lock:
            _external_status.update(active=True, device=info["name"])
        _read_loop_recording(stream, stop_event)
    except Exception as e:
        print(f"[audio] external input capture failed: {e}")
    finally:
        if stream is not None:
            stream.stop_stream()
            stream.close()
        _set_capture_status()
        with _external_lock:
            _external_status.update(active=False, device="")
    if not stop_event.is_set():
        # Ended on its own -- not found, wouldn't open, or dropped out with
        # read errors -- rather than being told to stop. Hand capture back
        # to the live source automatically instead of leaving Sonos and the
        # local speakers silent.
        restart_capture()


def _stop_external_input_locked():
    """Body of stop_external_input(), for callers that already hold
    _external_lock (start_external_input(), to cleanly replace anything
    already capturing before taking over). Safe to call whether or not a
    thread is actually still running -- joining an already-finished thread
    returns immediately."""
    global _external_stop_event, _external_thread
    if _external_stop_event is not None:
        _external_stop_event.set()
    if _external_thread is not None:
        _external_thread.join(timeout=3)
    _external_stop_event = None
    _external_thread = None


def start_external_input(device_substr):
    """Stops live capture (and any file playback) and captures from
    device_substr instead -- a real input device such as a USB audio
    interface, mixer, or turntable -- through the same broadcaster ->
    Sonos streams -> delayed local speakers pipeline everything else uses.
    Call stop_external_input() to hand capture back to the live source."""
    import file_playback

    global _external_stop_event, _external_thread
    with _source_lock:
        file_playback.stop(resume_capture=False)
        with _external_lock:
            _stop_external_input_locked()
            with _capture_lock:
                if _capture_stop_event is not None:
                    _capture_stop_event.set()
                if _capture_thread is not None:
                    _capture_thread.join(timeout=3)
            _external_stop_event = threading.Event()
            _external_thread = threading.Thread(
                target=_external_input_loop, args=(device_substr, _external_stop_event), daemon=True)
            _external_thread.start()


def stop_external_input(resume_capture=True):
    """Stops external-input capture (no-op if nothing's actually still
    capturing -- checked with is_alive(), not just "is there a thread
    object", since a device that already dropped out on its own leaves a
    finished-but-not-yet-cleared thread behind) and hands capture back to
    the normal live system/app source. resume_capture=False is for callers
    (restart_capture itself) that are about to start live capture anyway,
    so a redundant resume here would just be immediately undone.

    Also safe to call from _external_input_loop's OWN thread (restart_capture(),
    at the natural-end tail there, calls this with resume_capture=False) --
    a thread can't join itself, so that case just clears the bookkeeping
    instead of trying to."""
    global _external_stop_event, _external_thread
    current = threading.current_thread()
    with _external_lock:
        thread = _external_thread
        if thread is current:
            was_active = False
            _external_stop_event = None
            _external_thread = None
        else:
            was_active = thread is not None and thread.is_alive()
            _stop_external_input_locked()
    if was_active and resume_capture:
        restart_capture()


def get_external_input_status():
    with _external_lock:
        return dict(_external_status)


def restart_render(new_devices=None):
    """Stop every current delayed-local-playback thread and start fresh ones
    for config['render_devices'] (or a single auto-picked one if that's
    empty). Used when the dashboard's device picker changes.

    Always a full stop-then-start of every device rather than diffing old
    vs. new lists: this only runs on an explicit user action (checking or
    unchecking a device), never in the playback hot path, so the simplicity
    is worth the moment of silence while it reopens even the devices that
    didn't change."""
    from config import save_config
    if new_devices is not None:
        config["render_devices"] = new_devices
        save_config(config)
    with _render_lock:
        _stop_all_render_sessions()
        for substr in _active_device_substrs():
            _start_render_session(substr)
