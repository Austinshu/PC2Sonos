"""Sounds PC2Sonos makes itself: the welcome chime and the setup test sound.
Synthesized here, so nothing is shipped, downloaded or licensed."""

import numpy as np


def _note(rate, hz, seconds, amp):
    t = np.arange(int(rate * seconds)) / rate
    # a soft bell: the note, a quieter octave and fifth above it, dying away
    tone = (np.sin(2 * np.pi * hz * t)
            + 0.35 * np.sin(2 * np.pi * hz * 2 * t)
            + 0.15 * np.sin(2 * np.pi * hz * 3 * t))
    env = np.exp(-t * 3.2) * np.minimum(1.0, t / 0.012)  # 12ms fade-in: no click
    return tone * env * amp


def chime(rate, channels, notes=(523.25, 659.25, 783.99, 1046.5), gap=0.16, amp=0.16):
    """A short rising chime as 16-bit PCM in the given format. About -16dBFS
    at its loudest, so it is never the loudest thing in the room."""
    tail = 1.6
    total = int(rate * (gap * (len(notes) - 1) + tail))
    out = np.zeros(total)
    for i, hz in enumerate(notes):
        n = _note(rate, hz, tail, amp)
        start = int(rate * gap * i)
        out[start:start + len(n)] += n[:total - start]
    pcm = np.clip(out * 32767, -32768, 32767).astype(np.int16)
    return np.repeat(pcm[:, None], channels, axis=1).tobytes()


def play_chime(short=False):
    """Plays the chime on Sonos and the PC speakers, over whatever is
    playing. Returns its length in seconds."""
    from audio_engine import broadcaster
    from config import config
    rate, channels = config["sample_rate"], config["channels"]
    pcm = chime(rate, channels, notes=(659.25, 987.77) if short else (523.25, 659.25, 783.99, 1046.5))
    broadcaster.play_over(pcm)
    return len(pcm) / (rate * channels * 2)
