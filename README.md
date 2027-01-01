# PC2Sonos

<img alt="Windows" title="Windows 10 or newer" src="https://img.shields.io/badge/Windows-10%2B-0078D6?logo=windows&logoColor=white">
<img alt="Linux" title="Debian 12 or newer, Ubuntu 22.04 or newer" src="https://img.shields.io/badge/Debian%20%7C%20Ubuntu-supported-A81D33?logo=linux&logoColor=white">

PC2Sonos plays your computer's audio on your Sonos speakers, in sync with
your computer's own speakers. It's free, runs entirely on your machine, and
starts by itself when you log in.

Sonos speakers always play a second or two behind whatever sends them
audio. That's built into Sonos so a group of speakers stays in step, and no
software can remove it. So if your PC speakers and your Sonos play together,
you hear everything twice. In that case play through Sonos only, or hold the
PC speakers back by setting `"local_delay_ms"` in `config.json` and
restarting PC2Sonos.

**macOS isn't supported.** PC2Sonos is a Windows program, with Debian and
Ubuntu support too, and I can't maintain a Mac version. Someone else is very
welcome to take that on.

## What it does

- Finds every Sonos speaker on your network by itself, and streams to
  whichever ones you turn on, each with its own volume.
- Can also play to your PC's own speakers or headphones (more than one at
  once if you like).
- Streams the whole system, just the apps you pick, or for a while an
  audio file or a device plugged into the PC.
- Has a dashboard in its own window (or any browser, at
  `http://127.0.0.1:5757`) showing what's playing where and a live level
  meter.
- Recovers by itself: when Wi-Fi drops out and a speaker starts to
  stutter, PC2Sonos notices and restarts that speaker's stream.
- Checks its own setup and fixes most problems with one click.
- Has presets (speakers and volumes you switch between), keyboard
  shortcuts, and can mute Sonos while you're on a call.
- Includes a sleep timer, a scale-everything volume control, a PC speaker
  EQ and boost, and a low-bandwidth mode for a Sonos on weak Wi-Fi.
- Never uses your microphone on Windows unless you ask it to measure the
  sync (see below).
- Needs no account and sends no telemetry. The only thing it sends anywhere
  is one check per launch for a newer version.

## Install

