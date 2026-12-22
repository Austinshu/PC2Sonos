"""The numbers the dashboard's astral screen dances to: what the music is
doing right now, as a handful of frequency bands.

Worked out from the audio already passing through PC2Sonos -- nothing is
recorded and nothing extra is captured."""

import numpy as np

BANDS = 16
_LOW_HZ, _HIGH_HZ = 40.0, 12000.0
_WINDOW = 2048


def band_edges(rate, bands=BANDS):
    """Band boundaries in Hz, evenly spaced by pitch (as hearing is)."""
    high = min(_HIGH_HZ, rate / 2.0 * 0.95)
    return [_LOW_HZ * (high / _LOW_HZ) ** (i / float(bands)) for i in range(bands + 1)]


def spectrum(pcm, rate, channels, bands=BANDS):
    """{"level": 0..1, "bands": [0..1] * bands} for 16-bit PCM. Silence, or
    too little audio to tell, is all zeros."""
    quiet = {"level": 0.0, "bands": [0.0] * bands}
    if not pcm or channels < 1:
        return quiet
    x = np.frombuffer(pcm, dtype=np.int16)
    x = x[:len(x) // channels * channels].reshape(-1, channels).mean(axis=1)
    if len(x) < 256:
        return quiet
    x = x[-_WINDOW:] / 32768.0
    rms = float(np.sqrt(np.mean(x * x)))
    if rms < 1e-4:
        return quiet
    mags = np.abs(np.fft.rfft(x * np.hanning(len(x)))) / (len(x) / 4.0)
    freqs = np.fft.rfftfreq(len(x), 1.0 / rate)
    edges = band_edges(rate, bands)
    out = []
    for lo, hi in zip(edges, edges[1:]):
        sel = (freqs >= lo) & (freqs < hi)
        peak = float(mags[sel].max()) if sel.any() else 0.0
        # -60 dB .. 0 dB -> 0 .. 1
        out.append(round(max(0.0, min(1.0, (20.0 * np.log10(peak + 1e-9) + 60.0) / 60.0)), 3))
    level = max(0.0, min(1.0, (20.0 * np.log10(rms) + 50.0) / 50.0))
    return {"level": round(level, 3), "bands": out}


def now(broadcaster, config):
    rate, channels = config["sample_rate"], config["channels"]
    pcm = broadcaster.recent(_WINDOW / float(rate) + 0.01, rate * channels * config["sample_width"])
    return spectrum(pcm, rate, channels)
