"""Sonos discovery and control via SoCo."""

import threading
import time
from xml.sax.saxutils import escape

import soco.config as soco_config
from soco import SoCo
from soco.discovery import discover, scan_network

from config import config, save_config

# SoCo's default is 20s. A speaker that's asleep or briefly off-network
# then stalls every code path that touches it for 20s at a time -- and
# with cross-subnet (unicast) discovery there's no multicast "who's
# alive" to prune the dead ones, so this happens routinely. 4s is plenty
# for a speaker that's actually there on the LAN.
soco_config.REQUEST_TIMEOUT = 4.0

# How long a single Sonos stream connection is allowed to run before the
# watchdog silently reconnects it. Our own outgoing queue is bounded to a
# ~200ms drift guard (see webapp.stream_wav), but that says nothing about
# whatever Sonos does internally to a connection that's been open for a
# while -- calibration on a long-running session has measured playback
# delay creeping up well past that (641ms, then 911, 1090, 1270ms on the
# same otherwise-idle system) with no code-side cause, and separately,
# real playback dropouts have been observed to stop recurring right after
# a full app restart. A full restart is the most drastic way to force
# Sonos to open a brand new connection -- periodically forcing that same
# reconnect ourselves gets the same reset without requiring the user to
# actually close and reopen the app.
#
# Each reconnect is about a second of silence, so it must not land in the
# middle of the audio. This was every 10 minutes for a while, on the
# theory that long connections were what caused dropouts; those turned
# out to be bugs of our own (the stream skipping on bursts, the per-app
# mixer running slow), and the "cure" was itself six cut-outs an hour.
# Now: once a connection is RESYNC_QUIET_SECONDS old it is reconnected
# the next time the audio is silent anyway (between tracks, on pause),
# where nobody hears it, and only a connection that never gets such a gap
# is reconnected mid-audio, after RESYNC_INTERVAL_SECONDS.
RESYNC_INTERVAL_SECONDS = 3 * 60 * 60
RESYNC_QUIET_SECONDS = 30 * 60
RESYNC_QUIET_GAP = 1.5  # seconds of silence that count as a gap

# Falling behind. When the Wi-Fi to a speaker hiccups for longer than the
# speaker has audio in hand (about 0.3s, uncompressed), it goes quiet for a
# moment and then carries on from where it stopped -- so from then on it
# plays that much later than before, and no longer lines up with the PC's
# own speakers. Nothing in its transport state shows this; its playback
# position does, by advancing less than the clock. The watchdog measures
# that every SLIP_CHECK_SECONDS and, once a speaker is SLIP_RESYNC_SECONDS
# behind, reconnects it in the next silent gap, which puts it back in step.
# A speaker that hiccuped its way SLIP_FORCE_SECONDS behind is reconnected
# after SLIP_MAX_WAIT_SECONDS even with no gap: by then one more short cut
# is the lesser evil. Slow drift between the two clocks only ever gets the
# silent-gap treatment.
SLIP_CHECK_SECONDS = 20
# Recovery. A speaker whose connection dropped out (webapp's stream loop
# sees it stop receiving) is restarted. Its playback position alone is never
# reason enough: that is read by asking the speaker, and older ones answer
# slowly and unevenly. Why restart:
# a speaker that ran dry keeps stuttering on the old connection, and a
# fresh one plays cleanly. Wait RECOVER_SETTLE_SECONDS after the last sign
# of trouble (restarting into a dead link achieves nothing), and at most
# once per RECOVER_MIN_GAP_SECONDS.
RECOVER_SETTLE_SECONDS = 0.6
RECOVER_MIN_GAP_SECONDS = 12
RECOVER_FORGET_SECONDS = 30
SLIP_RESYNC_SECONDS = 0.2
SLIP_HICCUP_SECONDS = 0.12
SLIP_FORCE_SECONDS = 0.4
SLIP_MAX_WAIT_SECONDS = 300


# A position reading is only used if the tick was pinned down at least this
# tightly. Must stay below SLIP_HICCUP_SECONDS: then no amount of slow
# answering can look like a speaker that stopped playing.
OFFSET_MAX_BLUR_SECONDS = 0.10


def playback_offset(zone, timeout=1.6, poll=0.04, clock=time.monotonic, sleep=time.sleep):
    """(clock time - playback position) taken at the instant the position
    ticks over to a new second, so it is good to a few hundredths rather
    than the position's own one-second steps. It rises by exactly as long
    as the speaker spent not playing. None if the position didn't tick, or
    if the speaker answered too slowly to say when it did."""
    last = None
    last_asked = None
    deadline = clock() + timeout
    while clock() < deadline:
        asked = clock()
        info = zone.avTransport.GetPositionInfo([("InstanceID", 0)])
        now = clock()
        rt = _reltime_to_seconds(info.get("RelTime", ""))
        if rt is None:
            return None
        if last is not None and rt != last:
            # it ticked somewhere between asking last time and hearing now
            return now - rt if now - last_asked <= OFFSET_MAX_BLUR_SECONDS else None
        last, last_asked = rt, asked
        sleep(poll)
    return None


