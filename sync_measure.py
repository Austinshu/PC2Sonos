"""Measures, with a microphone, how far apart the PC speakers and Sonos
really are in the room, and sets the PC speaker delay so they land together.

Only ever runs when someone presses "Measure with microphone": it listens
for about twenty seconds to whatever is already playing, keeps nothing (the
recording lives in memory and is dropped when the numbers are out), and
plays no test sounds.

How: the microphone's recording is lined up against the audio PC2Sonos is
sending, which shows how long after it was sent each sound was heard. That
is done twice -- once with Sonos muted (only the PC speakers are heard),
once with the PC speakers silenced (only Sonos). The difference between the
two is how far apart they are; the microphone's own delay is in both
readings, so it cancels out.

What reaches the MICROPHONE is what gets lined up. Sound takes about 3 ms
per metre, so a microphone far from where people listen can be off by a few
hundredths of a second; the nudge buttons are for that last bit."""

import threading
import time

import numpy as np

from config import config, save_config, effective_delay_ms

LISTEN_SECONDS = 8.0       # per reading
SETTLE_SECONDS = 1.2       # after muting, before listening
MIN_STRENGTH = 8.0         # an arrival this many times the background is real
MAX_LAG_MS = 4500          # Low bandwidth is ~1.7s behind; leave room
CLOSE_ENOUGH_MS = 25       # inaudible, and within what one reading can tell
RATE = 16000               # analysis rate: plenty for timing, light on memory

_status = {"state": "idle", "step": "", "message": "", "pc_ms": None, "sonos_ms": None,
           "delay_ms": None}
_lock = threading.Lock()
_thread = None


def get_status():
    with _lock:
        return dict(_status)


def _set(**kw):
    with _lock:
        _status.update(kw)


def _to_rate(x, rate):
    if rate == RATE or len(x) == 0:
        return x
    n = int(len(x) * RATE / float(rate))
    return np.interp(np.arange(n) * (rate / float(RATE)), np.arange(len(x)), x)


