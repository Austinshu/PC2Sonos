"""The audio device layer, chosen per platform behind one PyAudio-shaped
interface so audio_engine.py and calibration.py don't need to know
which OS they're on.

  * Windows: pyaudiowpatch (PyAudio with the WASAPI loopback patches
    this project has always used). Re-exported unchanged.
  * Linux (Debian/Ubuntu): linux_audio.py, the same surface over the
    PulseAudio/PipeWire server's own tools.

Only the methods actually used elsewhere exist in linux_audio.py, on
purpose, so a new PyAudio call added to audio_engine.py fails loudly there
instead of silently doing nothing.
"""

import sys

try:
    import pyaudiowpatch as _pa  # Windows (or the test harness's stub)
except ImportError:
    _pa = None

if _pa is not None:
    BACKEND = "pyaudiowpatch"
    PyAudio = _pa.PyAudio
    paInt16 = _pa.paInt16
    paFloat32 = _pa.paFloat32
    paWASAPI = _pa.paWASAPI
elif sys.platform.startswith("linux"):
    from linux_audio import PyAudio, paInt16, paFloat32, paWASAPI  # noqa: F401

    BACKEND = "pulse"
else:
    raise ImportError("PC2Sonos runs on Windows and Linux (Debian/Ubuntu) only")