class SlipTracker:
    """How far one speaker's playback has fallen behind since its stream
    started. feed() it playback_offset() readings."""

    def __init__(self):
        self.base = None        # the offset when the stream was fresh
        self.last = None
        self.slip = 0.0         # seconds behind now
        self.hiccups = 0.0      # of that, how much came in sudden jumps
        self.behind_since = None

    def feed(self, offset, now):
        """Returns the size of a fresh hiccup (seconds), else 0."""
        if offset is None:
            return 0.0
        if self.base is None or offset < self.base - 0.5:
            # first reading, or the position started over (someone else
            # restarted the stream): this is the new starting point
            self.__init__()
            self.base = self.last = offset
            return 0.0
        jump = offset - self.last
        self.last = offset
        self.slip = offset - self.base
        hiccup = jump if jump >= SLIP_HICCUP_SECONDS else 0.0
        self.hiccups += hiccup
        if self.slip >= SLIP_RESYNC_SECONDS:
            if self.behind_since is None:
                self.behind_since = now
        else:
            self.behind_since = None
        return hiccup

    def wants_resync(self, now, quiet_for):
        """'gap', 'forced' or ''."""
        if self.behind_since is None:
            return ""
        if quiet_for >= RESYNC_QUIET_GAP:
            return "gap"
        if (self.hiccups >= SLIP_FORCE_SECONDS
                and now - self.behind_since >= SLIP_MAX_WAIT_SECONDS):
            return "forced"
        return ""


def _sweep_lan_for_sonos(timeout=0.4):
    """IPs on this PC's own /24 with Sonos's control port (1400) open.
    Used when multicast discovery comes back empty."""
    import socket
    from concurrent.futures import ThreadPoolExecutor
    try:
        from audio_engine import get_lan_ip
        mine = get_lan_ip()
        prefix = mine.rsplit(".", 1)[0]
    except Exception:
        return []

    def probe(i):
        ip = f"{prefix}.{i}"
        if ip == mine:
            return None
        s = socket.socket()
        s.settimeout(timeout)
        try:
            s.connect((ip, 1400))
            return ip
        except OSError:
            return None
        finally:
            s.close()

    with ThreadPoolExecutor(64) as ex:
        return [ip for ip in ex.map(probe, range(1, 255)) if ip]


def _track_metadata(title):
    """DIDL-Lite metadata for our stream, built explicitly instead of
    relying on SoCo's play_uri(title=...) shortcut.

    That shortcut tags anything it builds as upnp:class
    'object.item.audioItem.audioBroadcast' with a TuneIn service id
    (SA_RINCON65031_) baked in -- i.e. it tells Sonos "this is a TuneIn
    radio station", not real audio from a device on your LAN. That's
    very likely why the Sonos app locks out Bass/Sub EQ while PC Audio
    plays: Sonos restricts tone controls for some broadcast-tagged
    sources. Tagging this as a plain track (musicTrack) with no
    third-party service id instead should make Sonos treat it like
    normal audio, and let EQ controls work just like they do for other
    sources."""
    return (
        '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
        '<item id="1" parentID="0" restricted="1">'
        f"<dc:title>{escape(title)}</dc:title>"
        "<upnp:class>object.item.audioItem.musicTrack</upnp:class>"
        "</item></DIDL-Lite>"
    )


def _current_track_title():
    """Best-effort title for a stream that's about to (re)start --
    Windows' own "Now Playing" info if something's actively playing,
    else the generic fallback. Deliberately only ever read at moments a
    reconnect is ALREADY happening (boot, resync, manual toggle): once a
    Sonos connection is open there's no way to update its title without
    reconnecting (see webapp.stream_wav's WAV header), so this never
    triggers an extra reconnect on its own -- it just makes the
    reconnects that were already going to happen show something real."""
    try:
        from now_playing import get_now_playing
        info = get_now_playing()
        if info and info.get("playing") and info.get("title"):
            return info["title"]
    except Exception:
        pass
    return "PC Audio"


def stream_url(base_url, uid):
    """Where a speaker fetches our stream, in the format the streaming
    quality setting calls for (see webapp.stream_wav)."""
    ext = "mp3" if config.get("sonos_stream_quality") == "compressed" else "wav"
    return f"{base_url}/stream/{uid}.{ext}"


def _reltime_to_seconds(s):
    try:
        h, m, sec = s.split(":")
        return int(h) * 3600 + int(m) * 60 + int(sec)
    except Exception:
        return None


def measure_transport_delay(zone, base_url, uid, settle_seconds=8.0, poll_interval=0.1):
    """Silent alternative to the microphone/test-tone calibration: measures
    how far behind wall-clock time Sonos's OWN reported playback position
    (RelTime, from GetPositionInfo) is, right after telling it to
    (re)start our stream. No test tone, no microphone, no quiet room
    needed -- just the UPnP transport clock the speaker already reports.

    Restarting the stream gives a precisely-known zero point (the instant
    play_uri() returns, on our clock) to measure from. RelTime only has
    1-second resolution, so a single reading has up to ~1s of quantization
    error; polling through several tick-overs and taking the median of
    (wall_clock_at_tick - RelTime_at_tick) across all of them cancels most
    of that out.

    Caveat this doesn't capture: this measures when Sonos's transport
    clock starts counting, which is presumably close to but not
    necessarily bit-for-bit identical to the exact instant sound becomes
    audible (there could be additional internal decode/buffer-priming
    time Sonos doesn't expose over UPnP). Treat the result as a strong,
    repeatable starting point rather than a guaranteed-perfect one.

    Returns delay_ms (int), or None if fewer than 3 ticks were observed
    (e.g. this speaker/content doesn't report RelTime, or the connection
    dropped) -- the caller should treat that as "couldn't measure this
    speaker" rather than trust a near-empty sample."""
    meta = _track_metadata("PC Audio")
    url = stream_url(base_url, uid)
    t0 = time.monotonic()
    try:
        zone.play_uri(url, meta=meta)
    except Exception:
        return None

    last = None
    samples = []
    deadline = time.monotonic() + settle_seconds
    while time.monotonic() < deadline:
        now = time.monotonic()
        try:
            info = zone.avTransport.GetPositionInfo([("InstanceID", 0)])
            rt = _reltime_to_seconds(info.get("RelTime", ""))
        except Exception:
            rt = None
        if rt is not None and rt != last:
            samples.append(now - rt - t0)
            last = rt
        time.sleep(poll_interval)

    if len(samples) < 3:
        return None
    samples.sort()
    mid = len(samples) // 2
    median = samples[mid] if len(samples) % 2 else (samples[mid - 1] + samples[mid]) / 2
    return int(round(median * 1000))