def arrivals(mic, sent, mic_start, sent_start, rate=RATE, max_lag_ms=MAX_LAG_MS, count=4):
    """[(ms after it was sent, strength)] strongest first: the moments the
    `sent` audio is heard in the `mic` recording. Both are mono float arrays
    at `rate`; *_start are when their first samples were taken (seconds, same
    clock). Strength is how far the arrival stands above the background."""
    if len(mic) < rate or len(sent) < rate:
        return []
    n = 1 << int(np.ceil(np.log2(len(mic) + len(sent))))
    spectrum = np.fft.rfft(mic, n) * np.conj(np.fft.rfft(sent, n))
    freqs = np.fft.rfftfreq(n, 1.0 / rate)
    # flatten the spectrum most of the way: each arrival becomes a sharp
    # spike instead of a smear shaped like the music
    spectrum = spectrum / (np.abs(spectrum) ** 0.7 + 1e-9)
    spectrum[(freqs < 150) | (freqs > 6000)] = 0
    cc = np.abs(np.fft.irfft(spectrum, n))
    lags = np.arange(n)
    lags[lags > n // 2] -= n
    ms = (lags / float(rate) + (mic_start - sent_start)) * 1000.0
    keep = (ms > -100) & (ms < max_lag_ms)
    cc, ms = cc[keep], ms[keep]
    if len(cc) == 0:
        return []
    background = float(np.median(cc)) or 1e-12
    out = []
    cc = cc.copy()
    for _ in range(count):
        k = int(np.argmax(cc))
        out.append((float(ms[k]), float(cc[k] / background)))
        cc[np.abs(ms - ms[k]) < 20] = 0
    return out


def first_arrival(found, min_strength=MIN_STRENGTH):
    """The direct sound: the earliest arrival that is nearly as strong as
    the strongest (echoes off walls come later and are usually weaker), or
    None when nothing stands clear of the background."""
    real = [(ms, s) for ms, s in found if s >= min_strength]
    if not real:
        return None
    top = max(s for _, s in real)
    return min(ms for ms, s in real if s >= 0.6 * top)


def _listen(seconds):
    """Records the microphone and what is being sent, together. Returns
    (mic, sent, mic_start, sent_start) at RATE, mono."""
    import audio_engine as ae
    from party_mode import _find_mic
    idx, info = _find_mic(config.get("party_mic", ""))
    rate = int(info.get("defaultSampleRate", 48000))
    channels = max(1, min(int(info.get("maxInputChannels", 1)), 2))
    block = max(256, rate // 100)
    stream = ae._pa.open(format=ae.pyaudio.paInt16, channels=channels, rate=rate, input=True,
                         input_device_index=idx, frames_per_buffer=block)
    sid, q = ae.broadcaster.subscribe(maxlen=4000)
    mic_chunks, sent_chunks = [], []
    mic_end = sent_end = None
    stop = threading.Event()

    def read_sent():
        nonlocal sent_end
        import queue
        while not stop.is_set():
            try:
                chunk = q.get(timeout=0.2)
            except queue.Empty:
                continue
            sent_end = time.perf_counter()
            sent_chunks.append(chunk)

    reader = threading.Thread(target=read_sent, daemon=True)
    reader.start()
    try:
        until = time.perf_counter() + seconds
        while time.perf_counter() < until:
            data = stream.read(block, exception_on_overflow=False)
            mic_end = time.perf_counter()
            mic_chunks.append(data)
    finally:
        stop.set()
        reader.join(timeout=1)
        ae.broadcaster.unsubscribe(sid)
        try:
            stream.stop_stream()
            stream.close()
        except Exception:
            pass
    mic = np.frombuffer(b"".join(mic_chunks), dtype=np.int16).astype(np.float64)
    mic = mic[:len(mic) // channels * channels].reshape(-1, channels).mean(axis=1)
    in_rate, in_ch = config["sample_rate"], config["channels"]
    sent = np.frombuffer(b"".join(sent_chunks), dtype=np.int16).astype(np.float64)
    sent = sent[:len(sent) // in_ch * in_ch].reshape(-1, in_ch).mean(axis=1)
    if mic_end is None or sent_end is None or len(sent) == 0:
        raise RuntimeError("nothing was recorded")
    mic_start = mic_end - len(mic) / float(rate)
    sent_start = sent_end - len(sent) / float(in_rate)
    return _to_rate(mic, rate), _to_rate(sent, in_rate), mic_start, sent_start, info["name"]


def _heard(seconds=LISTEN_SECONDS, tries=2):
    """When the sent audio is heard at the microphone (ms), or None."""
    for _ in range(tries):
        mic, sent, mic_start, sent_start, _name = _listen(seconds)
        if float(np.sqrt(np.mean(sent ** 2))) < 30:
            raise RuntimeError("Nothing is playing. Start some music and try again.")
        hit = first_arrival(arrivals(mic, sent, mic_start, sent_start))
        if hit is not None:
            return hit
    return None


def new_delay(current_ms, pc_heard_ms, sonos_heard_ms):
    """The delay that makes the PC speakers land with Sonos, given when each
    was heard while the PC speakers were being held back `current_ms`. Two
    readings of the same room differ by a hundredth or two of a second (which
    echo is strongest changes with the music), so a gap under CLOSE_ENOUGH_MS
    is left alone: chasing it would move a good setting about every time
    someone measures."""
    if abs(sonos_heard_ms - pc_heard_ms) < CLOSE_ENOUGH_MS:
        return int(current_ms)
    return int(max(0, min(4000, round((current_ms + sonos_heard_ms - pc_heard_ms) / 5.0) * 5)))


def _run():
    import audio_engine as ae
    from sonos_ctl import speaker_mgr
    was_muted = speaker_mgr.muted
    try:
        if ae.broadcaster.quiet_for() > 2:
            raise RuntimeError("Nothing is playing. Start some music and try again.")
        if not any(s["enabled"] for s in speaker_mgr.list()):
            raise RuntimeError("Switch on a Sonos speaker first.")
        current = effective_delay_ms()
        _set(state="running", step="Listening to your PC speakers (Sonos is muted for a moment)...",
             message="", pc_ms=None, sonos_ms=None, delay_ms=None)
        speaker_mgr.set_muted(True)
        time.sleep(SETTLE_SECONDS)
        pc = _heard()
        speaker_mgr.set_muted(was_muted)
        if pc is None:
            raise RuntimeError("The microphone couldn't hear your PC speakers clearly. Turn them up "
                               "a little, or move the microphone closer, and try again.")
        _set(step="Listening to Sonos (your PC speakers are muted for a moment)...", pc_ms=int(pc))
        ae.hush_local = True
        time.sleep(SETTLE_SECONDS)
        sonos = _heard(LISTEN_SECONDS + 2)
        ae.hush_local = False
        if sonos is None:
            raise RuntimeError("The microphone couldn't hear Sonos clearly. Turn it up a little, "
                               "or move the microphone closer, and try again.")
        delay = new_delay(current, pc, sonos)
        config["local_delay_ms"] = delay
        config["local_delay_auto"] = False
        save_config(config)
        gap = int(round(sonos - pc))
        was = ("and Sonos already land together" if abs(gap) < CLOSE_ENOUGH_MS else
               f"were {abs(gap)} ms {'ahead of' if gap > 0 else 'behind'} Sonos")
        print(f"[sync] microphone measurement: PC speakers heard at {pc:.0f}ms, Sonos at {sonos:.0f}ms "
              f"(delay was {current}ms); delay set to {delay}ms")
        _set(state="done", step="", sonos_ms=int(sonos), delay_ms=delay,
             message=f"Your PC speakers {was}. The delay is {'still' if delay == current else 'now'} {delay} ms.")
    except Exception as e:
        print(f"[sync] microphone measurement failed: {e}")
        _set(state="error", step="", message=str(e))
    finally:
        ae.hush_local = False
        try:
            if speaker_mgr.muted != was_muted:
                speaker_mgr.set_muted(was_muted)
        except Exception:
            pass


def start():
    """Starts a measurement unless one is running. Returns True if started."""
    global _thread
    with _lock:
        if _status["state"] == "running":
            return False
        _status.update(state="running", step="Starting...", message="")
    _thread = threading.Thread(target=_run, daemon=True)
    _thread.start()
    return True
