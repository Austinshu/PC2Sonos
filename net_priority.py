"""Gives the stream to a Sonos speaker priority on the network.

Two things, both free of extra delay:

* TCP_NODELAY -- send each piece of audio the moment it is ready, rather
  than letting Windows hold the tail of it back to batch with the next.
* A "this is audio" mark on every packet (Windows' qWAVE API). Routers with
  WMM -- nearly all of them -- put marked packets in the Wi-Fi fast lane,
  ahead of downloads and other bulk traffic, which is exactly where a
  speaker on a busy 2.4GHz network needs them. A router that ignores the
  mark just treats them as before.

Everything here is best-effort: any failure leaves the stream as it was."""

import socket
import sys

_qos_handle = None
_qos_failed = False


def _handle():
    global _qos_handle, _qos_failed
    if _qos_handle is not None or _qos_failed:
        return _qos_handle
    try:
        import ctypes
        from ctypes import wintypes

        class QOS_VERSION(ctypes.Structure):
            _fields_ = [("MajorVersion", wintypes.USHORT), ("MinorVersion", wintypes.USHORT)]

        qwave = ctypes.WinDLL("qwave", use_last_error=True)
        handle = wintypes.HANDLE()
        if not qwave.QOSCreateHandle(ctypes.byref(QOS_VERSION(1, 0)), ctypes.byref(handle)):
            raise OSError(ctypes.get_last_error())
        _qos_handle = (qwave, handle)
    except Exception as e:
        _qos_failed = True
        print(f"[net] can't mark the stream as audio for the network ({e}); carrying on without")
    return _qos_handle


def prioritize(sock):
    """Call once per speaker connection. Returns what was applied, for the log."""
    applied = []
    if sock is None:
        return applied
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        applied.append("no-delay")
    except Exception:
        pass
    if sys.platform != "win32":
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xA0)   # CS5: audio/video
            applied.append("audio mark")
        except Exception:
            pass
        return applied
    got = _handle()
    if got:
        try:
            import ctypes
            from ctypes import wintypes
            qwave, handle = got
            flow = wintypes.DWORD(0)
            QOS_TRAFFIC_TYPE_AUDIOVIDEO, QOS_NON_ADAPTIVE_FLOW = 2, 2
            qwave.QOSAddSocketToFlow.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_void_p,
                                                 ctypes.c_int, wintypes.DWORD,
                                                 ctypes.POINTER(wintypes.DWORD)]
            if qwave.QOSAddSocketToFlow(handle, sock.fileno(), None, QOS_TRAFFIC_TYPE_AUDIOVIDEO,
                                        QOS_NON_ADAPTIVE_FLOW, ctypes.byref(flow)):
                applied.append("audio mark")
        except Exception:
            pass
    return applied


def tcp_info(sock):
    """What Windows knows about a speaker's connection right now:
    {"in_flight": bytes sent that the speaker hasn't confirmed receiving,
     "timeouts": times the connection stalled outright, "rtt_ms": ...}
    or None where that isn't available (not Windows, old Windows, closed)."""
    if sys.platform != "win32" or sock is None:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class TCP_INFO_v0(ctypes.Structure):
            _fields_ = [("State", ctypes.c_int), ("Mss", wintypes.ULONG),
                        ("ConnectionTimeMs", ctypes.c_uint64), ("TimestampsEnabled", ctypes.c_ubyte),
                        ("RttUs", wintypes.ULONG), ("MinRttUs", wintypes.ULONG),
                        ("BytesInFlight", wintypes.ULONG), ("Cwnd", wintypes.ULONG),
                        ("SndWnd", wintypes.ULONG), ("RcvWnd", wintypes.ULONG),
                        ("RcvBuf", wintypes.ULONG), ("BytesOut", ctypes.c_uint64),
                        ("BytesIn", ctypes.c_uint64), ("BytesReordered", wintypes.ULONG),
                        ("BytesRetrans", wintypes.ULONG), ("FastRetrans", wintypes.ULONG),
                        ("DupAcksIn", wintypes.ULONG), ("TimeoutEpisodes", wintypes.ULONG),
                        ("SynRetrans", ctypes.c_ubyte)]

        ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
        ws2.WSAIoctl.argtypes = [ctypes.c_size_t, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                 ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                 ctypes.c_void_p, ctypes.c_void_p]
        SIO_TCP_INFO = 0xD8000027
        version, info, got = wintypes.DWORD(0), TCP_INFO_v0(), wintypes.DWORD(0)
        if ws2.WSAIoctl(sock.fileno(), SIO_TCP_INFO, ctypes.byref(version), ctypes.sizeof(version),
                        ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(got), None, None) != 0:
            return None
        return {"in_flight": int(info.BytesInFlight), "timeouts": int(info.TimeoutEpisodes),
                "rtt_ms": info.RttUs / 1000.0, "retrans": int(info.BytesRetrans),
                "sent": int(info.BytesOut)}
    except Exception:
        return None


class StallWatch:
    """Decides, from tcp_info() readings, when a speaker's connection has
    dropped out: the speaker is `short_seconds` of audio short of what has
    been sent (it stopped receiving), or the connection timed out outright.
    Uncompressed, a speaker holds about a tenth of a second, so either one
    means it ran dry -- and a speaker that ran dry tends to stutter from
    then on until its stream is restarted."""

    def __init__(self, bytes_per_second, short_seconds=0.3):
        self.limit = int(bytes_per_second * short_seconds) if bytes_per_second else 0
        self.timeouts = None

    def feed(self, info):
        """'' or a few words saying what happened."""
        if not info:
            return ""
        why = ""
        if self.timeouts is not None and info["timeouts"] > self.timeouts:
            why = "its connection stalled"
        elif self.limit and info["in_flight"] >= self.limit:
            why = f"it stopped receiving ({info['in_flight'] // 1024} KB waiting)"
        self.timeouts = info["timeouts"]
        return why