**Windows 10 or newer:** download `PC2Sonos-Setup.exe` from the
[latest release](https://github.com/Austinshu/PC2Sonos/releases/latest)
and run it. It installs the free VB-Audio Virtual Cable, sets it as your
default playback device, adds the firewall rules Sonos needs, and starts
PC2Sonos. Uninstall it from Settings > Apps like anything else.

**Debian 12+ or Ubuntu 22.04+:** there's no package yet; install from
source:

```bash
git clone https://github.com/Austinshu/PC2Sonos.git && cd PC2Sonos
./install.sh
```

See [Debian and Ubuntu](#debian-and-ubuntu).

Then open the dashboard, turn on the Sonos speakers you want, play
something. That's the whole setup. From then on
PC2Sonos starts quietly at login, in the system tray.

What's new in each version is on the
[Releases](https://github.com/Austinshu/PC2Sonos/releases) page.

## Using it

**PC speaker volume.** On Windows, each PC speaker you tick gets its own
Volume slider in the PC speaker output card, so headphones and desk speakers
can sit at different levels. Each one is that device's own Windows volume,
the same setting as in Settings > System > Sound. It's on the dashboard
because Windows' volume keys can't reach your speakers while PC2Sonos runs;
they control the virtual cable instead. A few headsets report a volume that
Windows can't change (only their own knob does); for those, the slider is
PC2Sonos's own volume for that device. On Linux it's one PC2Sonos
volume for the computer's speakers. Sonos speakers have their own volume
sliders.

**Boost and EQ (Advanced).** If a speaker is still too quiet at full
volume, as a passive speaker on an aux input can be, there's a boost of up
to 500%, plus a bass/mid/treble EQ of up to &plusmn;24dB. Both affect only
the PC speakers and soft-limit instead of clipping. The defaults (100%
boost, 0dB EQ) are what we recommend: pushing either far enough can damage
small speakers or amps over time. That's why nothing else on the dashboard,
including the scale-everything slider, can change the boost.

**Scale everything together.** The slider at the top of the Sonos card
turns every enabled Sonos speaker and your PC speakers up or down together.
Drag it back to 100% and everything returns to exactly where it was. Each
speaker stops at its own 100% maximum, and the boost is never changed by it.

**Stream only some apps (Windows).** Under **Audio source**, click
**Refresh** and tick the apps you want on Sonos; everything else stays off
it. This needs Windows 10 21H2 or newer, and copy-protected playback can't
be captured this way. If a ticked app is silent, use "Whole system".

**Sleep timer.** Pick 15 to 90 minutes and press Start. Every streaming
Sonos speaker turns off when it runs out. Your PC speakers aren't affected.

**Sync with PC speakers.** Sonos plays a moment after your PC. On
automatic, PC2Sonos adds no delay to your PC speakers for uncompressed
sound (0 ms) and holds them back about 1.5 seconds for Low bandwidth. If you
hear an echo, press the button for whichever you hear first, or press **Measure
with microphone**: with music playing, it listens to your PC speakers and
then to Sonos and sets the delay itself. It times what reaches the
microphone, so it's most accurate with the microphone near where you sit;
sound travels about 3 ms per metre, so a microphone across the room can be
off by a few hundredths of a second.

**Check my setup.** The card at the top of the dashboard checks the sound
path on your PC, each speaker's connection, and whether something else
took a speaker over. Anything it can fix gets a button.

**Presets.** Set your speakers and volumes how you like them, type a name
and press **Save current**. **Use** switches back to that line-up later;
so does the tray menu, or a keyboard shortcut you give the preset.

**Shortcuts and calls (Windows).** In **Shortcuts & automation** you can
turn on keyboard shortcuts that work from any program (mute, take the
speakers back, volume up and down), let your keyboard's volume keys control
Sonos, and have Sonos mute itself while a call app is using your microphone.
PC2Sonos sees only *that* an app has the microphone open, which Windows
records; it never opens the microphone itself for this.

**When Wi-Fi drops out.** Uncompressed sound leaves a speaker with only
about a tenth of a second in hand, so a Wi-Fi dropout is audible, and a
speaker that ran dry can keep stuttering afterwards. PC2Sonos watches each
speaker's connection, and when it drops out it restarts that speaker's
stream as soon as data flows again (a second or two of silence, then clean
sound). If a speaker keeps cutting out, a banner offers Low bandwidth.

**Low bandwidth.** PC2Sonos sends Sonos **Low bandwidth** sound (MP3,
256 kbps) by default: it is the least likely to cut out on weak or busy
Wi-Fi. Sonos plays about 1.5 seconds behind the PC, and on automatic your PC
speakers are held back to match, so sound carries on briefly after you pause.
**Uncompressed** has a much shorter delay and needs a strong connection.
Choose it in the Sonos streaming quality card. Your PC speakers always get
the full, uncompressed sound.

**Faster start after a reboot.** Click the **&#9733;** next to the speaker
you use most to make it the default. PC2Sonos then connects to it straight
away at login instead of waiting 15 to 20 seconds for a network scan. Give
that speaker a fixed address (a DHCP reservation) in your router. In
`config.json`, `"discovery_mode": "on_demand"` stops the repeating
background scan, and `"new_speakers_default_enabled": false` keeps newly
found speakers off until you turn them on.

**Speakers on another subnet or IoT VLAN.** If your Sonos speakers don't
show up because they're on a separate network, type one speaker's IP
address under "Speakers not showing up?" on the dashboard. PC2Sonos
reaches it directly and finds the rest from it.

**Password.** The dashboard has no password by default. To add one, put it
on the first line of a file called `dashboard_password.txt` in the
PC2Sonos data folder (`%ProgramData%\PC2Sonos` on Windows,
`~/.config/PC2Sonos` on Linux). This keeps housemates and guests out, but it isn't strong security: it's sent over plain HTTP,
and the audio stream itself stays open because Sonos can't log in.

**Other websites.** With or without a password, the dashboard refuses
changes sent from other websites, and answers only to an IP address, this
computer's name or a local-network name such as `.local` or `.lan`. If you
open it by some other name and get "doesn't answer to this host name", add
that name to `"dashboard_hostnames"` in `config.json`.

## Does PC2Sonos use your microphone?

**On Windows, no.** PC2Sonos reads your audio by *loopback* from the
virtual cable's playback side, which Windows doesn't count as microphone
access. So it isn't listed under Privacy > Microphone and the mic indicator
stays off. The cable only ever carries your PC's own audio, never your room
or your voice. The one exception is if loopback can't be used
(the cable is missing its loopback device or is set to surround) or you
chose **Recording device** under Advanced > Capture method. Then PC2Sonos
reads the cable's recording side, which Windows labels a microphone, and
the dashboard tells you so.

On a few PCs, loopback of the cable returns only silence even while programs
are playing into it. PC2Sonos notices this after a few seconds and captures
every program's audio directly instead (Windows' "process loopback", also not
microphone access). That includes programs set to play to a device other than
the cable.

The exceptions are things you switch on yourself: Party Mode, and
**Measure with microphone** in the Sync card. That one listens for about
twenty seconds to the music already playing, to time your PC speakers
against Sonos. Nothing is recorded to disk or sent anywhere.

**On Linux, no.** PC2Sonos records the *monitor* of its own virtual output,
which only carries what your computer is playing. Some desktops show a
recording indicator for it. A microphone is only opened if you turn on Party
Mode or pick one as a source.

## Debian and Ubuntu

PC2Sonos works with PulseAudio and with PipeWire (the default on current
Debian and Ubuntu desktops). It needs no virtual-cable driver: while it runs
it adds a virtual output named **PC2Sonos**, makes it the default, captures
what plays into it and sends the delayed copy to the output you were using
before. Quitting puts your default output back.

`./install.sh` installs `pulseaudio-utils` and `python3-venv` with apt, sets
up a virtualenv in the folder, adds PC2Sonos to the applications menu and
starts it at login. `./uninstall.sh` reverses it. PC2Sonos runs from the
folder you cloned, so keep it.

- **Stopping it:** use Quit in the tray icon, or
  `pkill -TERM -f PC2Sonos/main.py`. Not every desktop shows a tray icon
  (GNOME needs the AppIndicator extension, which Ubuntu includes); the
  dashboard at `http://127.0.0.1:5757` works either way.
- **Updating:** `git pull && ./install.sh`.
- **Firewall:** if you turned on `ufw`, allow your home network in, or Sonos
  can't fetch the audio: `sudo ufw allow from 192.168.1.0/24 to any port 5757
  proto tcp`, and `sudo ufw allow from 192.168.1.0/24 proto udp` so speakers
  are found (use your own network's range).
- **Not yet on Linux:** streaming only some apps, and the "now playing" line.

Linux support is new and has been tested on virtual sound devices only, so
reports from real hardware are very welcome.

## Running from source on Windows

For working on PC2Sonos itself:

1. Install [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) and set
   **CABLE Input (VB-Audio Virtual Cable)** as your default playback
   device.
2. Run `./install.ps1` in PowerShell from this folder. It needs Python 3.10
   or newer, installs the dependencies, builds `PC2Sonos.exe`, adds a
   Startup shortcut and launches it.

`build_installer.ps1` builds `PC2Sonos-Setup.exe`, the one-download
installer that bundles VB-Audio Virtual Cable and the uninstaller.
`test_logic.py` and `test_linux.py` run without audio
hardware or a Sonos. `test_linux_live.py` runs against a real
PulseAudio/PipeWire server and changes its default output while it runs; CI
uses it.

## Support

PC2Sonos is free, with nothing held back behind a payment. If it's useful
to you, the dashboard has an optional, pay-what-you-want "Support this
project" link, and a small reminder pops up at most once a week (never
again if you say you've donated).

## Credits and third-party software

PC2Sonos bundles, unmodified, **VB-CABLE**, a virtual audio driver made and
owned by **VB-Audio Software / Vincent Burel** (https://vb-audio.com/Cable/).
It isn't open source; it's donationware, distributed here under VB-Audio's
terms for bundling it with free or commercial applications, which ask that
you can see it's VB-Audio's product and know you're free to donate for it.
If PC2Sonos is useful to you, please consider donating to VB-Audio too.

PC2Sonos's own capture, streaming and calibration code was written from
scratch and doesn't use or derive from other projects' source code, such as
the GPL-licensed "Stream What You Hear".

## Files

- `main.py`: entry point that wires everything together
- `audio_engine.py`: captures the virtual cable, plays the delayed copy to
  your PC speakers, and feeds the Sonos streams
- `audio_backend.py`: one audio interface over pyaudiowpatch (Windows)
  and the sound server (Linux)
- `per_app_audio.py`: per-app capture on Windows
- `file_playback.py`: the "play a file or an external device" source
- `sonos_ctl.py`: Sonos discovery and control, plus the watchdog that
  restarts dropped streams and resyncs long-running ones
- `calibration.py`: automatic sync-delay measurement from Sonos's playback
  clock
- `webapp.py`: the dashboard and the audio streams Sonos pulls from
- `config.py`: settings (`C:\ProgramData\PC2Sonos\config.json` on Windows)
- `windows_audio.py` / `windows_firewall.py`: default output device,
  speaker volume and firewall rules on Windows
- `linux_audio.py`: the PulseAudio/PipeWire capture, playback and virtual
  output on Linux
- `updater.py` / `version.py`: the once-per-launch update check
- `diagnostics.py`: crash logging and the dashboard's Export Diagnostics
- `tray_icon.py`: the system tray icon and its menu
- `extras.py` / `extras_ui.py`: the API and dashboard pieces for presets,
  shortcuts, mute, the setup check, first-run guide and what's-new panel
- `health.py`: the "Check my setup" checks and their one-click fixes
- `hotkeys.py` / `call_detect.py`: global keyboard shortcuts, and noticing
  a call app using the microphone
- `sync_measure.py`: times the PC speakers against Sonos with a microphone
- `net_priority.py`: marks the stream as audio for the network and notices
  a speaker's connection dropping out
- `app_window.py` / `sounds.py` / `whats_new.py`: the dashboard's own
  window, the welcome chime, and what the welcome panel says
- `setup_installer.py` / `uninstall.py` / `build_installer.ps1` /
  `install.ps1`: the Windows installer, uninstaller and dev setup
- `install.sh` / `uninstall.sh`, `install_linux.sh` / `uninstall_linux.sh`:
  Debian and Ubuntu install
- `test_logic.py` / `test_linux.py`: tests that run
  without audio hardware