def _effective_zone(zone):
    """The zone that actually accepts transport commands (play_uri, stop)
    for whatever group `zone` currently belongs to.

    Sonos requires those commands to be sent to a group's COORDINATOR --
    SoCo raises SoCoSlaveException if you call zone.play_uri()/zone.stop()
    directly on a different member of a group someone made in the Sonos
    app. Before this, that's exactly what happened: every non-coordinator
    member's checkbox silently did nothing (the exception was caught and
    logged, nothing else). The member was often still audibly playing our
    audio anyway, because grouped speakers all replicate the coordinator's
    stream automatically -- so the actual "off switch" for a whole grouped
    set of speakers was hidden behind whichever one happened to be the
    coordinator, indistinguishable in the dashboard from any other row.
    That's the likely explanation for someone enabling/disabling what
    looked like one speaker and getting (or being unable to stop) audio
    across an entire Sonos group.

    Routing every command through the coordinator instead means toggling
    ANY member of a group in the dashboard now actually starts/stops
    playback for that whole group, matching what the Sonos app itself
    shows as one unit."""
    try:
        group = zone.group
        if group is not None and group.coordinator is not None:
            return group.coordinator
    except Exception:
        pass
    return zone


class SpeakerManager:
    def __init__(self):
        self.speakers = {}   # uid -> soco.SoCo
        self.names = {}      # uid -> str, cached at discovery so list()
                             # never has to make a (possibly hanging)
                             # network call just to render the dashboard
        self.groups = {}     # uid -> [other member names], same reason:
                             # refreshed from the background threads only
        self.streams = {}    # uid -> bool
        self._lock = threading.Lock()
        # uid -> monotonic time of our last automatic restart, so the
        # watchdog can't get into a rapid-fire restart fight with a user
        # who is deliberately stopping playback on the speaker itself
        self._last_auto_restart = {}
        # uid -> monotonic time of the last REAL dropout restart (state
        # went STOPPED/PAUSED unexpectedly) and a running count for this
        # session -- deliberately separate from _last_auto_restart, which
        # also gets touched by the routine periodic resync (see
        # RESYNC_INTERVAL_SECONDS): that's scheduled maintenance, not a
        # problem, and mixing the two into one number would make the
        # dashboard's connection-health display claim a "dropout" every
        # time the healthy, scheduled resync fires. Session-only (not
        # persisted) -- a history that survived a restart would be
        # confusing after the exact kind of restart that's supposed to
        # give you a clean slate.
        self._last_dropout = {}
        self._dropout_count = {}
        self.muted = False  # by us: see set_muted()
        self._stream_began = {}   # uid -> our clock time its current stream's audio starts
        self._slip = {}           # uid -> SlipTracker, see SLIP_CHECK_SECONDS
        self._slip_checked = {}   # uid -> monotonic time of the last reading
        self._stalled = {}        # uid -> (monotonic time of the last sign of trouble, why)
        self._last_recovery = {}  # uid -> monotonic time its stream was last restarted to recover
        self.recoveries = 0
        # see check_soon()
        self.wake = threading.Event()
        self._fast_until = 0.0
        # speakers we've done the boot-time force-start on (or that got
        # a manual dashboard start, which counts)
        self._boot_started = set()
        # speakers we've already logged a query failure for (log noise cap)
        self._warned = set()
        # IPs of speakers we've successfully reached this run, seeded from
        # config but grown as we discover more. Used as extra entry points
        # for the unicast (cross-VLAN) discovery path so that if the one
        # configured seed is down, any other speaker we've seen still gets
        # us back to the whole household.
        # seeded with the speakers reached last run, so a network where
        # multicast discovery finds nothing still gets them within a second
        # or two of launch instead of never (see _discover_zones)
        self._known_ips = {str(i).strip() for i in (config.get("last_known_speaker_ips") or [])
                           if str(i).strip()}
        self._last_sweep = 0.0
        # uid -> "TV" / "another source" while the speaker is playing
        # something other than our stream (set by the watchdog)
        self._other_source = {}
        # set by the dashboard's "Rescan" button (and used to break the
        # discovery loop out of its wait in on_demand mode)
        self.rescan_requested = threading.Event()

    def known_ips(self):
        """A locked snapshot (sorted list) of the speaker IPs reached so
        far this run. `_known_ips` is mutated from the discovery and
        prime paths under `self._lock`; callers here run on other threads
        (get_lan_ip on the watchdog thread, the diagnostics snapshot, the
        next discovery pass), and iterating the set unlocked while it's
        being added to raises 'Set changed size during iteration'."""
        with self._lock:
            return sorted(self._known_ips)

    def _default_enabled_for(self, uid):
        """Whether a newly-seen speaker should start out enabled. The
        configured default speaker always is; everything else follows
        new_speakers_default_enabled (true on a fresh install)."""
        if uid and uid == config.get("default_speaker_uid"):
            return True
        return bool(config.get("new_speakers_default_enabled", True))

    def prime_default_speaker(self):
        """Reach config['default_speaker_ip'] directly and register it,
        so the watchdog can boot-start it without waiting for a discovery
        pass. Returns the uid on success, None otherwise (blank config,
        speaker unreachable, or the IP now answers as a different device).

        Safe to call repeatedly -- it's a no-op once the speaker is
        already known."""
        ip = str(config.get("default_speaker_ip") or "").strip()
        if not ip:
            return None
        # A speaker waking from standby can take longer than the 4s
        # REQUEST_TIMEOUT to answer its first request. Give it a few
        # tries before falling back to normal discovery, otherwise a
        # cold-boot default speaker silently misses the fast-start path.
        zone = uid = None
        for attempt in range(3):
            try:
                zone = SoCo(ip)
                uid = zone.uid
                break
            except Exception as e:
                if attempt == 2:
                    print(f"[sonos] default speaker {ip} not reachable at "
                          f"launch after {attempt + 1} tries: {e}")
                    return None
                time.sleep(2)

        expected = str(config.get("default_speaker_uid") or "").strip()
        if expected and expected != uid:
            print(f"[sonos] {ip} is now {uid}, not the configured default "
                  f"speaker {expected} -- ignoring it, letting discovery take over")
            return None

        name, groups = self._zone_meta(zone)  # network I/O -- keep it off the lock
        with self._lock:
            if not expected:
                config["default_speaker_uid"] = uid
            self._known_ips.add(ip)
            if name:
                self.names[uid] = name
            if groups is not None:
                self.groups[uid] = groups
            self.speakers.setdefault(uid, zone)
            config["speakers"].setdefault(
                uid, {"enabled": True, "volume": 50})["enabled"] = True
        save_config(config)
        print(f"[sonos] default speaker ready at launch: {self.names.get(uid, uid)}")
        return uid

    def _discover_zones(self):
        """The set of Sonos zones to track, from every source that applies
        -- results are UNIONed, not taken from the first that returns
        something (a SoCo set dedupes by uid).

        - SSDP multicast (`discover`): on a flat network this alone is
          complete -- and on a hit `soco.discovery.discover` already
          returns the responder's full `visible_zones`, so a single
          household that meshes across VLANs over SonosNet comes back
          whole here too.
        - Configured `sonos_seed_ips`: always walked when set. A mixed
          setup -- some speakers on the LAN, a separate Sonos system on
          an IoT VLAN reachable only by unicast -- would otherwise never
          find the VLAN speakers once SSDP returns the LAN ones. Reaching
          any one speaker yields its whole household via ZoneGroupTopology.
        - `sonos_scan_cidrs`: a unicast subnet sweep. Last resort (it's
          the expensive one) -- only when nothing else turned anything up.
        - Previously-seen IPs (`known_ips()`): a recovery path, used only
          when SSDP and any configured seeds all came back empty."""
        zones = set()
        try:
            zones |= discover(timeout=5) or set()
        except Exception as e:
            print(f"[sonos] SSDP discovery error: {e}")
        ssdp_found = bool(zones)

        seed_ips = [str(s).strip() for s in (config.get("sonos_seed_ips") or [])
                    if str(s).strip()]
        scan_cidrs = [str(c).strip() for c in (config.get("sonos_scan_cidrs") or [])
                      if str(c).strip()]

        seeds = list(seed_ips)
        if not zones and not seeds:
            seeds = self.known_ips()
        tried = set()
        for ip in seeds:
            if ip in tried:
                continue
            tried.add(ip)
            try:
                device = SoCo(ip)
                # Warm the household's shared ZoneGroupState cache from
                # THIS speaker, which we know we just reached -- otherwise
                # the first .player_name access later might land on a
                # speaker that's currently asleep and stall/return blank.
                _ = device.player_name
                zones |= (device.visible_zones or {device})
            except Exception as e:
                print(f"[sonos] seed speaker {ip} unreachable: {e}")

        if not ssdp_found:
            # Multicast found nothing (routers and Wi-Fi access points often
            # drop it), so look for speakers directly: any device with
            # Sonos's control port open on this PC's own /24. About two
            # seconds, and at most once a minute.
            now = time.monotonic()
            if now - self._last_sweep >= 60:
                self._last_sweep = now
                for ip in _sweep_lan_for_sonos():
                    if ip in tried:
                        continue
                    tried.add(ip)
                    try:
                        device = SoCo(ip)
                        _ = device.player_name
                        zones |= (device.visible_zones or {device})
                    except Exception as e:
                        print(f"[sonos] sweep found {ip} but couldn't talk to it: {e}")

        if scan_cidrs and not zones:
            for cidr in scan_cidrs:
                try:
                    print(f"[sonos] nothing found yet; unicast-scanning {cidr}")
                    zones |= (scan_network(networks_to_scan=[cidr],
                                           multi_household=True) or set())
                except Exception as e:
                    print(f"[sonos] subnet scan of {cidr} failed: {e}")
        return zones

    def rediscover(self):
        """Run a discovery pass and merge the results. Returns True if it
        completed, False if something went wrong along the way (the
        dashboard's rescan routes surface this)."""
        try:
            found = self._discover_zones()
        except Exception as e:
            print(f"[sonos] discovery error: {e}")
            return False

        # Resolve each zone's name + group membership -- which is network
        # I/O, up to a REQUEST_TIMEOUT per unreachable zone -- BEFORE
        # taking self._lock. list() needs that same lock for every
        # /api/speakers poll (every 4s), so doing this under it would let
        # one asleep speaker stall the whole dashboard.
        resolved = []  # (uid, zone, ip, name, groups)
        bonded = []    # uids of a Sub or surround that is part of another speaker
        for zone in found:
            try:
                uid = zone.uid
            except Exception:
                continue
            # A Sub or surround bonded to a room is not a speaker of its own:
            # Sonos hides it, and it plays whatever its room plays. Reaching
            # one directly by its remembered IP used to list it anyway, as a
            # second row for the same room. The two rows then kept taking
            # the room's stream from each other, and every takeover was a
            # cut in the sound.
            try:
                if zone.is_visible is False:
                    bonded.append(uid)
                    continue
            except Exception:
                pass
            try:
                ip = zone.ip_address or ""
            except Exception:
                ip = ""
            name, groups = self._zone_meta(zone)
            resolved.append((uid, zone, ip, name, groups))

        # everything below used to run unguarded -- a single flaky zone
        # (a bad .volume read, a save_config hiccup) would raise straight
        # out of rediscover() and kill the discovery thread for the rest
        # of the run, with no more speakers ever found again and no
        # obvious reason why. Guard it so that can't happen.
        try:
            with self._lock:
                for uid in bonded:
                    # one listed by an earlier version, or since bonded
                    if self.speakers.pop(uid, None) is not None or uid in config["speakers"]:
                        print(f"[sonos] {self.names.get(uid, uid)} is part of another "
                              f"speaker (a bonded Sub or surround); not listing it separately")
                    config["speakers"].pop(uid, None)
                    self.streams.pop(uid, None)
                    self._other_source.pop(uid, None)
                for uid, zone, ip, name, groups in resolved:
                    if ip:
                        self._known_ips.add(ip)
                    if name:
                        self.names[uid] = name
                    if groups is not None:
                        self.groups[uid] = groups
                    config["last_known_speaker_ips"] = sorted(self._known_ips)
                    known = self.speakers.get(uid)
                    # The router gave the speaker a new address: talk to it
                    # there. Only on an answer from the new one (name), so a
                    # stale entry can't take a working speaker's place.
                    if known is not None and name and ip and ip != getattr(known, "ip_address", ip):
                        print(f"[sonos] {name} moved from {known.ip_address} to {ip}")
                        self.speakers[uid] = zone
                    if known is None:
                        self.speakers[uid] = zone
                        if uid not in config["speakers"]:
                            # deliberately NOT reading the speaker's current
                            # real volume here -- this is only the starting
                            # position of OUR dashboard slider, not a change
                            # to the physical speaker (nothing is sent to
                            # the zone until someone actually touches the
                            # slider). 50% is a sane, unsurprising starting
                            # point for every newly-discovered speaker.
                            config["speakers"][uid] = {
                                "enabled": self._default_enabled_for(uid),
                                "volume": 50,
                            }
                        print(f"[sonos] found: {self.names.get(uid, uid)}")
            save_config(config)
        except Exception as e:
            print(f"[sonos] discovery bookkeeping error: {e}")
            return False
        return True

    def _zone_meta(self, zone):
        """(display name, sorted list of visible group-member names) for a
        zone. Makes network calls (player_name / group topology), so this
        must run OUTSIDE self._lock and the caller merges the result in
        afterwards. Returns (None, None) if the zone can't be reached;
        (name, None) if the name resolved but the group didn't."""
        try:
            name = zone.player_name or None
        except Exception:
            return None, None
        try:
            grp = zone.group
            others = []
            for m in (grp.members if grp is not None else []):
                # skip the zone itself and any bonded satellites/subs --
                # those aren't separately-controllable "speakers", they'd
                # just show up as a confusing "grouped with Sub, Sub"
                if m.uid == zone.uid:
                    continue
                try:
                    if not m.is_visible:
                        continue
                except Exception:
                    continue
                if m.player_name:
                    others.append(m.player_name)
            return name, sorted(others)
        except Exception:
            return name, None

    def list(self):
        with self._lock:
            out = []
            for uid, zone in self.speakers.items():
                cfg = config["speakers"].get(uid, {"enabled": True, "volume": 50})
                # Reads cached state ONLY -- nothing here makes a network
                # call. The dashboard polls this every few seconds, and a
                # single asleep/off-network speaker used to make the whole
                # call hang, then 500, on SoCo's request timeout.
                out.append({
                    "uid": uid,
                    "name": self.names.get(uid, uid),
                    "enabled": cfg.get("enabled", True),
                    "volume": cfg.get("volume", 50),
                    "streaming": self.streams.get(uid, False),
                    "other_source": self._other_source.get(uid, ""),
                    "ip": getattr(zone, "ip_address", "") or "",
                    "is_default": uid == config.get("default_speaker_uid"),
                    # surfaced so the dashboard can show "grouped with X, Y"
                    # -- toggling any one of them affects the whole group
                    # (see _effective_zone), so the UI shouldn't imply
                    # otherwise
                    "grouped_with": self.groups.get(uid, []),
                    # connection-health, for the dashboard -- see the
                    # comment on self._last_dropout for why this is kept
                    # separate from the routine periodic resync
                    "dropout_count": self._dropout_count.get(uid, 0),
                    "last_dropout_seconds_ago": (
                        int(time.monotonic() - self._last_dropout[uid])
                        if uid in self._last_dropout else None
                    ),
                })
            return sorted(out, key=lambda s: s["name"])

    def set_enabled(self, uid, enabled, base_url):
        zone = self.speakers.get(uid)
        if not zone:
            return
        config["speakers"].setdefault(uid, {})["enabled"] = enabled
        save_config(config)
        if enabled:
            self.start_stream(uid, zone, base_url)
        else:
            self.stop_stream(uid, zone)

    def set_default_speaker(self, uid):
        """Pin (or, with a falsy uid, clear) the speaker PC2Sonos talks
        to directly at launch. Returns True on success, False if the uid
        isn't a speaker we currently know an IP for."""
        with self._lock:
            if not uid:
                config["default_speaker_ip"] = ""
                config["default_speaker_uid"] = ""
                save_config(config)
                return True
            ip = getattr(self.speakers.get(uid), "ip_address", "") or ""
            if not ip:
                return False
            config["default_speaker_ip"] = ip
            config["default_speaker_uid"] = uid
            config["speakers"].setdefault(
                uid, {"enabled": True, "volume": 50})["enabled"] = True
            save_config(config)
        return True

    def reclaim(self, uid, base_url):
        """Switch a speaker back to PC audio on the user's say-so (it had
        gone to its TV input or another source). False if unknown."""
        with self._lock:
            zone = self.speakers.get(uid)
        if zone is None:
            return False
        self._other_source.pop(uid, None)
        self.start_stream(uid, zone, base_url)
        return True

    def reclaim_all(self, base_url):
        """The dashboard's big button: every switched-on speaker back to PC
        audio, whatever took it over (a TV, another app) -- including one
        that still claims to be playing our stream but has gone quiet.
        Returns the names of the speakers (or groups) now sent the stream."""
        with self._lock:
            items = list(self.speakers.items())
        done, names = set(), []
        for uid, zone in items:
            if not config["speakers"].get(uid, {}).get("enabled", True):
                continue
            try:
                group = _effective_zone(zone).uid
            except Exception as e:
                print(f"[sonos] couldn't reach {self.names.get(uid, uid)}: {e}")
                continue
            self._other_source.pop(uid, None)
            if group in done:
                continue  # grouped speakers share one stream: start it once
            done.add(group)
            if self.start_stream(uid, zone, base_url):
                names.append(self.names.get(uid, uid))
        return names

    def set_muted(self, muted):
        """Mutes or unmutes every switched-on speaker (the stream keeps
        running, so unmuting is instant). Returns the names it reached."""
        with self._lock:
            items = list(self.speakers.items())
        names = []
        for uid, zone in items:
            if not config["speakers"].get(uid, {}).get("enabled", True):
                continue
            try:
                zone.mute = bool(muted)
                names.append(self.names.get(uid, uid))
            except Exception as e:
                print(f"[sonos] couldn't {'mute' if muted else 'unmute'} "
                      f"{self.names.get(uid, uid)}: {e}")
        self.muted = bool(muted)
        return names

    def nudge_volume(self, step):
        """Every switched-on speaker up or down by `step` points."""
        for s in self.list():
            if s["enabled"]:
                self.set_volume(s["uid"], s["volume"] + step)

    def current_preset(self):
        """The speakers that are on right now and their volumes, in the
        shape apply_preset() takes."""
        return {s["uid"]: s["volume"] for s in self.list() if s["enabled"]}

    def apply_preset(self, speakers, base_url):
        """Turns on exactly the speakers in `speakers` (uid -> volume) at
        those volumes, and the rest off. Speakers that aren't on the network
        right now are skipped. Returns the names switched on."""
        names = []
        for s in self.list():
            want = s["uid"] in speakers
            if want:
                self.set_volume(s["uid"], speakers[s["uid"]])
                names.append(s["name"])
            if want != s["enabled"]:
                self.set_enabled(s["uid"], want, base_url)
        return names

    def request_rescan(self):
        """One immediate discovery pass, plus a nudge for the on_demand
        loop (which is otherwise idle). Returns rediscover()'s status."""
        self.rescan_requested.set()
        return self.rediscover()

    def set_volume(self, uid, volume):
        zone = self.speakers.get(uid)
        if not zone:
            return
        volume = max(0, min(100, int(volume)))
        config["speakers"].setdefault(uid, {})["volume"] = volume
        save_config(config)
        try:
            zone.volume = volume
        except Exception as e:
            print(f"[sonos] volume set failed for {uid}: {e}")

    def start_stream(self, uid, zone, base_url):
        self._boot_started.add(uid)
        self._last_auto_restart[uid] = time.monotonic()
        self._slip.pop(uid, None)            # a fresh stream is back in step
        # first reading once it has settled, then every SLIP_CHECK_SECONDS
        self._slip_checked[uid] = time.monotonic() - SLIP_CHECK_SECONDS + 12
        try:
            url = stream_url(base_url, uid)
            _effective_zone(zone).play_uri(url, meta=_track_metadata(_current_track_title()))
            self.streams[uid] = True
            print(f"[sonos] streaming to {self.names.get(uid, uid)}")
            return True
        except Exception as e:
            # never ask the speaker for its name here: if it is unreachable
            # that raises again, and the dashboard's button gets a 500
            print(f"[sonos] failed to start stream on {self.names.get(uid, uid)}: {e}")
            return False

    def stop_all(self):
        """Stop our stream on every speaker it's playing on (quit path)."""
        with self._lock:
            items = [(uid, zone) for uid, zone in self.speakers.items() if self.streams.get(uid)]
        for uid, zone in items:
            self.stop_stream(uid, zone)

    def reconnect_all_streaming(self, base_url):
        """Force every currently-streaming speaker to reconnect and pull a
        fresh WAV header. Needed whenever the actual PCM format changes
        (sample rate/channels) -- e.g. the dashboard switching the capture
        source between whole-system and a single app, which run at
        different rates -- since an already-open Sonos connection has no
        way to learn the format changed mid-stream; it would just keep
        decoding new-format bytes against the old header forever."""
        with self._lock:
            items = [(uid, zone) for uid, zone in self.speakers.items() if self.streams.get(uid)]
        for uid, zone in items:
            self.start_stream(uid, zone, base_url)

    def stop_stream(self, uid, zone):
        try:
            _effective_zone(zone).stop()
        except Exception:
            pass
        self.streams[uid] = False

    def start_all_enabled(self, base_url):
        with self._lock:
            items = list(self.speakers.items())
        for uid, zone in items:
            if config["speakers"].get(uid, {}).get("enabled", True):
                self.start_stream(uid, zone, base_url)

    def measure_delay_ms(self, base_url):
        """Silent (no test tone) calibration: measures each enabled
        speaker's own transport-reported startup latency via
        measure_transport_delay(). Returns {uid: delay_ms} for whichever
        speakers gave a usable reading -- callers take the max across
        enabled speakers as the delay to apply, since matching PC audio
        to the SLOWEST enabled speaker keeps every one of them close to
        in sync rather than just one."""
        with self._lock:
            items = [(uid, zone) for uid, zone in self.speakers.items()
                     if config["speakers"].get(uid, {}).get("enabled", True)]
        results = {}
        for uid, zone in items:
            ms = measure_transport_delay(zone, base_url, uid)
            if ms is not None:
                results[uid] = ms
        return results

    def _check_slip(self, uid, zone, target, base_url, quiet_for):
        """One falling-behind reading for a playing speaker, and the
        reconnect that puts it back in step when it is due."""
        try:
            offset = playback_offset(target)
        except Exception:
            return
        now = time.monotonic()
        tracker = self._slip.setdefault(uid, SlipTracker())
        first = tracker.base is None
        hiccup = tracker.feed(offset, now)
        if first and self.lag_ms(uid) is not None:
            print(f"[sonos] {zone.player_name} plays {self.lag_ms(uid)}ms behind the PC")
        if hiccup:
            import health
            health.note_cutout(uid)
            print(f"[sonos] {zone.player_name} went quiet for about {hiccup * 1000:.0f}ms "
                  f"(its connection hiccuped); it is now {tracker.slip * 1000:.0f}ms behind")
        why = tracker.wants_resync(now, quiet_for)
        if why:
            print(f"[sonos] {zone.player_name} is {tracker.slip * 1000:.0f}ms behind; reconnecting "
                  f"{'in this silent gap' if why == 'gap' else 'now (no silent gap came up)'} "
                  f"to put it back in step")
            self.start_stream(uid, zone, base_url)

    def note_stall(self, uid, why):
        """webapp: `uid`'s speaker just showed a sign of having
        run dry. The watchdog restarts its stream once things settle."""
        first = uid not in self._stalled
        self._stalled[uid] = (time.monotonic(), why)
        if first:
            self.check_soon()

    def recovery_due(self, uid, now):
        """The reason to restart `uid`'s stream now, or ''."""
        stall = self._stalled.get(uid)
        if not stall:
            return ""
        if now - stall[0] > RECOVER_FORGET_SECONDS:
            self._stalled.pop(uid, None)
            return ""
        if (now - stall[0] < RECOVER_SETTLE_SECONDS
                or now - self._last_recovery.get(uid, -1e9) < RECOVER_MIN_GAP_SECONDS):
            return ""
        self._stalled.pop(uid, None)
        self._last_recovery[uid] = now
        self.recoveries += 1
        return stall[1]

    def stream_began(self, uid, addr, when):
        """webapp: a connection for `uid`'s stream started sending audio that
        was captured at `when` (our clock). Only a speaker's own connection
        counts, not the dashboard or a test on this PC."""
        if addr not in ("127.0.0.1", "::1"):
            self._stream_began[uid] = when

    def lag_ms(self, uid):
        """How long after the PC captured a sound the speaker plays it (its
        buffer; the speaker's own electronics add a little more), or None
        before it has been measured."""
        tracker = self._slip.get(uid)
        began = self._stream_began.get(uid)
        if not tracker or tracker.last is None or began is None:
            return None
        return int((tracker.last - began) * 1000)

    def slip_ms(self, uid):
        tracker = self._slip.get(uid)
        return int(tracker.slip * 1000) if tracker else 0

    def check_soon(self):
        """Something just went wrong with a stream (the speaker stopped
        reading it, or hung up): run the watchdog now and keep it quick
        for a while, instead of leaving the room silent until the next
        routine tick finds the speaker stopped."""
        self._fast_until = time.monotonic() + 20
        self.wake.set()

    def wait_for_next_tick(self, stop_event):
        """Sleep until the watchdog should next run: every 8s normally,
        every 2s -- and at once -- after check_soon()."""
        deadline = time.monotonic() + (2 if time.monotonic() < self._fast_until else 8)
        while not stop_event.is_set() and time.monotonic() < deadline:
            if self.wake.wait(0.25):
                self.wake.clear()
                time.sleep(0.5)  # give the speaker a moment to settle on a state
                return

    def watchdog_tick(self, base_url):
        """Self-healing: called every few seconds from main.

        The old behavior only ever sent the stream to a speaker at app
        startup or on a dashboard toggle -- so any time Sonos dropped the
        connection (wifi blip, PC sleep, user briefly switching sources,
        Sonos deciding a silent stream is over), playback silently died
        until a human noticed and re-toggled. This checks each enabled
        speaker's actual transport state and:

          * our stream loaded but STOPPED  -> restart it (at most once
            per 45s per speaker, so a user deliberately hitting stop on
            the speaker doesn't have to fight us more than once a
            minute -- turning the speaker off in the dashboard stops
            the restarts entirely)
          * a different source loaded      -> leave it alone (the user
            chose it); just reflect "idle" in the dashboard
          * our stream PLAYING             -> reflect "streaming", and
            silently reconnect it once RESYNC_INTERVAL_SECONDS have
            passed since it last (re)started, to reset whatever sync
            drift a long-lived connection accumulates on Sonos's side

        Speakers grouped in the Sonos app share one coordinator and so one
        stream, which carries the uid of whichever member started it.
        Any of our speakers' streams therefore counts as ours, and each
        group is acted on once per tick: the other members just mirror
        the result.
        """
        with self._lock:
            items = list(self.speakers.items())
        handled = {}  # coordinator uid -> the member that acted for its group
        for uid, zone in items:
            if not config["speakers"].get(uid, {}).get("enabled", True):
                continue
            try:
                # query the COORDINATOR's transport, not this zone's own --
                # a grouped, non-coordinator member mirrors the group's
                # playback but reports its own CurrentURI as a pointer back
                # to the coordinator (x-rincon:...), not our stream URL, so
                # checking against this zone directly would never see "ours"
                target = _effective_zone(zone)
                group_key = target.uid
                leader = handled.get(group_key)
                if leader is not None:
                    self._boot_started.add(uid)
                    self.streams[uid] = self.streams.get(leader, False)
                    if leader in self._other_source:
                        self._other_source[uid] = self._other_source[leader]
                    else:
                        self._other_source.pop(uid, None)
                    continue
                uri = target.avTransport.GetMediaInfo([("InstanceID", 0)]).get("CurrentURI") or ""
                ours = any(f"/stream/{known}." in uri for known, _ in items)
                state = target.get_current_transport_info().get("current_transport_state", "")
            except Exception as e:
                # speaker unreachable / query failed; try again next tick
                if uid not in self._warned:
                    self._warned.add(uid)
                    print(f"[sonos] watchdog: can't query {getattr(zone, 'player_name', uid)}: {e}")
                continue
            handled[group_key] = uid

            if uid not in self._boot_started:
                # first time we've seen this speaker since the app
                # launched (covers Windows startup): claim it for PC
                # audio -- unless it's actively PLAYING something the
                # user chose, in which case leave that alone
                self._boot_started.add(uid)
                if ours or state != "PLAYING":
                    print(f"[sonos] boot-start: sending stream to {zone.player_name}")
                    self.start_stream(uid, zone, base_url)
                    continue

            if ours:
                self._other_source.pop(uid, None)
            if ours and state == "PLAYING":
                self.streams[uid] = True
                now = time.monotonic()
                age = now - self._last_auto_restart.get(uid, 0)
                from audio_engine import broadcaster
                in_a_gap = (age >= RESYNC_QUIET_SECONDS
                            and broadcaster.quiet_for() >= RESYNC_QUIET_GAP)
                recover = self.recovery_due(uid, now)
                if recover:
                    import health
                    health.note_cutout(uid)
                    print(f"[sonos] recovery: {zone.player_name}'s connection dropped out ({recover}); "
                          f"restarting its stream so it plays cleanly again")
                    self.start_stream(uid, zone, base_url)
                elif in_a_gap or age >= RESYNC_INTERVAL_SECONDS:
                    print(f"[sonos] watchdog: periodic resync for {zone.player_name} "
                          f"({'during a silent gap' if in_a_gap else 'no silent gap came up'}; "
                          f"reconnecting to reset any Sonos-side sync drift "
                          f"from the long-running connection)")
                    self.start_stream(uid, zone, base_url)
                elif now - self._slip_checked.get(uid, 0) >= SLIP_CHECK_SECONDS:
                    self._slip_checked[uid] = now
                    self._check_slip(uid, zone, target, base_url, broadcaster.quiet_for())
            elif ours:
                self.streams[uid] = False
                now = time.monotonic()
                if now - self._last_auto_restart.get(uid, 0) >= 45:
                    self._last_auto_restart[uid] = now
                    self._last_dropout[uid] = now
                    self._dropout_count[uid] = self._dropout_count.get(uid, 0) + 1
                    import health
                    health.note_cutout(uid)
                    print(f"[sonos] watchdog: {zone.player_name} stopped "
                          f"(state={state}); restarting stream")
                    self.start_stream(uid, zone, base_url)
            else:
                # something else is loaded on this speaker. A soundbar (Ray,
                # Beam, Arc...) takes its TV input by itself whenever the TV
                # sends sound, which looks identical to the user choosing
                # it, so we never fight it -- but we do record what it is,
                # so the dashboard can say so and offer a one-click return.
                self.streams[uid] = False
                self._other_source[uid] = ("TV" if uri.startswith("x-sonos-htastream")
                                           else "another source")


speaker_mgr = SpeakerManager()
