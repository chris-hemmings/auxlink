#!/usr/bin/env python3
"""Media bridge between the Tesla and the SMO.

* Registers a media player with BlueZ on the car adapter. The car shows its
  track info and sends steering-wheel buttons to it.
* Track info and play state come from the SMO app as JSON lines on the serial
  port (via the XIAO); buttons go back to the SMO as single bytes P / N / B.
* Calls: when hfp-relay reports a call ringing or active, the SMO is paused
  straight away; when the call ends it is resumed quickly - but only if it was
  this script that paused it.
* Phone media (notifications, the Oppo's own music) never pauses the SMO; it
  simply mixes into the car's audio.
* Car mic for the SMO (voice search): the XIAO sends 0x01 'M' '1' while the
  SMO has its USB mic open (0x01 'M' '0' when closed). That is passed to
  hfp-relay, which streams the car's cabin mic back here; it goes out to the
  XIAO as G.711 mu-law frames (0x01, len, data) between the key bytes.
  With the USB-C source the Pi's own USB sound card has the mic instead: the
  source starting to record on it is the request, and the car's mic is
  played into it. (A Bluetooth source is handled by hfp-relay alone.)
"""
import faulthandler
import signal as _sig
# The debug log (auxlink-debug) sends SIGUSR1 when this service seems stuck:
# every thread's stack goes to the journal, showing where it is blocked.
faulthandler.register(_sig.SIGUSR1, all_threads=True)
import array
import base64
import glob
import json
import pwd
import socket
import re
import os
import struct
import subprocess
import threading
import sys
import termios
import time
import zlib

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib


def load_conf(path="/etc/auxlink.conf"):
    conf = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            conf[k.strip()] = v.strip().strip('"')
    return conf


CONF = load_conf()
CAR_ADAPTER = CONF.get("CAR_ADAPTER", "").upper()
# Where track info comes from and where the wheel buttons go, per source:
#   wired     - the XIAO's serial link (JSON lines in, key bytes out)
#   usbc      - the USB-C gadget's serial port (JSON in) + HID media keys out
#   bluetooth - the source's own AVRCP player (no serial at all)
MUSIC_SOURCE = CONF.get("MUSIC_SOURCE", "wired")
SOURCE = CONF.get("SOURCE", "").upper()
PHONE_ADDR = CONF.get("PHONE", "").upper()  # the phone (Oppo); its media can take over
# Source arbitration. Modes (SOURCE_OVERRIDE, set from the app, saved to the
# config so it survives a restart):
#   media  - the SMO; the phone's music is muted but its notifications blend
#   both   - the SMO and the phone's media mixed together (alias: merge)
#            Phone media must NEVER pause/drop the SMO in this mode.
#   phone  - the phone's media only; the SMO is paused
#   auto   - the phone takes over when it is actually playing, else the SMO
PHONE_MEDIA_FLAG = "/run/auxlink/phone-media"   # "1" while the phone owns the car audio
PHONE_MUTE_FLAG = "/run/auxlink/phone-mute"     # "1" to mute the phone's media (Media mode)


def normalize_override(value):
    """Map aliases; unknown values fall back to both (mix)."""
    v = (value or "both").strip().lower()
    if v == "merge":
        return "both"
    if v in ("media", "both", "phone", "auto"):
        return v
    return "both"


def mixes_phone_and_smo(override=None):
    """True when phone media must share the car with the SMO (no take-over)."""
    return normalize_override(override if override is not None else SOURCE_OVERRIDE) == "both"


SOURCE_OVERRIDE = normalize_override(CONF.get("SOURCE_OVERRIDE", "both"))
SRC_STATE = {"active": "smo", "override": SOURCE_OVERRIDE}
PHONE_KEYS = None                               # set by the phone monitor in main()


def persist_override(value):
    """Save SOURCE_OVERRIDE to /etc/auxlink.conf so it survives a restart."""
    path = "/etc/auxlink.conf"
    value = normalize_override(value)
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return
    out, done = [], False
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and s.split("=", 1)[0].strip() == "SOURCE_OVERRIDE":
            out.append(f"SOURCE_OVERRIDE={value}"); done = True
        else:
            out.append(line)
    if not done:
        out.append(f"SOURCE_OVERRIDE={value}")
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write("\n".join(out) + "\n")
        os.replace(tmp, path)
    except OSError as e:
        log(f"Cannot save SOURCE_OVERRIDE: {e}")
PORT = {"usbc": "/dev/ttyGS0", "bluetooth": None}.get(MUSIC_SOURCE, CONF.get("SERIAL_PORT", "/dev/serial0"))
HID_DEV = "/dev/hidg0"
HID_SAID = [False]
# MUSIC_SOURCE=bluetooth: the now-playing app (if installed on the source)
# connects to this Bluetooth serial service and sends the same JSON lines it
# sends over USB - which adds album art. While it is connected its info is
# used instead of the source's own AVRCP track info.
APP_UUID = "7e5b1a20-3c4d-4f8e-9a6b-74657362726b"
APP_PATH = "/auxlink/app_link"
APP_LINK = {"sock": None, "watch": None}
# Phone's notification-forwarder RFCOMM (NotifLink instance once registered).
NOTIF_LINK = {"link": None}
# A second Bluetooth serial service the AuxLink app connects to in "forwarder"
# mode (on the phone) to mirror the phone's notifications to the music device.
NOTIF_UUID = "7e5b1a20-3c4d-4f8e-9a6b-6e6f74696679"   # "...notify"
NOTIF_PATH = "/auxlink/notif_link"
# Fixed RFCOMM channels (HFP already uses 7 and 13). BlueZ will not publish a
# discoverable SDP record for a custom 128-bit UUID unless Channel is set, and
# the phone then cannot resolve createRfcommSocketToServiceRecord — so the app
# also connects straight to these channels and skips SDP entirely.
NOTIF_CHANNEL = 22
APP_CHANNEL = 23
AUDIO_USER = CONF.get("AUDIO_USER", "chris")
KEY_USAGE = {b"P": 0x00CD, b"N": 0x00B5, b"B": 0x00B6, b"S": 0x00B7, b"+": 0x00E9, b"-": 0x00EA,
             b">": 0x00B0, b"|": 0x00B1}   # Play, Pause (USB-C: no toggling into the wrong state)
PATH = "/auxlink/player"
IFACE = "org.mpris.MediaPlayer2.Player"
BLUEZ = "org.bluez"
CALL_STATE_FILE = "/run/auxlink/call"   # written by hfp-relay
KICK_FILE = "/run/auxlink/audio-kick"
SETUP_WIFI_FILE = "/run/auxlink/setup-wifi"   # the app's Setup button; auxlink-web turns the Wi-Fi on
# "1" while hfp-relay has the car's mic borrowed for the source's voice search
MIC_ACTIVE_FILE = "/run/auxlink/mic-active"
# "1"/"0" from the SMO app: is the vehicle moving (from the car's location)?
# auxlink-reconnect uses it (and its freshness) to hold off dropping the phone
# while the car is still moving. Emptied at boot (/run).
MOVING_FILE = "/run/auxlink/moving"
VOICE_GRACE = 4.0     # s after voice search in which the car's play/pause is ignored   # read by auxlink-audio (play pressed in the car)
CALL_POLL_MS = 250                          # how quickly a call is noticed
# s after the call ends; at least 3 - the car plays no music sooner than
# that after a call (auxlink-audio waits the same), so none is missed.
RESUME_AFTER_CALL = max(3.0, float(CONF.get("CALL_RESUME_DELAY", "3") or 3))
PAUSE_FOR_CALLS = CONF.get("PAUSE_FOR_CALLS", "1") == "1"
# When the car only streams while real sound is present (auxlink-audio's
# WAIT_FOR_AUDIO), the "wait for the car's stream before playing the source"
# trick after a call deadlocks: the source waits for the stream, the stream
# waits for sound, the sound waits for the source. Play the source at once then.
WAIT_FOR_AUDIO = CONF.get("WAIT_FOR_AUDIO", "0") == "1"
COVER_CURRENT = "/run/auxlink/cover/current"  # 7-digit handle of the art to show
# A music-symbol placeholder shown as the cover when the phone's own media is
# the now-playing source but no artwork is available for it. Served under a
# fixed handle outside the SMO's art-handle range (1000002..1900000).
COVER_PLACEHOLDER_SRC = "/usr/local/share/auxlink/music-note.jpg"
COVER_PLACEHOLDER_HANDLE = "2000000"
# "1" while the SMO plays, "0" when paused/stopped: auxlink-audio runs the car's
# music stream only while this says 1, so the car sees a pause and a fresh
# start like it does with a phone. Written after the car is told the status.
PLAY_FILE = "/run/auxlink/play"


def _present_file():
    """auxlink-audio (running as the audio user) writes "1" here while sound is
    arriving from the XIAO - true for any app, including ones that never
    report a play state to the SMO app (YouTube)."""
    import pwd
    try:
        uid = pwd.getpwnam(CONF.get("AUDIO_USER", "chris")).pw_uid
    except KeyError:
        return ""
    return f"/run/user/{uid}/auxlink-audio-present"


PRESENT_FILE = _present_file()
# auxlink-audio touches this once the car's stream is running again after a
# call; until then a "play" is held back (see set_playing), so the music
# source doesn't play into a stream the car isn't playing yet.
STREAM_READY_FILE = os.path.join(os.path.dirname(PRESENT_FILE), "auxlink-stream-ready") if PRESENT_FILE else ""
POST_CALL_WINDOW = 30.0   # s after a call in which a play waits for the stream
PLAY_WAIT_MAX = 2.0       # s: play anyway if the stream isn't ready by then
MIC_REQUEST_FILE = "/run/auxlink/mic"   # read by hfp-relay
MIC_SOCKET = "/run/auxlink/mic.sock"    # hfp-relay sends the car's mic here
MIC_TIMEOUT = 1.5    # s without a "mic on" refresh from the XIAO = closed
OUT_LIMIT = 2048     # bytes queued for the XIAO before mic audio is dropped


def _ulaw(s):
    """16-bit linear -> G.711 mu-law (the XIAO decodes it)."""
    sign = 0x80 if s < 0 else 0
    s = min(-s if s < 0 else s, 32635) + 0x84
    exp, mask = 7, 0x4000
    while exp and not s & mask:
        exp -= 1
        mask >>= 1
    return ~(sign | exp << 4 | (s >> (exp + 3)) & 0x0F) & 0xFF


ULAW = bytes(_ulaw(i - 65536 if i > 32767 else i) for i in range(65536))


def log(msg):
    print(msg, flush=True)


def open_port():
    """The serial port, or None if this source has none or it isn't there
    yet (the USB-C gadget's port appears only once the gadget is up)."""
    if not PORT:
        return None
    try:
        fd = os.open(PORT, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as e:
        log(f"Serial port {PORT} not available yet ({e.strerror}); will retry")
        return None
    a = termios.tcgetattr(fd)
    a[0] = 0
    a[1] = 0
    a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    a[3] = 0
    a[4] = a[5] = termios.B115200
    a[6][termios.VMIN] = 0
    a[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, a)
    return fd


FD = open_port()


OUT = bytearray()     # bytes waiting for the serial port (keys + mic frames)
OUT_WATCH = None


def flush_out(*_):
    """Write what the port takes; keep the rest. Frames are queued whole, so a
    key byte can never land inside a mic frame."""
    global OUT_WATCH
    if FD is None:
        OUT.clear()
        return False
    try:
        n = os.write(FD, OUT)
        del OUT[:n]
    except BlockingIOError:
        pass
    except OSError as e:
        log(f"Serial write failed: {e}")
        OUT.clear()
    if OUT and OUT_WATCH is None:
        OUT_WATCH = GLib.io_add_watch(FD, GLib.IO_OUT, flush_out)
    if not OUT and OUT_WATCH is not None:
        GLib.source_remove(OUT_WATCH)
        OUT_WATCH = None
        return False
    return bool(OUT)


def send(data):
    if len(OUT) > 65536:      # nothing reading the port: drop rather than grow
        del OUT[:]
    OUT.extend(data)
    if OUT_WATCH is None:
        flush_out()


BT_KEYS = None     # set in main() for MUSIC_SOURCE=bluetooth

# The SMO (Android) starts each USB connection with its media volume low
# (~23%); the car's own volume is what people use. So on a new connection the
# XIAO presses "volume up" until it is at the top. SMO_VOLUME_MAX=0 turns it off.
VOLUME = {"last_line": 0.0, "last_max": 0.0}
APP_SEEN_AT = [0.0]   # last /run/auxlink/app-seen touch (debug log)


def smo_volume_max(why):
    if CONF.get("SMO_VOLUME_MAX", "1") != "1" or MUSIC_SOURCE not in ("wired", "usbc"):
        return
    if time.time() - VOLUME["last_max"] < 60:
        return
    if (MUSIC_SOURCE == "usbc" and FD is not None and APP_CTL.get("ver", 0) < 2
            and not os.path.exists(HID_DEV)):
        # Phone Link hasn't said yet that it sets the volume itself: after the
        # Pi starts, its first line can be a notification or artwork (no
        # "ctl"), and with no media keys on the gadget a key-press fallback
        # does nothing - the SMO stayed at its low start-up volume. Hold the
        # request; the first line carrying "ctl" sends it (line reader).
        if "pending" not in VOLUME:
            log(f"SMO volume to 100% ({why}): waiting for Phone Link to say hello")
        VOLUME["pending"] = (why, time.time())
        return
    VOLUME["last_max"] = time.time()
    VOLUME.pop("pending", None)
    if MUSIC_SOURCE == "usbc" and FD is not None and APP_CTL.get("ver", 0) >= 2:
        # Phone Link sets the volume itself, in one go. (Key presses stop at
        # Android's "safe listening" warning, and confirming it then applies
        # only the one press it was holding back; a direct "maximum" is
        # applied in full once it's confirmed.)
        log(f"SMO volume to 100% ({why}, by Phone Link)")
        app_send({"volume": "max"})
        return
    log(f"SMO volume to 100% ({why})")
    left = [30]                     # more presses than any Android volume scale has steps

    def press():
        if MUSIC_SOURCE == "usbc":
            hid_key(b"+")
        else:
            send(b"+")
        left[0] -= 1
        return left[0] > 0
    GLib.timeout_add(100, press)


def usbc_repair(force=False):
    """Re-plug or rebuild the USB-C gadget connection in the background.
    Without force: only if the link looks broken. With force: even when the
    card looks OK (present-but-silent host audio after reboot/update)."""
    def run():
        try:
            args = ["/usr/local/bin/auxlink-usb-gadget.sh", "repair"]
            if force:
                args.append("--force")
            r = subprocess.run(args, capture_output=True, text=True, timeout=90)
            for line in (r.stdout or "").splitlines():
                log("USB-C check: " + line.strip())
        except (OSError, subprocess.TimeoutExpired) as e:
            log(f"USB-C check failed: {e}")
    threading.Thread(target=run, daemon=True).start()


# Last USB-C recovery note for Status (manual Re-plug / Check and fix only).
USBC_SILENT = {"note": "", "note_at": 0.0}

# Auto re-advertise the USB-C gadget, but ONLY for the cold-start race: the
# SMO powers the Pi, so on a car start the Pi boots and advertises its sound
# card seconds before the SMO's Android USB host / Phone Link are ready to use
# it. The host then never starts sending audio and the link sits dead until a
# manual restart of the Pi or the SMO - both of which fix it, which is exactly
# what a software re-advertise (auxlink-usb-gadget.sh repair --force: soft
# UDC replug, escalating to a full rebuild) does without a reboot.
#
# Deliberately scoped to "no audio has EVER arrived since this boot": once the
# link has carried sound once, we leave it alone. A *running-then-silent* link
# mid-drive is a different failure where a soft replug was found not to help
# and to make a flaky link worse, so that case still just keeps listening.
# USBC_AUTO_REPLUG=0 turns this off.
USBC_BOOT = {"ever_sound": False, "attempts": 0, "last": 0.0, "said": False}


def usbc_host_state():
    """(configured, card): has the USB host enumerated/configured the gadget,
    and is the UAC sound card present. Cheap - just reads sysfs/procfs."""
    state = ""
    for u in glob.glob("/sys/class/udc/*/state"):
        try:
            state = open(u).read().strip()
        except OSError:
            pass
    try:
        card = bool(re.search(r"UAC[12]", open("/proc/asound/cards").read()))
    except OSError:
        card = False
    return state == "configured", card


class UsbcMic:
    """MUSIC_SOURCE=usbc: the mic on the Pi's USB sound card (gadget).

    The gadget's "Playback Rate" control reads the rate while the USB host
    (the source) is recording from it and 0 when it is not - that is the
    "SMO opened the mic" signal. The car's mic is played into the gadget's
    output through PipeWire (which owns the card), as the audio user."""

    def __init__(self):
        self.proc = None
        self.note = ""
        try:
            pw = pwd.getpwnam(AUDIO_USER)
            self.env = ["env", f"XDG_RUNTIME_DIR=/run/user/{pw.pw_uid}"]
        except KeyError:
            self.env = None

    def say(self, msg):
        if msg != self.note:
            log(msg)
            self.note = msg

    @staticmethod
    def card():
        try:
            for line in open("/proc/asound/cards"):
                if re.search(r"UAC[12]", line) and "[" in line:
                    return line.split("[", 1)[0].strip()
        except OSError:
            pass
        return None

    def host_recording(self):
        card = self.card()
        if card is None:
            return False
        # The gadget's "Playback Rate" lives on the PCM interface, not MIXER
        # (iface defaults to MIXER, where it isn't found). It reads 0 while the
        # host isn't recording from the gadget mic and the rate (e.g. 48000)
        # while it is - that is the "SMO opened the mic" signal.
        for sel in ("iface=PCM,name=Playback Rate", "name=Playback Rate"):
            try:
                out = subprocess.run(["amixer", "-c", card, "cget", sel],
                                     capture_output=True, text=True, timeout=2).stdout
            except (OSError, subprocess.SubprocessError):
                return False
            for line in out.splitlines():
                if ": values=" in line:
                    return line.split("=", 1)[1].strip() not in ("", "0")
        self.say("USB-C mic: no 'Playback Rate' control found; can't tell when the source records")
        return False

    def as_user(self, *cmd):
        return ["runuser", "-u", AUDIO_USER, "--"] + self.env + list(cmd)

    def sink(self):
        try:
            out = subprocess.run(self.as_user("pactl", "list", "sinks"),
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        name = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("Name: "):
                name = line[6:]
            elif line.startswith("alsa.card_name") and re.search(r"UAC[12]", line):
                return name
        return None

    def start(self):
        if self.proc or self.env is None:
            return
        sink = self.sink()
        if not sink:
            self.say("USB-C mic: the Pi's USB sound card output isn't in PipeWire yet")
            return
        try:
            self.proc = subprocess.Popen(
                self.as_user("pacat", "--playback", "--raw", "--format=s16le", "--rate=8000",
                             "--channels=1", f"--device={sink}", "--latency-msec=60",
                             "--client-name=auxlink", "--stream-name=car mic"),
                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            os.set_blocking(self.proc.stdin.fileno(), False)
            self.say(f"USB-C mic: car mic -> {sink}")
        except OSError as e:
            self.say(f"USB-C mic: cannot start pacat: {e}")
            self.proc = None

    def write(self, pcm):
        if not self.proc:
            return
        try:
            self.proc.stdin.write(pcm)
            self.proc.stdin.flush()
        except BlockingIOError:
            pass                          # behind: drop this bit rather than stall
        except (BrokenPipeError, OSError, ValueError):
            self.stop()

    def stop(self):
        if self.proc:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None


def hid_key(cmd):
    """USB-C source: press and release a media key on the gadget keyboard."""
    usage = KEY_USAGE.get(cmd)
    if usage is None:
        return
    if not os.path.exists(HID_DEV):
        # No media keys on the gadget (USBC_MEDIA_KEYS=0, the default, so the
        # SMO doesn't take the Pi for a headset): Phone Link does it instead.
        if not HID_SAID[0]:
            log("No USB media keys (USBC_MEDIA_KEYS=0): car buttons go through Phone Link only")
            HID_SAID[0] = True
        return

    def write(report):
        try:
            fd = os.open(HID_DEV, os.O_WRONLY | os.O_NONBLOCK)
            try:
                os.write(fd, report)
            finally:
                os.close(fd)
        except OSError as e:
            log(f"Media key failed ({HID_DEV}: {e.strerror})")
        return False
    write(usage.to_bytes(2, "little"))
    GLib.timeout_add(30, write, b"\0\0")


# USB-C: the AuxLink app (v1.0.24+) says "ctl" in its lines when it can
# control the player itself. Then the car's commands go to it as they are
# (play, pause, next...), like a phone's Bluetooth does; keys are the fallback.
APP_CTL = {"seen": 0.0}
APP_MEDIA = {b">": "play", b"|": "pause", b"P": "playpause", b"N": "next", b"B": "previous", b"S": "stop"}


def smo_key(cmd, why):
    if (MUSIC_SOURCE == "usbc" and cmd in APP_MEDIA and FD is not None
            and time.time() - APP_CTL["seen"] < 15):
        app_send({"media": APP_MEDIA[cmd]})
        log(f"Source {why} -> app: {APP_MEDIA[cmd]}")
        return
    if MUSIC_SOURCE == "usbc":
        hid_key(cmd)
    elif MUSIC_SOURCE == "bluetooth":
        if BT_KEYS:
            BT_KEYS(cmd)
    else:
        send(cmd)
    log(f"Source {why} -> {cmd.decode()}")


class Player(dbus.service.Object):
    def __init__(self, bus):
        super().__init__(bus, PATH)
        self.title = "Screenmate"
        self.artist = "SMO"
        self.album = ""
        self.length_us = 0
        self.position_us = 0
        self.status = "Paused"
        self.track = 1
        self.ignore_smo_until = 0.0   # after we press a key, ignore stale reports briefly
        self.in_call = False
        self.phone_active = False      # the phone's media owns the car audio (not the SMO)
        self.phone_mix_playing = False # mix mode: the phone's media is playing into the car mix
        self.mix_phone_meta = False    # mix mode: show the phone's now-playing (SMO paused)
        self.smo_img_handle = ""       # the SMO's current art handle, to restore after the phone shows
        self.smo_meta = ("", "", "", 0)  # the SMO's last track (title, artist, album, length_us)
        self.smo_was_playing = False   # was the SMO playing when the phone took over?
        self.paused_for_call = False
        self.resume_timer = None
        self.call_ended_at = 0.0      # monotonic time the last call ended
        self.paused_at = 0.0          # monotonic time of the last pause sent to the source
        self.pending_play = 0.0       # wall time a held-back play was asked for (0 = none)
        self.voice_until = 0.0        # car's play/pause ignored until then (voice search)
        self.img_handle = ""          # cover art served by auxlink-cover (AVRCP 1.6)
        # What the car is told combines two things: the state the SMO app
        # reports, and whether sound is actually arriving (apps like YouTube
        # never report one, and the car mutes while it thinks we're paused).
        # Start from Paused: after a restart the car must not show Playing
        # until the source says so or sound actually arrives.
        self.app_state = "Paused"
        self.app_seen = (0.0, "")   # (monotonic time, state) of the app's latest report
        self.key_seq = 0            # play/pause keys sent so far
        self.present = False
        self.ignore_sound_until = 0.0  # after the car pauses: the tail of the sound doesn't count
        self.silent_play_since = 0.0  # eager mode: app Playing with no PCM (grace demote)
        self.art_id = None            # artwork id last received from the SMO app
        # MediaSession package from the SMO app (YouTube → Spotify, etc.).
        self.media_pkg = ""
        self.last_pkg_kick_at = 0.0   # monotonic: debounce Fix-sound on app switch
        # App switched while still Buffering/Paused — kick once Playing lands.
        self.pending_pkg_kick = None  # (prev_pkg, new_pkg) or None
        # Image handles must not repeat across restarts: the car caches
        # pictures by handle, so a reused one shows the OLD picture (and a
        # new file under the current handle isn't even announced). Start
        # from the clock, which moves on between restarts.
        self.art_seq = int(time.time()) % 899999
        # The phone's own now-playing artwork, sent by the phone app over the
        # notif link (handles in a separate 2000002+ range; 2000000 is the
        # placeholder, the SMO uses 1000002..1900000).
        self.phone_img_handle = ""
        self.phone_art_id = ""
        self.phone_art_seq = (int(time.time()) + 300000) % 899999

    # ---------- what the car sees ----------
    def metadata(self):
        md = {
            "mpris:trackid": dbus.ObjectPath(f"/auxlink/track/{self.track}"),
            "xesam:title": self.title or " ",
            "xesam:artist": dbus.Array([self.artist or " "], signature="s"),
            "xesam:album": self.album or " ",
        }
        if self.length_us > 0:
            md["mpris:length"] = dbus.Int64(self.length_us)
        if self.img_handle:
            # Only the patched bluetoothd knows this key; stock BlueZ ignores it.
            md["bluez:ImgHandle"] = self.img_handle
        return dbus.Dictionary(md, signature="sv")

    def cover_check(self):
        """Follow COVER_CURRENT: a new handle means new art, so announce a
        track change and the car fetches it."""
        try:
            h = open(COVER_CURRENT).read().strip()
        except OSError:
            h = ""
        if not (len(h) == 7 and h.isdigit()):
            h = ""
        if h != self.img_handle:
            self.img_handle = h
            log(f"Cover art: {'image ' + h if h else 'none'}")
            self.publish(track_changed=True)
        return True

    def props(self):
        return dbus.Dictionary({
            "PlaybackStatus": self.status,
            "LoopStatus": "None",
            "Rate": dbus.Double(1.0),
            "Shuffle": dbus.Boolean(False),
            "Metadata": self.metadata(),
            "Volume": dbus.Double(1.0),
            "Position": dbus.Int64(self.position_us),
            "MinimumRate": dbus.Double(1.0),
            "MaximumRate": dbus.Double(1.0),
            "CanGoNext": dbus.Boolean(True),
            "CanGoPrevious": dbus.Boolean(True),
            "CanPlay": dbus.Boolean(True),
            "CanPause": dbus.Boolean(True),
            "CanSeek": dbus.Boolean(False),
            "CanControl": dbus.Boolean(True),
        }, signature="sv")

    def publish(self, track_changed=False):
        if track_changed:
            self.track += 1  # new trackid -> BlueZ sends AVRCP TRACK_CHANGED
        if getattr(self, "_last_pub_status", None) != self.status:
            self._last_pub_status = self.status
            log(f"[car] PlaybackStatus -> {self.status}")
        self.PropertiesChanged(IFACE, dbus.Dictionary({
            "Metadata": self.metadata(),
            "PlaybackStatus": self.status,
            "Position": dbus.Int64(self.position_us),
        }, signature="sv"), [])

    def reannounce_art(self):
        """After the car reconnects, re-issue the current cover art under a NEW
        handle so the car refetches it. The car fetches the image only when the
        handle CHANGES - a bare track-change with the same handle is ignored
        (which is why the previous approach didn't work, but a real next-song,
        with a new handle, did). So copy the current image to a fresh handle and
        announce that. No-op if there is no art. One-shot GLib callback."""
        if not self.img_handle:
            return False
        cover_dir = os.path.dirname(COVER_CURRENT)
        try:
            with open(os.path.join(cover_dir, self.img_handle + ".jpg"), "rb") as f:
                jpeg = f.read()
        except OSError:
            log("Car reconnected; re-announcing art (no image file; track nudge only)")
            self.publish(track_changed=True)
            return False
        try:
            self.art_seq = self.art_seq % 899999 + 1
            handle = f"{1000001 + self.art_seq:07d}"
            path = os.path.join(cover_dir, handle + ".jpg")
            with open(path + ".tmp", "wb") as f:
                f.write(jpeg)
            os.replace(path + ".tmp", path)
            with open(COVER_CURRENT + ".tmp", "w") as f:
                f.write(handle)
            os.replace(COVER_CURRENT + ".tmp", COVER_CURRENT)
            self.img_handle = handle
            log(f"Car reconnected; re-announcing cover art as image {handle}")
            self.publish(track_changed=True)
        except OSError as e:
            log(f"Re-announce art failed: {e}")
        return False
        self.write_play_state()

    def effective_state(self):
        if MUSIC_SOURCE == "bluetooth":
            return self.app_state    # follows the source's own stream already
        # Mix mode: the phone's media is mixed into the one A2DP stream to the
        # car. While it plays, keep the car "Playing" even if the SMO is paused
        # - otherwise the Tesla, seeing Paused, mutes the whole stream and the
        # phone goes silent too.
        if self.phone_mix_playing:
            return "Playing"
        sound = self.present and time.monotonic() >= self.ignore_sound_until
        # WAIT_FOR_AUDIO: only advertise Playing when real PCM is present.
        # MediaSession alone must not tell the car "Playing" (silent stream).
        if WAIT_FOR_AUDIO:
            if sound:
                self.silent_play_since = 0.0
                return "Playing"
            if self.app_state == "Playing":
                return "Paused"
            return self.app_state
        # Eager mode (default). An explicit Paused/Stopped from the app is
        # trusted at once, so a pause shows on the car immediately instead of
        # waiting ~6 s for the sound detector to go quiet. Detected sound only
        # PROMOTES to Playing when the app isn't already saying Playing (apps
        # like YouTube that under-report) - it never holds Playing against a
        # real pause.
        if self.app_state in ("Paused", "Stopped"):
            self.silent_play_since = 0.0
            return self.app_state
        # app Playing OR sound — but demote after ~10 s of silence so a stuck
        # MediaSession does not leave the car on Playing.
        if self.app_state == "Playing" or sound:
            if self.app_state == "Playing" and not sound:
                if self.silent_play_since <= 0:
                    self.silent_play_since = time.monotonic()
                elif time.monotonic() - self.silent_play_since >= 10.0:
                    return "Paused"
            else:
                self.silent_play_since = 0.0
            return "Playing"
        self.silent_play_since = 0.0
        return self.app_state

    def sound_check(self, present):
        """Called a few times a second with whether sound is arriving."""
        changed = present != self.present
        self.present = present
        if self.phone_active:
            return   # the phone owns the car audio; the SMO's sound doesn't drive it
        if self.in_call or time.monotonic() < self.ignore_smo_until:
            return
        want = self.effective_state()
        if want != self.status:
            self.status = want
            if present:
                why = "sound arriving"
            elif want == "Paused" and self.app_state == "Playing":
                why = "silent while Playing (demoted)"
            else:
                why = "sound stopped"
            log(f"[SMO] {why}: {want}")
            self.publish()
        elif changed:
            log("[SMO] sound " + ("arriving" if present else "stopped"))

    def boot_fix(self):
        """First play after the Pi starts: the car often takes that first
        stream silently. Do what the setup page's Check and fix does (repair
        USB-C if broken, then restart the car's stream with music in it),
        once, a few seconds into the music."""
        if self.status != "Playing" or self.in_call:
            self.boot_fix_done = False      # try again on the next play
            return False

        try:
            open("/run/auxlink/boot-fix-done", "w").close()   # once per boot (/run is emptied at boot)
        except OSError:
            pass

        def run():
            hub = load_conf().get("AUDIO_HUB", "1") == "1"
            log("First play since the Pi started: "
                + ("hub mode (USB-C check only; the hub self-heals the stream)"
                   if hub else "running Check and fix"))
            if MUSIC_SOURCE == "usbc":
                try:
                    r = subprocess.run(["/usr/local/bin/auxlink-usb-gadget.sh", "repair"],
                                       capture_output=True, text=True, timeout=60)
                    for line in (r.stdout or "").splitlines()[-3:]:
                        log("  USB-C: " + line.strip())
                except (OSError, subprocess.TimeoutExpired) as e:
                    log(f"  USB-C check failed: {e}")
            if hub:
                return   # hub does its own connect-time restart; skip classic stream repair
            try:
                pw = pwd.getpwnam(AUDIO_USER)
                r = subprocess.run(["/usr/sbin/runuser", "-u", AUDIO_USER, "--", "env",
                                    f"XDG_RUNTIME_DIR=/run/user/{pw.pw_uid}",
                                    os.path.join(pw.pw_dir, ".local/bin/audio-check.sh"), "--fix"],
                                   capture_output=True, text=True, timeout=90)
                out = re.sub(r"\x1b\[[0-9;]*m", "", (r.stdout or "") + (r.stderr or ""))
                for line in out.strip().splitlines()[-3:]:
                    log("  audio: " + line.strip())
            except (OSError, KeyError, subprocess.TimeoutExpired) as e:
                log(f"  Audio check failed: {e}")
        threading.Thread(target=run, daemon=True).start()
        return False

    def write_play_state(self):
        want = "1" if self.status == "Playing" else "0"
        if (want == "1" and not self.phone_active and not getattr(self, "boot_fix_done", False)
                and not os.path.exists("/run/auxlink/boot-fix-done")):
            self.boot_fix_done = True
            GLib.timeout_add(5000, self.boot_fix)
        if getattr(self, "_play_written", None) == want:
            return
        try:
            os.makedirs(os.path.dirname(PLAY_FILE), exist_ok=True)
            with open(PLAY_FILE, "w") as f:
                f.write(want)
            self._play_written = want
        except OSError as e:
            log(f"Cannot write {PLAY_FILE}: {e}")

    # ---------- album art (its own JSON line from the app) ----------
    def smo_art(self, info):
        """{"art": base64 200x200 JPEG or "", "art_id": id}: store it as a new
        image handle for auxlink-cover; cover_check() then tells the car."""
        art_id = str(info.get("art_id") or "")
        if art_id == self.art_id:
            return
        cover_dir = os.path.dirname(COVER_CURRENT)
        old = self.img_handle
        data = info.get("art") or ""
        try:
            os.makedirs(cover_dir, exist_ok=True)
            if not data:
                self.smo_img_handle = ""
                if not self._phone_shows() and os.path.exists(COVER_CURRENT):
                    os.remove(COVER_CURRENT)
                log("Album art: none for this track")
            else:
                jpeg = base64.b64decode(data)
                if jpeg[:2] != b"\xff\xd8":
                    log("Album art from the SMO is not a JPEG; ignored")
                    return
                self.art_seq = self.art_seq % 899999 + 1
                handle = f"{1000001 + self.art_seq:07d}"   # 1000001 is the test picture
                path = os.path.join(cover_dir, handle + ".jpg")
                with open(path + ".tmp", "wb") as f:
                    f.write(jpeg)
                os.replace(path + ".tmp", path)
                self.smo_img_handle = handle
                # While the phone's media is the shown source, keep its cover up;
                # just remember the SMO's handle to restore afterwards.
                if not self._phone_shows():
                    with open(COVER_CURRENT + ".tmp", "w") as f:
                        f.write(handle)
                    os.replace(COVER_CURRENT + ".tmp", COVER_CURRENT)
                log(f"Album art: {len(jpeg) // 1024} KB as image {handle}")
            self.art_id = art_id
        except (OSError, ValueError) as e:
            log(f"Could not store album art: {e}")
            return
        # Keep the one the car may still be fetching (and the SMO handle we are
        # holding for restore, plus the placeholder); drop anything older.
        keep = {old, self.current_handle_file(), self.smo_img_handle,
                self.phone_img_handle, self.img_handle, COVER_PLACEHOLDER_HANDLE}
        for f in os.listdir(cover_dir):
            if f.endswith(".jpg") and f[:-4] not in keep:
                try:
                    os.remove(os.path.join(cover_dir, f))
                except OSError:
                    pass
        if not self._phone_shows():
            self.cover_check()

    @staticmethod
    def current_handle_file():
        try:
            return open(COVER_CURRENT).read().strip()
        except OSError:
            return ""

    def _phone_shows(self):
        """The phone's media is the now-playing source on the car: it took over,
        or it is playing in mix mode while the SMO is paused."""
        return self.phone_active or self.mix_phone_meta

    def set_phone_cover(self):
        """Set the car's cover to the phone's own artwork (sent by the phone app)
        if we have it, otherwise the music-symbol placeholder. Caller publishes."""
        cover_dir = os.path.dirname(COVER_CURRENT)
        target = self.phone_img_handle
        if not (target and os.path.isfile(os.path.join(cover_dir, target + ".jpg"))):
            target = COVER_PLACEHOLDER_HANDLE
            dst = os.path.join(cover_dir, target + ".jpg")
            try:
                if not os.path.exists(dst) and os.path.exists(COVER_PLACEHOLDER_SRC):
                    os.makedirs(cover_dir, exist_ok=True)
                    with open(COVER_PLACEHOLDER_SRC, "rb") as s, open(dst + ".tmp", "wb") as d:
                        d.write(s.read())
                    os.replace(dst + ".tmp", dst)
            except OSError as e:
                log(f"Placeholder cover failed: {e}")
                return
        if self.img_handle != target:
            try:
                with open(COVER_CURRENT + ".tmp", "w") as f:
                    f.write(target)
                os.replace(COVER_CURRENT + ".tmp", COVER_CURRENT)
                self.img_handle = target
            except OSError as e:
                log(f"Phone cover failed: {e}")

    def phone_art(self, info):
        """The phone app sent its own now-playing artwork over the notif link:
        {art: base64 JPEG (or ""), art_id}. Store it so set_phone_cover() shows
        it instead of the placeholder while the phone is the now-playing source."""
        if not isinstance(info, dict):
            return
        art_id = str(info.get("art_id") or "")
        if art_id == self.phone_art_id:
            return
        self.phone_art_id = art_id
        cover_dir = os.path.dirname(COVER_CURRENT)
        data = info.get("art") or ""
        old = self.phone_img_handle
        try:
            if not data:
                self.phone_img_handle = ""
            else:
                jpeg = base64.b64decode(data)
                if jpeg[:2] != b"\xff\xd8":
                    log("Phone art is not a JPEG; ignored")
                    return
                self.phone_art_seq = self.phone_art_seq % 899999 + 1
                handle = f"{2000001 + self.phone_art_seq:07d}"
                os.makedirs(cover_dir, exist_ok=True)
                path = os.path.join(cover_dir, handle + ".jpg")
                with open(path + ".tmp", "wb") as f:
                    f.write(jpeg)
                os.replace(path + ".tmp", path)
                self.phone_img_handle = handle
                log(f"Phone album art: {len(jpeg) // 1024} KB as image {handle}")
        except (OSError, ValueError) as e:
            log(f"Could not store phone art: {e}")
            return
        if old and old != self.phone_img_handle:
            try:
                os.remove(os.path.join(cover_dir, old + ".jpg"))
            except OSError:
                pass
        # If the phone is the shown source right now, update the cover at once.
        if self._phone_shows():
            self.set_phone_cover()
            self.publish(track_changed=True)

    def restore_smo_cover(self):
        """Put the SMO's own cover handle back after the phone was showing."""
        h = self.smo_img_handle
        try:
            if h and os.path.isfile(os.path.join(os.path.dirname(COVER_CURRENT), h + ".jpg")):
                with open(COVER_CURRENT + ".tmp", "w") as f:
                    f.write(h)
                os.replace(COVER_CURRENT + ".tmp", COVER_CURRENT)
                self.img_handle = h
            else:
                if os.path.exists(COVER_CURRENT):
                    os.remove(COVER_CURRENT)
                self.img_handle = ""
        except OSError:
            pass

    def show_smo_meta(self):
        """Put the SMO's own now-playing (text + cover) back on the car."""
        self.title, self.artist, self.album, self.length_us = self.smo_meta
        self.restore_smo_cover()
        self.status = self.effective_state()
        self.publish(track_changed=True)

    # ---------- SMO state (JSON lines from the app) ----------
    def check_played(self, pressed, seq):
        """After a boot the music app may have no active session, so the
        app's "play" reaches nothing. If nothing is playing 3 s later (and
        nothing else was pressed since), press the USB Play key: Android
        sends that to the last music app even when it isn't running."""
        seen_at, seen = self.app_seen
        if seq == self.key_seq and not self.present and not (seen == "Playing" and seen_at > pressed):
            log("The music app didn't start from the app's play; pressing the Play key instead")
            hid_key(b">")
        return False

    def check_paused(self, pressed, seq):
        """USB-C: some players ignore a plain Pause. If the app still reports
        Playing well after it (and nothing asked to play since), use the
        play/pause toggle once."""
        seen_at, seen = self.app_seen
        if seq == self.key_seq and seen == "Playing" and seen_at > pressed + 1.0:
            log("The music device ignored Pause; sending play/pause instead")
            smo_key(b"P", "pause (toggle)")
        return False

    def phone_update(self, info):
        """Drive the car's player from the phone's own AVRCP info while the
        phone owns the audio (so the car shows the phone's now-playing)."""
        new = (str(info.get("title") or ""), str(info.get("artist") or ""),
               str(info.get("album") or ""), int(info.get("dur") or 0) * 1000)
        track_changed = new != (self.title, self.artist, self.album, self.length_us)
        self.title, self.artist, self.album, self.length_us = new
        if "pos" in info:
            self.position_us = int(info.get("pos") or 0) * 1000
        state = info.get("state")
        status_changed = False
        if state in ("Playing", "Paused", "Stopped") and state != self.status:
            self.status = state
            status_changed = True
        # Show the phone's own artwork (if the phone app sent it) or the
        # music-symbol placeholder while the phone is the source.
        art_was = self.img_handle
        self.set_phone_cover()
        art_changed = self.img_handle != art_was
        if track_changed or status_changed or art_changed:
            self.publish(track_changed or art_changed)
            log(f"[phone] {self.title} - {self.artist} [{self.status}]")

    def phone_take(self):
        """The phone's media takes over from the SMO."""
        if self.phone_active:
            return
        self.smo_was_playing = (self.status == "Playing") or self.present
        self.phone_active = True
        log("Phone media took over; the SMO is paused")

    def phone_release(self):
        """The phone's media stopped: hand the car audio back to the SMO."""
        if not self.phone_active:
            return
        self.phone_active = False
        # Put the SMO's own now-playing (text + cover) back on the car.
        self.show_smo_meta()
        log("Phone media released; the SMO has the car audio again")
        # Tesla often keeps a silent A2DP session after phone → SMO handoff.
        # Kick once (same as Fix sound) so the car takes a fresh stream.
        GLib.timeout_add(800, lambda: (Player.kick_audio() or False))

    def smo_update(self, info):
        new = (str(info.get("title") or ""), str(info.get("artist") or ""),
               str(info.get("album") or ""), int(info.get("dur") or 0) * 1000)
        self.smo_meta = new   # the SMO's latest track, remembered in every mode
        if self.phone_active:
            # The phone owns the car audio: remember the SMO's play intent (for
            # resume), but don't let its track info / state reach the car.
            state = info.get("state")
            if state in ("Playing", "Paused", "Stopped"):
                self.app_seen = (time.monotonic(), state)
            return
        if self.mix_phone_meta:
            # Mix mode, SMO paused: the phone's now-playing is on the car. Keep
            # the SMO's state current but don't overwrite the phone until the SMO
            # actually plays again.
            state = info.get("state")
            if state in ("Playing", "Paused", "Stopped"):
                self.app_seen = (time.monotonic(), state)
                self.app_state = state
            if state != "Playing":
                return
            self.mix_phone_meta = False
            self.restore_smo_cover()
        track_changed = new != (self.title, self.artist, self.album, self.length_us)
        self.title, self.artist, self.album, self.length_us = new
        if "pos" in info:
            self.position_us = int(info.get("pos") or 0) * 1000
        state = info.get("state")
        status_changed = False
        if state in ("Playing", "Paused", "Stopped"):
            self.app_seen = (time.monotonic(), state)
        if state in ("Playing", "Paused", "Stopped") and time.monotonic() >= self.ignore_smo_until:
            self.app_state = state
            want = self.effective_state()
            if want != self.status:
                status_changed = True
                self.status = want
        if track_changed or status_changed:
            self.publish(track_changed)
            log(f"[SMO] {self.title} - {self.artist} [{self.status}]")
        # Player app changed (YouTube → Spotify): Tesla often keeps a silent
        # A2DP session. Restart once like Fix sound — not on every Play.
        self.maybe_kick_on_player_switch(info, state)

    def maybe_kick_on_player_switch(self, info, state):
        """If the SMO's MediaSession package changed while music should play,
        touch audio-kick so auxlink-audio recreates the car stream."""
        # Hub mode: the car's A2DP session never changes on an app switch (the
        # permanent hub->car loop stays up; only what feeds the hub changes), so
        # a restart is unnecessary and only causes a pause. Just remember the new
        # package in case the mode is switched back to classic later.
        if load_conf().get("AUDIO_HUB", "1") == "1":
            pkg = str(info.get("pkg") or "").strip()
            if pkg:
                self.media_pkg = pkg
            self.pending_pkg_kick = None
            return
        pkg = str(info.get("pkg") or "").strip()
        if pkg and pkg != self.media_pkg:
            prev = self.media_pkg
            self.media_pkg = pkg
            if prev and not self.phone_active and not self.in_call:
                playing = (
                    state == "Playing"
                    or self.status == "Playing"
                    or self.app_state == "Playing"
                    or self.present
                )
                if playing:
                    self.schedule_pkg_kick(prev, pkg)
                else:
                    # Spotify often lands BUFFERING (we send Paused) first.
                    self.pending_pkg_kick = (prev, pkg)
                    log(f"Media app {prev} → {pkg}: will Fix sound when Playing")
        if self.pending_pkg_kick and (
            state == "Playing" or self.app_state == "Playing" or self.present
        ):
            prev, new = self.pending_pkg_kick
            self.pending_pkg_kick = None
            self.schedule_pkg_kick(prev, new)

    def schedule_pkg_kick(self, prev, pkg):
        now = time.monotonic()
        if now - self.last_pkg_kick_at < 5.0:
            log(f"Media app {prev} → {pkg}: skip kick (debounce)")
            return
        self.last_pkg_kick_at = now
        self.pending_pkg_kick = None
        log(f"Media app {prev} → {pkg}: Fix sound (player switch)")
        GLib.timeout_add(800, lambda: (Player.kick_audio() or False))

    # ---------- playing / pausing the SMO ----------
    def set_playing(self, want_playing, why):
        """Press the SMO's play/pause key only if it is in the other state."""
        want = "Playing" if want_playing else "Paused"
        if self.pending_play and not want_playing:
            # Paused again before the held-back play happened: the source
            # never started, so just cancel it.
            self.pending_play = 0.0
            self.status = self.app_state = "Paused"
            self.publish()
            log(f"Source {why}: cancelled the held-back play")
            return True
        if (want_playing and self.status != "Playing" and self.call_ended_at
                and time.monotonic() - self.call_ended_at < POST_CALL_WINDOW and STREAM_READY_FILE
                and MUSIC_SOURCE != "bluetooth" and not WAIT_FOR_AUDIO):
            # (Not for a Bluetooth source: it only streams while it plays, so
            # its stream can't be ready before it plays. Not with WAIT_FOR_AUDIO
            # either: the stream can't start until the source plays, so waiting
            # for it would deadlock - play at once and the stream follows.)
            # Right after a call: tell the car "Playing" now (auxlink-audio
            # starts the stream), but play the source only once that stream
            # is really running - nothing of the song is missed.
            self.pending_play = time.time()
            self.status = self.app_state = "Playing"
            self.ignore_smo_until = time.monotonic() + PLAY_WAIT_MAX + 3
            self.publish()
            log(f"Source {why}: waiting for the car's stream before playing")
            return True
        if self.status == want and MUSIC_SOURCE != "usbc":
            self.publish()   # make sure the car agrees (it mutes while it thinks we're paused)
            return False
        # USB-C (the Pi's own media keys): a plain Play or Pause, so a source
        # already in that state stays there - and so it is always sent: if
        # this side's idea of the state is wrong, the key still does what the
        # car asked. The XIAO only has the toggle.
        self.key_seq += 1
        if MUSIC_SOURCE == "usbc":
            if time.time() - APP_CTL["seen"] < 15:
                # The app plays/pauses the player itself: exactly what was asked.
                smo_key(b">" if want_playing else b"|", why)
                if want_playing:
                    GLib.timeout_add(3000, self.check_played, time.monotonic(), self.key_seq)
            elif not want_playing and self.app_seen[1] == "Playing":
                # The SMO's player ignores a plain Pause (it only takes the
                # toggle), and the app says it's playing: the toggle pauses.
                smo_key(b"P", why)
            else:
                smo_key(b">" if want_playing else b"|", why)
            if not want_playing:
                GLib.timeout_add(3000, self.check_paused, time.monotonic(), self.key_seq)
        else:
            smo_key(b"P", why)
        if not want_playing:
            self.paused_at = time.monotonic()
        self.status = want
        self.app_state = want          # until the app reports otherwise
        self.ignore_smo_until = time.monotonic() + 2.5
        if not want_playing:
            # The sound lingers a few seconds in auxlink-audio's "present"
            # flag: don't let it flip the car straight back to Playing.
            self.ignore_sound_until = time.monotonic() + 8
        self.publish()
        return True

    # ---------- calls ----------
    def call_state(self, busy):
        if busy == self.in_call:
            return
        self.in_call = busy
        if self.resume_timer:
            GLib.source_remove(self.resume_timer)
            self.resume_timer = None
        if busy:
            log("Call started")
            if PAUSE_FOR_CALLS and self.status == "Playing":
                self.set_playing(False, "pause (call)")
                self.paused_for_call = True
            elif time.monotonic() - self.paused_at < 3:
                # The car paused it just before the call (it does that itself):
                # still ours to resume, at once, rather than waiting for the
                # car's own "play" a few seconds after the call.
                self.paused_for_call = True
        else:
            log("Call ended")
            self.call_ended_at = time.monotonic()
            if self.paused_for_call:
                # A Bluetooth source takes a few seconds to reopen its audio
                # stream: resume it at once, so that overlaps the car's own
                # post-call settle time (auxlink-audio still starts the car's
                # stream no sooner than 3 s after the call).
                delay = 0.5 if MUSIC_SOURCE == "bluetooth" else RESUME_AFTER_CALL
                self.resume_timer = GLib.timeout_add(int(delay * 1000), self.resume_after_call)

    def check_pending_play(self):
        if not self.pending_play:
            return
        try:
            ready = os.stat(STREAM_READY_FILE).st_mtime >= self.pending_play - 0.5
        except OSError:
            ready = False
        late = time.time() - self.pending_play > PLAY_WAIT_MAX
        if ready or late:
            self.pending_play = 0.0
            smo_key(b"P", "play (car stream ready)" if ready else f"play (stream not ready after {PLAY_WAIT_MAX:g} s)")
            self.ignore_smo_until = time.monotonic() + 2.5

    def resume_after_call(self):
        self.resume_timer = None
        if not self.in_call and self.paused_for_call:
            self.paused_for_call = False
            self.set_playing(True, "resume (call ended)")
        return False

    # ---------- steering-wheel buttons ----------
    @staticmethod
    def kick_audio():
        """Play pressed in the car: auxlink-audio restarts the car's stream once,
        so a stream the car took silently plays (what "Check and fix" does)."""
        try:
            os.makedirs(os.path.dirname(KICK_FILE), exist_ok=True)
            with open(KICK_FILE, "w") as f:
                f.write(str(time.time()))
        except OSError as e:
            log(f"Cannot write {KICK_FILE}: {e}")

    def voice_check(self):
        """Called a few times a second: is voice search using the car's mic?"""
        try:
            if open(MIC_ACTIVE_FILE).read().strip() == "1":
                self.voice_until = time.monotonic() + VOICE_GRACE
        except OSError:
            pass

    def wheel(self, what):
        if self.phone_active and PHONE_KEYS:
            # The phone owns the car audio: the wheel controls the phone.
            PHONE_KEYS(what)
            return
        if what in ("play", "pause", "toggle") and time.monotonic() < self.voice_until:
            # The car pauses and plays by itself around the "call" that voice
            # search is shown as; the source's voice app handles its own
            # music. Passing those on (a toggle for the XIAO) fought it.
            log(f"Car {what} ignored: voice search")
            return
        # Play while we already say "Playing" = the person hears nothing: have
        # the stream restarted. Play after a pause is an ordinary resume -
        # unless the pause was only seconds ago: the music's tail still
        # counts as sound, so the car's stream never stopped and play would
        # bring no fresh start.
        quick = (MUSIC_SOURCE != "bluetooth"
                 and time.monotonic() - getattr(self, "car_paused_at", -99) < 8)
        if what == "play" and (self.status == "Playing" or quick) and not self.in_call:
            self.kick_audio()
        if what == "play":
            self.paused_for_call = False if not self.in_call else self.paused_for_call
            self.set_playing(True, "play")
        elif what == "pause":
            if self.in_call:
                return  # the car pausing for the call; we already handle that
            self.paused_for_call = False
            self.car_paused_at = time.monotonic()
            self.set_playing(False, "pause")
        elif what == "toggle":
            self.set_playing(self.status != "Playing", "play/pause")
        elif what == "next":
            smo_key(b"N", "next")
        elif what == "prev":
            smo_key(b"B", "previous")

    @dbus.service.method(IFACE)
    def Play(self):
        self.wheel("play")

    @dbus.service.method(IFACE)
    def Pause(self):
        self.wheel("pause")

    @dbus.service.method(IFACE)
    def PlayPause(self):
        self.wheel("toggle")

    @dbus.service.method(IFACE)
    def Stop(self):
        self.wheel("pause")

    @dbus.service.method(IFACE)
    def Next(self):
        self.wheel("next")

    @dbus.service.method(IFACE)
    def Previous(self):
        self.wheel("prev")

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, iface, prop):
        return self.props()[prop]

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        return self.props()

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ssv")
    def Set(self, iface, prop, value):
        pass

    @dbus.service.signal(dbus.PROPERTIES_IFACE, signature="sa{sv}as")
    def PropertiesChanged(self, iface, changed, invalidated):
        pass


# ---------------------------------------------------------- Bluetooth source
BT_STATUS = {"playing": "Playing", "forward-seek": "Playing", "reverse-seek": "Playing",
             "paused": "Paused", "stopped": "Stopped", "error": "Stopped"}


def sdp_bip_psm(adapter, addr):
    """The L2CAP PSM of the source's cover-art (BIP) server, from its AVRCP
    target SDP record (Additional Protocol Descriptor List). None if it
    doesn't offer cover art. Raises OSError if it can't be asked."""
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    try:
        s.settimeout(5)
        s.bind((adapter, 0))
        s.connect((addr, 1))                     # SDP
        pattern = b"\x35\x03\x19\x11\x0c"        # { UUID16 AV Remote Control Target }
        attrs = b"\x35\x03\x09\x00\x0d"          # { attribute 0x000D }
        data, cont, tid = b"", b"\x00", 1
        while True:
            params = pattern + b"\xff\xff" + attrs + cont
            s.send(struct.pack(">BHH", 0x06, tid, len(params)) + params)
            r = s.recv(4096)
            if len(r) < 7 or r[0] != 0x07:
                return None
            n = struct.unpack(">H", r[5:7])[0]
            data += r[7:7 + n]
            cont = r[7 + n:]
            if not cont or cont[0] == 0:
                break
            cont, tid = cont[:1 + cont[0]], tid + 1
    finally:
        s.close()

    def parse(b, i):
        """One SDP data element at b[i] -> ((type, value), next index)."""
        t, z = b[i] >> 3, b[i] & 7
        i += 1
        if z < 5:
            n = 0 if t == 0 else (1, 2, 4, 8, 16)[z]
        else:
            k = (1, 2, 4)[z - 5]
            n = int.from_bytes(b[i:i + k], "big")
            i += k
        raw = b[i:i + n]
        if t in (6, 7):
            items, j = [], 0
            while j < n:
                v, j = parse(raw, j)
                items.append(v)
            return ("seq", items), i + n
        if t in (1, 3):
            return ("uint" if t == 1 else "uuid", int.from_bytes(raw, "big")), i + n
        return ("other", raw), i + n

    def find(node):
        kind, val = node
        if kind != "seq":
            return None
        first = val[0] if val else None
        if (first and first[0] == "seq" and len(first[1]) >= 2 and first[1][0] == ("uuid", 0x0100)
                and first[1][1][0] == "uint" and ("seq", [("uuid", 0x0008)]) in val[1:]):
            return first[1][1][1]                # (L2CAP, psm), (OBEX)
        for v in val:
            p = find(v)
            if p:
                return p
        return None

    try:
        tree, _ = parse(data, 0)
    except (IndexError, ValueError):
        return None
    return find(tree)


class BtArt:
    """MUSIC_SOURCE=bluetooth: album art straight from the source over
    Bluetooth (AVRCP 1.6 cover art), so no app is needed for it. The image
    is fetched by auxlink-bip.py (running as the audio user, where obexd is) and
    then shown in the car exactly like the app's."""

    def __init__(self, player):
        self.player = player
        self.proc = None
        self.connected = False
        self.unsupported = False    # the source has no cover art: don't keep asking
        self.next_try = 0.0
        self.pending = None         # handle being fetched
        self.done = None            # handle last shown
        self.fails = {}             # handle -> failed fetches
        self.handle = ""            # the source's current image handle
        self.track_key = None
        self.renew_at = 0.0         # last time the cover-art session was reopened
        self.note = ""
        try:
            self.uid = pwd.getpwnam(AUDIO_USER).pw_uid
        except KeyError:
            self.uid = None
        self.file = f"/run/user/{self.uid}/auxlink-bt-art.jpg"

    def say(self, msg):
        if msg != self.note:
            log(msg)
            self.note = msg

    def send(self, **msg):
        if self.proc is None:
            if self.uid is None:
                return
            try:
                self.proc = subprocess.Popen(
                    ["runuser", "-u", AUDIO_USER, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{self.uid}",
                     f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{self.uid}/bus",
                     "python3", "/usr/local/bin/auxlink-bip.py"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
            except OSError as e:
                self.say(f"Bluetooth album art: cannot start auxlink-bip.py: {e}")
                return
            GLib.io_add_watch(self.proc.stdout.fileno(), GLib.IO_IN | GLib.IO_HUP, self.output)
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except OSError:
            self.reset()

    def reset(self):
        if self.proc:
            try:
                self.proc.kill()
            except OSError:
                pass
        self.proc, self.connected, self.pending = None, False, None

    def output(self, fd, cond):
        line = self.proc.stdout.readline() if self.proc else ""
        if not line:
            self.reset()
            return False
        try:
            msg = json.loads(line)
        except ValueError:
            return True
        if msg.get("connected"):
            self.connected = True
            self.say("Bluetooth album art: connected to the source's cover-art service")
        elif msg.get("got"):
            self.pending = None
            try:
                jpeg = open(msg["file"], "rb").read()
            except OSError as e:
                self.say(f"Bluetooth album art: cannot read the image: {e}")
                return True
            self.done = msg["got"]
            # The id includes the picture itself: a reused handle with new
            # art must still count as new.
            art_id = f'bt-{msg["got"]}-{zlib.crc32(jpeg):08x}'
            self.player.smo_art({"art": base64.b64encode(jpeg).decode(), "art_id": art_id})
        elif msg.get("error"):
            self.say(f"Bluetooth album art: {msg.get('cmd')} failed: {msg['error']}")
            if msg.get("cmd") == "connect":
                self.connected = False
            elif msg.get("cmd") == "get":
                # Usually the cover-art session died (the source drops it
                # around calls and voice search): reopen it and try again,
                # but give up on a handle that keeps failing.
                h = msg.get("handle")
                self.pending = None
                self.fails[h] = self.fails.get(h, 0) + 1
                if self.fails[h] >= 3:
                    self.done = h
                self.renew()
        return True

    def check_missing(self, key):
        if (key == self.track_key and not self.handle and self.connected
                and APP_LINK["sock"] is None and time.time() - self.renew_at > 20):
            self.say("Bluetooth album art: no picture for this song; reopening the cover-art session")
            self.renew()
        return False

    def renew(self):
        """Reopen the cover-art session on the next update."""
        self.connected = False
        self.next_try = time.time() + 2
        self.renew_at = time.time()

    def update(self, have_player, handle, track_key=""):
        """Called with the source's current state every few seconds and on
        changes. track_key identifies the song: some devices reuse the same
        image handle for a new song's art, so a new song refetches anyway."""
        if track_key != self.track_key:
            self.track_key = track_key
            had = self.done
            if self.done not in (None, "none"):
                self.done = None          # same handle, new song: fetch again
            if had is not None:
                # A new song that still has no picture 4 s on: the source
                # gives handles only while the cover-art session is open, so
                # it has most likely closed (after a call or voice search).
                GLib.timeout_add(4000, self.check_missing, track_key)
        self.handle = handle
        if APP_LINK["sock"] is not None:
            return                                # the app is sending art itself
        if not have_player:
            if self.connected:
                self.send(cmd="close")
            self.connected, self.unsupported, self.pending = False, False, None
            return
        if self.unsupported:
            return
        if not self.connected:
            if time.time() < self.next_try:
                return
            self.next_try = time.time() + 30
            try:
                psm = sdp_bip_psm(CONF.get("SOURCE_ADAPTER", "").upper(), SOURCE)
            except OSError as e:
                self.say(f"Bluetooth album art: can't read the source's services yet ({e})")
                return
            if not psm:
                self.unsupported = True
                self.say("Bluetooth album art: the source doesn't offer album art over Bluetooth "
                         "(the now-playing app can send it instead)")
                return
            self.send(cmd="connect", dest=SOURCE, source=CONF.get("SOURCE_ADAPTER", "").upper(), psm=psm)
            return
        if handle and handle not in (self.done, self.pending):
            self.pending = handle
            self.send(cmd="get", handle=handle, file=self.file)
        elif not handle and self.done not in (None, "none") and self.pending is None:
            self.done = "none"
            self.player.smo_art({"art": "", "art_id": "bt-none"})


def setup_bt_source(bus, om, player):
    """MUSIC_SOURCE=bluetooth: the source's AVRCP player (org.bluez.MediaPlayer1
    under its device object) gives track info and play state, and receives
    the wheel buttons - the same jobs the SMO app and the XIAO do when wired."""
    global BT_KEYS
    dev_part = "/dev_" + SOURCE.replace(":", "_")
    art = BtArt(player)

    def find_player():
        for path, ifaces in om.GetManagedObjects().items():
            if dev_part in str(path) and "org.bluez.MediaPlayer1" in ifaces:
                return str(path), ifaces["org.bluez.MediaPlayer1"]
        return None, None

    # Play state from the source's audio stream (A2DP transport): it starts
    # on play and goes idle on pause, reliably - unlike the AVRCP status,
    # which some devices (the SMO) leave on "playing" after a pause. The
    # car must see "Paused" then "Playing", or it ignores the new stream.
    stream = {"active_at": 0.0, "recheck": None,
              "avrcp": None, "avrcp_at": 0.0, "tstate": None, "t_at": 0.0}
    IDLE_GRACE = 1.0    # s of idle before "Paused" (track changes blip)

    def stream_state(avrcp_status=None):
        """Whichever changed last wins: the source's AVRCP status (instant,
        when the device keeps it up to date) or its audio stream (Android
        may hold the stream open a few s after a pause; the SMO left its
        status on "playing")."""
        state = None
        for path, ifaces in om.GetManagedObjects().items():
            t = ifaces.get("org.bluez.MediaTransport1")
            if t and dev_part in str(path):
                state = str(t.get("State", ""))
                break
        now = time.monotonic()
        if avrcp_status is not None and avrcp_status != stream["avrcp"]:
            stream["avrcp"], stream["avrcp_at"] = avrcp_status, now
        if state != stream["tstate"]:
            stream["tstate"], stream["t_at"] = state, now
        if stream["avrcp"] in ("paused", "stopped") and stream["avrcp_at"] >= stream["t_at"]:
            return "Paused"            # the device said pause after the stream last changed
        if state in ("active", "pending"):
            stream["active_at"] = now
            return "Playing"
        if now - stream["active_at"] < IDLE_GRACE:
            # Look again right when the grace ends, not at the next 3 s poll.
            if stream["recheck"] is None:
                def again():
                    stream["recheck"] = None
                    poll()
                    return False
                stream["recheck"] = GLib.timeout_add(int(IDLE_GRACE * 1000) + 100, again)
            return "Playing"
        return "Paused"

    def report(props):
        track = props.get("Track", {}) or {}
        art.update(True, str(track.get("ImgHandle", "") or ""),
                   f'{track.get("Title", "")}|{track.get("Artist", "")}|{track.get("Album", "")}')
        if APP_LINK["sock"] is not None:
            return                     # the app is sending richer info itself
        player.smo_update({
            "title": str(track.get("Title", "")),
            "artist": str(track.get("Artist", "")),
            "album": str(track.get("Album", "")),
            "dur": int(track.get("Duration", 0) or 0),
            "pos": int(props.get("Position", 0) or 0),
            "state": stream_state(str(props.get("Status", ""))),
        })

    def poll():
        # Never let one error end the polling (GLib drops a timeout whose
        # callback raises): the car's play state would freeze.
        try:
            poll_once()
        except Exception as e:      # noqa: BLE001
            log(f"Bluetooth source check failed: {e!r}")
        return True

    def poll_once():
        nonlocal dev_part
        global SOURCE
        if not SOURCE:
            # Paired after this started: pick it up without a restart.
            SOURCE = load_conf().get("SOURCE", "").upper()
            if not SOURCE:
                return True
            dev_part = "/dev_" + SOURCE.replace(":", "_")
            log(f"Music source paired: {SOURCE}")
        try:
            path, props = find_player()
        except dbus.DBusException:
            return True
        if path:
            report(props)
        else:
            art.update(False, "")
        return True

    def changed(iface, changes, invalidated, path=None):
        if iface in ("org.bluez.MediaPlayer1", "org.bluez.MediaTransport1") and dev_part in str(path):
            poll()      # (logs and swallows errors itself)

    def keys(cmd):
        path, props = find_player()
        if not path:
            log("Bluetooth source has no media player connected; key ignored")
            return
        ctl = dbus.Interface(bus.get_object(BLUEZ, path), "org.bluez.MediaPlayer1")
        method = {b"N": "Next", b"B": "Previous", b"S": "Stop"}.get(cmd)
        if cmd == b"P":
            method = "Pause" if stream_state() == "Playing" else "Play"
        if method:
            try:
                getattr(ctl, method)()
            except dbus.DBusException as e:
                log(f"Bluetooth source {method} failed: {e.get_dbus_message()}")

    BT_KEYS = keys
    bus.add_signal_receiver(changed, signal_name="PropertiesChanged",
                            dbus_interface=dbus.PROPERTIES_IFACE, bus_name=BLUEZ,
                            path_keyword="path")
    poll()
    GLib.timeout_add_seconds(3, poll)
    log(f"Music source: Bluetooth ({SOURCE or 'not paired yet'})")


def write_phone_flag(on):
    try:
        os.makedirs(os.path.dirname(PHONE_MEDIA_FLAG), exist_ok=True)
        with open(PHONE_MEDIA_FLAG, "w") as f:
            f.write("1" if on else "0")
    except OSError as e:
        log(f"Cannot write {PHONE_MEDIA_FLAG}: {e}")


def write_phone_mute(on):
    try:
        os.makedirs(os.path.dirname(PHONE_MUTE_FLAG), exist_ok=True)
        with open(PHONE_MUTE_FLAG, "w") as f:
            f.write("1" if on else "0")
    except OSError as e:
        log(f"Cannot write {PHONE_MUTE_FLAG}: {e}")


def write_source_state():
    try:
        with open("/run/auxlink/source-state", "w") as f:
            json.dump(SRC_STATE, f)
    except OSError:
        pass


def phone_media_monitor(bus, om, player):
    """Arbitrate the car audio between the SMO and the phone. The SMO is the
    normal source; when the phone plays its own media it takes over (so it is
    not just mixed on top of the SMO), the SMO is paused, and the car shows the
    phone's now-playing. When the phone stops, the SMO takes over again (and is
    resumed if it was playing before). The app can force a source (auto/smo/
    phone) instead of this automatic choice. Short phone sounds (notifications)
    never reach the take-over debounce, so they still just blend as before."""
    global PHONE_KEYS
    if not PHONE_ADDR:
        return
    dev_part = "/dev_" + PHONE_ADDR.replace(":", "_")
    st = {"playing": False, "since": 0.0}

    def find_player():
        for path, ifaces in om.GetManagedObjects().items():
            if dev_part in str(path) and "org.bluez.MediaPlayer1" in ifaces:
                return str(path), ifaces["org.bluez.MediaPlayer1"]
        return None, None

    def raw_playing(props):
        # Only a real media player that is actively PLAYING counts - never the
        # A2DP transport merely being "active", which Android holds open for
        # several seconds after even a short notification sound (that was
        # falsely ducking the SMO). A notification doesn't set the player to
        # "playing", so this ignores it.
        return bool(props) and str(props.get("Status", "")) == "playing"

    def phone_info(props):
        track = (props.get("Track", {}) or {}) if props else {}
        return {"title": str(track.get("Title", "")),
                "artist": str(track.get("Artist", "")),
                "album": str(track.get("Album", "")),
                "dur": int(track.get("Duration", 0) or 0),
                "pos": int(props.get("Position", 0) or 0) if props else 0,
                "state": "Playing" if raw_playing(props) else "Paused"}

    def keys(what):
        path, _ = find_player()
        if not path:
            return
        ctl = dbus.Interface(bus.get_object(BLUEZ, path), "org.bluez.MediaPlayer1")
        method = {"play": "Play", "pause": "Pause", "next": "Next", "prev": "Previous"}.get(what)
        if what == "toggle":
            method = "Pause" if st["playing"] else "Play"
        if method:
            try:
                getattr(ctl, method)()
            except dbus.DBusException as e:
                log(f"Phone {method} failed: {e.get_dbus_message()}")

    def set_active(name):
        if SRC_STATE["active"] != name:
            SRC_STATE["active"] = name
            write_source_state()

    def poll_once():
        global SOURCE_OVERRIDE
        c = load_conf()
        # Pick up Both/Merge (and other modes) from conf if the setup page
        # changed them; never let a stale Auto take-over linger in Both.
        SOURCE_OVERRIDE = normalize_override(c.get("SOURCE_OVERRIDE", SOURCE_OVERRIDE))
        if SRC_STATE["override"] != SOURCE_OVERRIDE:
            SRC_STATE["override"] = SOURCE_OVERRIDE
            write_source_state()
        priority = c.get("PHONE_MEDIA_PRIORITY", "1") == "1"
        debounce = max(0, int(c.get("PHONE_MEDIA_DEBOUNCE", "1") or 0))
        now = time.monotonic()
        path, props = find_player()
        playing_now = raw_playing(props) if path else False
        if playing_now:
            if st["since"] == 0.0:
                st["since"] = now
        else:
            st["since"] = 0.0
        st["playing"] = playing_now
        # Take-over needs the phone's AVRCP "playing" held for `debounce` s
        # (just cushions a flicker; 0 = instant). Release is immediate.
        stable = playing_now and now - st["since"] >= debounce

        # want_phone: the phone owns the car audio (SMO paused). mute_phone: the
        # phone's media is silenced so it doesn't blend into the SMO.
        # Both/Merge: always mix — never pause or drop the SMO for phone media.
        if mixes_phone_and_smo(SOURCE_OVERRIDE):
            want_phone, mute_phone = False, False
        elif SOURCE_OVERRIDE == "phone":
            want_phone, mute_phone = bool(path), False
        elif SOURCE_OVERRIDE == "auto":
            want_phone = priority and (stable or (player.phone_active and playing_now))
            mute_phone = False                          # notifications still blend
        else:                                           # media: SMO only, but let
            want_phone = False                          # phone notifications blend -
            mute_phone = playing_now                    # mute only its actual music
        if player.in_call:
            want_phone, mute_phone = False, False

        if want_phone and not player.phone_active:
            player.phone_take()
            write_phone_flag(True)
            set_active("phone")
            app_send({"media": "pause"})         # stop the SMO's own player (e.g. Spotify)
        elif not want_phone and player.phone_active:
            resume = player.smo_was_playing
            player.phone_release()
            write_phone_flag(False)
            set_active("smo")
            # Car-off drops the phone at this same moment — never send play then
            # (that was unpausing an already-paused SMO when you left the car).
            car_off = os.path.exists("/run/auxlink/car-off")
            if car_off:
                if resume or mixes_phone_and_smo(SOURCE_OVERRIDE):
                    log("Phone media released while car off; not resuming the SMO")
            else:
                # Both/Merge (or leaving Auto): resume SMO if it was playing before
                # take-over, or if we are mixing and the app still wants music.
                if resume or mixes_phone_and_smo(SOURCE_OVERRIDE):
                    if resume or player.app_state == "Playing" or player.present:
                        app_send({"media": "play"})
        write_phone_mute(mute_phone)
        # Mix mode: while the phone plays into the car mix, keep the car
        # "Playing" (see effective_state) so pausing the SMO doesn't make the
        # Tesla mute the whole stream - the phone included. Re-publish when it
        # flips so the car follows promptly.
        mix_playing = (mixes_phone_and_smo(SOURCE_OVERRIDE) and playing_now
                       and not player.phone_active and not player.in_call)
        if mix_playing != player.phone_mix_playing:
            player.phone_mix_playing = mix_playing
            log(f"Mix: phone media {'playing' if mix_playing else 'stopped'} "
                f"(override={SOURCE_OVERRIDE}, phone_status={'playing' if playing_now else 'not'})")
            if not player.phone_active:
                want = player.effective_state()
                if want != player.status:
                    player.status = want
                    player.publish()
        # Show the phone's own now-playing (text + its art, or the music-symbol
        # placeholder) while it plays and the SMO is paused in mix mode. The SMO
        # taking the display back when it plays again is handled in smo_update;
        # here we hand it back when the phone itself stops.
        # Only hand the car's display to the phone when the SMO is REALLY not the
        # music source: the app isn't Playing AND no real SMO sound is arriving.
        # app_state alone is too loose - apps like YouTube under-report Playing,
        # so while live SMO audio plays the phone's AVRCP (still "Playing" from a
        # short burst) would wrongly park the phone cover / music-note placeholder
        # over the SMO's own now-playing. present is the SMO input sound flag
        # (the XIAO/I2S line), so the phone's own audio never trips it.
        smo_is_source = player.app_state == "Playing" or player.present
        show_meta = mix_playing and not smo_is_source
        if show_meta:
            if not player.mix_phone_meta:
                player.mix_phone_meta = True
                log("Mix: SMO paused, phone playing - showing the phone's now-playing")
            player.phone_update(phone_info(props))
        elif player.mix_phone_meta:
            player.mix_phone_meta = False
            log("Mix: phone no longer the shown source - back to the SMO")
            player.show_smo_meta()
        if player.phone_active:
            player.phone_update(phone_info(props))
        return True

    def poll():
        try:
            poll_once()
        except Exception as e:      # noqa: BLE001
            log(f"Phone media check failed: {e!r}")
        return True

    def changed(iface, changes, invalidated, path=None):
        if iface in ("org.bluez.MediaPlayer1", "org.bluez.MediaTransport1") and dev_part in str(path):
            poll()

    PHONE_KEYS = keys
    bus.add_signal_receiver(changed, signal_name="PropertiesChanged",
                            dbus_interface=dbus.PROPERTIES_IFACE, bus_name=BLUEZ,
                            path_keyword="path")
    write_phone_flag(False)
    write_source_state()
    poll()
    GLib.timeout_add_seconds(1, poll)
    log(f"Phone media arbiter on (phone {PHONE_ADDR or 'not set'})")


# ---------- calls and texts on the music device (the AuxLink app) ----------
CALL_INFO_FILE = "/run/auxlink/call-info.json"   # written by hfp-relay
CALL_CMD_FILE = "/run/auxlink/call-cmd"          # read by hfp-relay
DTMF_FILE = "/run/auxlink/dtmf"                   # queued keypad tones, drained by hfp-relay


# Queued JSON for the music-device app while USB/BT is down after a reconnect.
# Mirrored notifs (and calls/texts) that arrive in the gap used to be written
# into a half-dead serial buffer and only appear minutes later — or dropped.
APP_PENDING = []          # list of (deadline_monotonic, line_bytes)
APP_PENDING_MAX = 40
APP_PENDING_TTL = 180.0   # seconds


def app_link_live():
    """True when the AuxLink app on the music device is actually reading us."""
    if MUSIC_SOURCE == "usbc":
        return FD is not None and (time.time() - VOLUME["last_line"] < 25)
    if MUSIC_SOURCE == "bluetooth":
        return APP_LINK.get("sock") is not None
    return False


def _app_pending_add(line):
    now = time.monotonic()
    APP_PENDING.append((now + APP_PENDING_TTL, line))
    while len(APP_PENDING) > APP_PENDING_MAX:
        APP_PENDING.pop(0)


def _app_send_now(line):
    if MUSIC_SOURCE == "usbc" and FD is not None:
        send(line)
        return True
    sock = APP_LINK.get("sock")
    if sock is not None:
        try:
            sock.sendall(line)
            return True
        except OSError as e:
            log(f"App link write failed: {e}")
            return False
    return False


def flush_app_pending():
    """Deliver queued notifs/calls once the music device is linked again."""
    if not APP_PENDING or not app_link_live():
        return False
    now = time.monotonic()
    keep, sent = [], 0
    for deadline, line in APP_PENDING:
        if deadline < now:
            continue
        if _app_send_now(line):
            sent += 1
        else:
            keep.append((deadline, line))
    APP_PENDING[:] = keep
    if sent:
        log(f"Flushed {sent} queued app message(s) after reconnect")
    return False  # for GLib.idle_add


def app_send(obj):
    """A line for the AuxLink app. Only links that carry data back to it:
    USB-C (its serial port) and Bluetooth. Not the XIAO: bytes to it are
    key presses.

    After a phone/SMO reconnect the serial link is often up before the app is
    reading. Important messages (notif / call / text) are queued and flushed
    when the app's heartbeat returns, instead of sitting silently for minutes.
    """
    line = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
    important = any(k in obj for k in ("notif", "call", "text"))
    if not app_link_live():
        if important:
            _app_pending_add(line)
            kind = next((k for k in ("notif", "call", "text") if k in obj), "?")
            log(f"app_send queued ({kind}): music device not linked yet")
        return False
    return _app_send_now(line)


class Notify:
    """Incoming calls (with the caller's name from the synced contacts) and
    new texts, passed to the app as notifications (SMO_NOTIFY=1)."""

    def __init__(self):
        try:
            home = pwd.getpwnam(AUDIO_USER).pw_dir
        except KeyError:
            home = "/nonexistent"
        self.pb = os.path.join(home, "phonebook/telecom/pb.vcf")
        self.store = os.path.join(home, ".local/share/auxlink/messages.json")
        self.names, self.pb_mtime = {}, None
        self.call_mtime = self.store_mtime = None
        self.seen = {m.get("handle") for m in self.messages()}
        self.last_call = None

    @staticmethod
    def key(number):
        d = "".join(c for c in str(number) if c.isdigit())
        return d[-9:] if len(d) >= 6 else d

    @staticmethod
    def phone_number(s):
        """A real phone number, not an app's caller ID."""
        return bool(re.fullmatch(r"\+?[\d\s()./-]{3,20}", s.strip())) and \
            len(re.sub(r"\D", "", s)) <= 15

    def name_of(self, number):
        try:
            t = os.stat(self.pb).st_mtime
        except OSError:
            return ""
        if t != self.pb_mtime:
            self.pb_mtime, self.names, fn = t, {}, ""
            try:
                for line in open(self.pb, encoding="utf-8", errors="replace"):
                    u = line.upper()
                    if u.startswith("BEGIN:VCARD"):
                        fn = ""
                    elif u.startswith("FN") and ":" in line:
                        fn = line.split(":", 1)[1].strip()
                    elif u.startswith("TEL") and ":" in line and fn:
                        self.names.setdefault(self.key(line.split(":", 1)[1]), fn)
            except OSError:
                pass
        return self.names.get(self.key(number), "")

    def messages(self):
        try:
            return json.load(open(self.store))
        except (OSError, ValueError):
            return []

    def tick(self):
        if CONF.get("SMO_NOTIFY", "1") != "1":
            return True
        try:
            self.check_call()
            self.check_texts()
        except Exception as e:   # never stop the timer
            log(f"Notify: {e}")
        return True

    def check_call(self):
        try:
            t = os.stat(CALL_INFO_FILE).st_mtime
        except OSError:
            return
        if t == self.call_mtime:
            return
        self.call_mtime = t
        try:
            info = json.load(open(CALL_INFO_FILE))
        except (OSError, ValueError):
            return
        state, number = info.get("state", "idle"), info.get("number", "")
        name = info.get("name", "")
        if (state, number, name) == self.last_call:
            return
        self.last_call = (state, number, name)
        if number and not self.phone_number(number):
            # Messenger, WhatsApp etc. calls: the phone sends the app's own
            # ID (often a long code) where the number goes. Not worth showing.
            number, name = "", name or "Internet call"
        app_send({"call": state, "number": number,
                  "name": (self.name_of(number) if number else "") or name})

    def check_texts(self):
        try:
            t = os.stat(self.store).st_mtime
        except OSError:
            return
        if t == self.store_mtime:
            return
        self.store_mtime = t
        for m in reversed(self.messages()):
            h = m.get("handle")
            if not h or h in self.seen:
                continue
            self.seen.add(h)
            # Inbox backfill on MAP reconnect sets notify=False so old SMS
            # don't flood the head unit. Only live new texts (notify True /
            # missing on older store entries) pop up.
            if m.get("notify") is False:
                continue
            sender = m.get("sender") or self.name_of(m.get("number", "")) or m.get("number", "")
            app_send({"text": {"from": sender, "number": m.get("number", ""), "body": m.get("text", "")}})


class PhoneLink:
    """The app's Phone and Messages screens (USB-C), using the phone through
    this Pi: contacts and recent calls (synced from the phone by pbap-sync),
    texts (auxlink-messages), dialing (hfp-relay) and sending texts (queued
    in the outbox auxlink-messages sends from, like the car's replies)."""
    OUTBOX = "/run/auxlink/outbox"
    SENT = "/var/lib/auxlink/app-sent.json"
    CHUNK = 6000          # bytes of items per line (the serial link and its buffer)

    def __init__(self):
        try:
            home = pwd.getpwnam(AUDIO_USER).pw_dir
        except KeyError:
            home = "/nonexistent"
        self.book = os.path.join(home, "phonebook/telecom")
        self.store = os.path.join(home, ".local/share/auxlink/messages.json")
        self.queue = []          # lines waiting to go to the app, paced
        self.pending = {}        # outbox id -> app's id for each text being sent
        GLib.timeout_add(100, self.pump)
        GLib.timeout_add(1000, self.check_sent)

    # ---- requests from the app ----
    def handle(self, info):
        try:
            if info.get("req") == "phone":
                self.send_list("contacts", self.contacts())
                self.send_list("favourites", self.contacts("fav.vcf"))
                self.send_list("recents", self.recents())
            elif info.get("req") == "messages":
                self.send_messages()
            elif "dial" in info:
                self.dial(str(info["dial"]))
            elif "dtmf" in info:
                self.dtmf(str(info["dtmf"]))
            elif "sms" in info:
                self.sms(info["sms"])
        except Exception as e:      # never break the app link
            log(f"Phone screen request failed: {e}")

    def dial(self, number):
        number = re.sub(r"[^0-9+*#]", "", number)
        if not number:
            return
        log(f"App: call {number}")
        try:
            os.makedirs(os.path.dirname(CALL_CMD_FILE), exist_ok=True)
            with open(CALL_CMD_FILE, "w") as f:
                f.write("dial " + number)
        except OSError as e:
            log(f"Cannot write {CALL_CMD_FILE}: {e}")

    def dtmf(self, digits):
        """Keypad presses during a call (press numbers for menus): queued for
        hfp-relay, which sends each as a DTMF tone (AT+VTS) to the phone. Append
        (not overwrite) so a quick sequence isn't lost."""
        digits = re.sub(r"[^0-9*#A-D]", "", digits.upper())
        if not digits:
            return
        log(f"App: DTMF {digits}")
        try:
            os.makedirs(os.path.dirname(DTMF_FILE), exist_ok=True)
            with open(DTMF_FILE, "a") as f:
                f.write(digits)
        except OSError as e:
            log(f"Cannot write {DTMF_FILE}: {e}")

    def sms(self, m):
        to = re.sub(r"[^0-9+*#]", "", str(m.get("to") or ""))
        text = str(m.get("text") or "").strip()
        app_id = str(m.get("id") or "")
        if not to or not text:
            app_send({"sms_result": {"id": app_id, "ok": False, "error": "no number or text"}})
            return
        if CONF.get("MESSAGES", "0") != "1":
            app_send({"sms_result": {"id": app_id, "ok": False,
                                     "error": "Text messages are off in the Pi's settings"}})
            return
        rid = "A%X" % int(time.time() * 1000)
        body = self.bmessage(to, text)
        try:
            os.makedirs(self.OUTBOX, exist_ok=True)
            with open(os.path.join(self.OUTBOX, rid + ".bmsg"), "wb") as f:
                f.write(body)
            with open(os.path.join(self.OUTBOX, rid + ".json.tmp"), "w") as f:
                json.dump({"charset": "utf8", "to": to, "text": text, "from": "app"}, f)
            os.replace(os.path.join(self.OUTBOX, rid + ".json.tmp"), os.path.join(self.OUTBOX, rid + ".json"))
        except OSError as e:
            app_send({"sms_result": {"id": app_id, "ok": False, "error": str(e)}})
            return
        self.pending[rid] = app_id
        self.remember({"id": app_id, "to": to, "text": text,
                       "time": time.strftime("%Y%m%dT%H%M%S"), "ts": time.time(), "status": "sending"})
        log(f"App: text to {to}: {text[:60]}")

    @staticmethod
    def bmessage(to, text):
        """An outgoing text in MAP's bMessage format (the phone sends it)."""
        msg = "BEGIN:MSG\r\n" + text.replace("\r\n", "\n").replace("\n", "\r\n") + "\r\nEND:MSG\r\n"
        return ("BEGIN:BMSG\r\nVERSION:1.0\r\nSTATUS:READ\r\nTYPE:SMS_GSM\r\n"
                "FOLDER:TELECOM/MSG/OUTBOX\r\n"
                "BEGIN:VCARD\r\nVERSION:2.1\r\nN:\r\nTEL:\r\nEND:VCARD\r\n"
                "BEGIN:BENV\r\n"
                f"BEGIN:VCARD\r\nVERSION:2.1\r\nN:\r\nTEL:{to}\r\nEND:VCARD\r\n"
                "BEGIN:BBODY\r\nCHARSET:UTF-8\r\n"
                f"LENGTH:{len(msg.encode())}\r\n{msg}"
                "END:BBODY\r\nEND:BENV\r\nEND:BMSG\r\n").encode()

    def check_sent(self):
        """Result of each text the app sent (auxlink-messages writes .done)."""
        for rid, app_id in list(self.pending.items()):
            done = os.path.join(self.OUTBOX, rid + ".done")
            try:
                result = open(done).read().strip() or "error"
            except OSError:
                continue
            ok = result == "ok"
            err = "" if ok else result.replace("error: ", "", 1)
            app_send({"sms_result": {"id": app_id, "ok": ok, "error": err}})
            self.remember({"id": app_id, "status": "sent" if ok else "failed", "error": err})
            log(f"App text {'sent' if ok else 'NOT sent: ' + err}")
            for ext in (".bmsg", ".json", ".done"):
                try:
                    os.remove(os.path.join(self.OUTBOX, rid + ext))
                except OSError:
                    pass
            del self.pending[rid]
        return True

    def remember(self, item):
        """Texts sent from the app, so conversations show both sides."""
        try:
            sent = json.load(open(self.SENT))
        except (OSError, ValueError):
            sent = []
        for old in sent:
            if old.get("id") == item["id"]:
                old.update(item)
                break
        else:
            sent.append(item)
        sent = sent[-100:]
        try:
            os.makedirs(os.path.dirname(self.SENT), exist_ok=True)
            with open(self.SENT + ".tmp", "w") as f:
                json.dump(sent, f, ensure_ascii=False)
            os.replace(self.SENT + ".tmp", self.SENT)
        except OSError as e:
            log(f"Cannot save sent texts: {e}")

    # ---- data for the app ----
    @staticmethod
    def vcards(path):
        """vCards from a PBAP file as lists of (name;params, value) lines."""
        try:
            raw = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            return []
        raw = re.sub(r"\r?\n[ \t]", "", raw)                 # unfold
        raw = re.sub(r"=\r?\n", "", raw)                      # quoted-printable soft breaks
        cards, cur = [], None
        for line in raw.splitlines():
            u = line.upper()
            if u.startswith("BEGIN:VCARD"):
                cur = []
            elif u.startswith("END:VCARD"):
                if cur is not None:
                    cards.append(cur)
                cur = None
            elif cur is not None and ":" in line and not u.startswith("PHOTO"):
                k, v = line.split(":", 1)
                if "QUOTED-PRINTABLE" in k.upper():
                    import quopri
                    v = quopri.decodestring(v.encode()).decode("utf-8", "replace")
                cur.append((k, v.strip()))
        return cards

    @staticmethod
    def card_name(card):
        for k, v in card:
            if k.upper().split(";")[0] == "FN" and v:
                return v
        for k, v in card:
            if k.upper().split(";")[0] == "N" and v.strip(";"):
                return " ".join(p for p in v.split(";")[1::-1] if p).strip()
        return ""

    def contacts(self, book="pb.vcf"):
        out = []
        for card in self.vcards(os.path.join(self.book, book)):
            name = self.card_name(card)
            tels = []
            for k, v in card:
                ku = k.upper()
                if ku.split(";")[0] == "TEL" and v:
                    kind = ("mobile" if "CELL" in ku else "home" if "HOME" in ku
                            else "work" if "WORK" in ku else "")
                    if [kind, v] not in tels:
                        tels.append([kind, v])
            if tels and name:
                out.append({"n": name, "t": tels})
        out.sort(key=lambda c: c["n"].lower())
        return out

    def recents(self):
        out = []
        for card in self.vcards(os.path.join(self.book, "cch.vcf")):
            num = kind = when = ""
            for k, v in card:
                ku = k.upper()
                if ku.split(";")[0] == "TEL" and not num:
                    num = v
                elif ku.startswith("X-IRMC-CALL-DATETIME"):
                    when = v
                    kind = ("missed" if "MISSED" in ku else "in" if "RECEIVED" in ku
                            else "out" if "DIALED" in ku else "")
            if num or self.card_name(card):
                out.append({"n": self.card_name(card), "num": num, "k": kind, "at": when})
        return out[:60]

    def send_messages(self):
        try:
            inbox = json.load(open(self.store))
        except (OSError, ValueError):
            inbox = []
        try:
            sent = json.load(open(self.SENT))
        except (OSError, ValueError):
            sent = []
        def ts(m):
            # The moment (seconds since 1970): what the app shows in its own
            # time zone. Older records only have the Pi's local time.
            if m.get("ts"):
                return m["ts"]
            try:
                return time.mktime(time.strptime(m.get("time", "")[:15], "%Y%m%dT%H%M%S"))
            except ValueError:
                return 0
        try:      # your sent texts from the phone's Sent folder (auxlink-messages)
            phone_sent = json.load(open(self.store.replace("messages.json", "messages-sent.json")))
        except (OSError, ValueError):
            phone_sent = []

        def key(num, text):
            d = re.sub(r"\D", "", num or "")
            return (d[-9:], (text or "").strip())
        items = [{"in": 1, "who": m.get("sender") or "", "num": m.get("number") or "",
                  "text": m.get("text") or "", "at": m.get("time") or "", "ts": ts(m)} for m in inbox]
        items += [{"in": 0, "num": m.get("number") or "", "text": m.get("text") or "",
                   "at": m.get("time") or "", "ts": ts(m)} for m in phone_sent]
        on_phone = {key(m.get("number"), m.get("text")) for m in phone_sent}
        # Sent from Phone Link: shown until the phone's Sent folder has them
        # (and always when they failed, with why).
        items += [{"in": 0, "num": m.get("to") or "", "text": m.get("text") or "",
                   "at": m.get("time") or "", "ts": ts(m), "st": m.get("status") or ""} for m in sent
                  if m.get("status") != "sent" or key(m.get("to"), m.get("text")) not in on_phone]
        self.send_list("messages", items, {"enabled": CONF.get("MESSAGES", "0") == "1"})

    def send_list(self, kind, items, extra=None):
        """Big lists go as several lines ({kind: [...], part, parts})."""
        chunks, cur, size = [], [], 0
        for it in items:
            n = len(json.dumps(it, ensure_ascii=False).encode())
            if cur and size + n > self.CHUNK:
                chunks.append(cur)
                cur, size = [], 0
            cur.append(it)
            size += n
        chunks.append(cur)
        for i, c in enumerate(chunks):
            line = {kind: c, "part": i, "parts": len(chunks)}
            if extra:
                line.update(extra)
            self.queue.append(line)

    def pump(self):
        # Pace big lists so the serial buffer (which drops past 64 KB) keeps up.
        while self.queue and len(OUT) < 16384:
            app_send(self.queue.pop(0))
        return True


PHONE = {"link": None}


def set_clock(c):
    """The music device's time zone and clock (from its network or GPS):
    the Pi has no clock of its own and usually no internet in the car, and
    it starts in UTC. Message times (for the car too) and logs then match."""
    def run():
        tz = str(c.get("tz") or "")
        if re.fullmatch(r"[A-Za-z]+(/[A-Za-z0-9_+-]+)+", tz) and os.path.exists("/usr/share/zoneinfo/" + tz):
            try:
                cur = os.path.realpath("/etc/localtime").split("/zoneinfo/", 1)[-1]
            except OSError:
                cur = ""
            if cur != tz:
                r = subprocess.run(["timedatectl", "set-timezone", tz], capture_output=True, text=True)
                if r.returncode == 0:
                    log(f"Time zone set to {tz} (from the music device)")
                    os.environ.pop("TZ", None)
                    time.tzset()
                    # The texts service stamps times in local time: restart it
                    # so new texts use the new zone (it's not the car's service).
                    subprocess.run(["/usr/sbin/runuser", "-u", AUDIO_USER, "--", "env",
                                    f"XDG_RUNTIME_DIR=/run/user/{pwd.getpwnam(AUDIO_USER).pw_uid}",
                                    "systemctl", "--user", "restart", "auxlink-messages"],
                                   capture_output=True)
        try:
            now = float(c.get("now") or 0) / 1000
        except (TypeError, ValueError):
            now = 0
        if now > 1.7e9:
            synced = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                    capture_output=True, text=True).stdout.strip() == "yes"
            if not synced and abs(now - time.time()) > 120:
                if subprocess.run(["date", "-s", "@%d" % int(now)], capture_output=True).returncode == 0:
                    log("Clock set from the music device (no internet time here)")
    threading.Thread(target=run, daemon=True).start()


def web_api(path, body=None, timeout=10):
    """The setup page's own API (pairing, forget, connect, check): the app's
    Bluetooth and audio controls use the same code as the page."""
    import urllib.request
    import urllib.error
    req = urllib.request.Request("http://127.0.0.1/api/" + path,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    pw = load_conf().get("WEB_PASSWORD", "")
    if pw:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"app:{pw}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return {"error": json.loads(e.read()).get("error") or str(e)}
        except ValueError:
            return {"error": str(e)}
    except (OSError, ValueError) as e:
        return {"error": f"setup page not reachable: {e}"}


def web_update(data):
    """POST a raw update zip to the Pi's own setup-page update endpoint (the
    same one the page's Update button uses), so a zip pushed over the app link
    installs exactly like an uploaded one."""
    import urllib.request
    import urllib.error
    req = urllib.request.Request("http://127.0.0.1/api/update", data=data,
                                 headers={"Content-Type": "application/zip"})
    pw = load_conf().get("WEB_PASSWORD", "")
    if pw:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"app:{pw}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return {"error": json.loads(e.read()).get("error") or str(e)}
        except ValueError:
            return {"error": str(e)}
    except (OSError, ValueError) as e:
        return {"error": f"update endpoint not reachable: {e}"}


# A Pi update pushed from the app over the link, in base64 chunks.
FW = {"parts": None, "n": 0, "ver": ""}


def handle_fw(fw):
    """{"fw": {"op": "begin"/"data"/"end", ...}} from the app: collect the
    base64 chunks of an update zip and install it on "end"."""
    op = fw.get("op")
    if op == "begin":
        FW["parts"] = []
        FW["n"] = int(fw.get("n", 0) or 0)
        FW["ver"] = str(fw.get("ver", ""))
        log(f"App: receiving Pi update v{FW['ver']} ({FW['n']} chunks)")
    elif op == "data":
        if FW.get("parts") is not None:
            FW["parts"].append(str(fw.get("b", "")))
    elif op == "end":
        parts = FW.get("parts")
        FW["parts"] = None
        if not parts:
            app_send({"fw_result": {"ok": False, "msg": "no data received"}})
            return

        def run(ver=FW["ver"]):
            try:
                data = base64.b64decode("".join(parts))
            except (ValueError, TypeError) as e:
                GLib.idle_add(lambda: (app_send({"fw_result": {"ok": False, "msg": f"bad data: {e}"}}), False)[-1])
                return
            log(f"App: installing Pi update v{ver} ({len(data) // 1024} KB) pushed over the link")
            r = web_update(data)
            ok = not r.get("error")
            msg = r.get("error") or f"installing v{ver}; the Pi will restart its services"
            GLib.idle_add(lambda: (app_send({"fw_result": {"ok": ok, "msg": msg}}), False)[-1])
        threading.Thread(target=run, daemon=True).start()


def load_conf():
    conf = {}
    try:
        for line in open("/etc/auxlink.conf"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return conf


def bt_status():
    """Car / phone / music source and the pairing window, for the app."""
    st = web_api("state", timeout=8)
    if "error" in st:
        return {"error": st["error"]}
    conf = st.get("conf", {})
    out = {"window": st.get("window"), "source_kind": conf.get("MUSIC_SOURCE", "")}
    for role in ("car", "phone", "source"):
        d = st.get(role) or {}
        out[role] = {"name": d.get("name", ""), "address": d.get("address", ""),
                     "paired": bool(d.get("paired")), "connected": bool(d.get("connected"))}
    return out


def audio_flow(player):
    """The music's path right now, as INPUT / PROCESSING / OUTPUT steps, each
    ok / warn / bad / idle with a detail line (like the setup page's check,
    but from what is known live)."""
    def item(sec, title, detail, st):
        return {"sec": sec, "title": title, "detail": detail, "st": st}
    out = []
    playing = player.status == "Playing"
    # ---- INPUT: the music device ----
    app_ok = time.time() - VOLUME["last_line"] < 15
    track = " - ".join(x for x in (player.title, player.artist) if x and x not in ("Screenmate", "SMO"))
    out.append(item("input", "Music device (Phone Link)",
                    ("Connected" if app_ok else "No word from the app") + (f"  ·  {track}" if track else ""),
                    "ok" if app_ok else "warn"))
    if MUSIC_SOURCE == "usbc":
        state = ""
        for u in glob.glob("/sys/class/udc/*/state"):
            try:
                state = open(u).read().strip()
            except OSError:
                pass
        try:
            card = bool(re.search(r"UAC[12]", open("/proc/asound/cards").read()))
        except OSError:
            card = False
        usbc_detail = ("Connected" if state == "configured" else (state or "no USB-C port")) + \
            ("  ·  48 kHz 16-bit stereo sound card" if card else "  ·  sound card missing")
        usbc_st = "ok" if state == "configured" and card else "bad"
        # Live health: silent while the app wants music — warn only (no auto re-plug).
        want_play = player.app_state == "Playing" or player.status == "Playing"
        if usbc_st == "ok" and want_play and not player.present and not player.phone_active:
            usbc_detail = "Silent while playing — use Re-plug USB-C or unplug the cable"
            usbc_st = "warn"
        if USBC_SILENT.get("note") and time.time() - USBC_SILENT.get("note_at", 0) < 120:
            usbc_detail += "  ·  " + USBC_SILENT["note"]
            if usbc_st == "ok":
                usbc_st = "warn"
        out.append(item("input", "USB-C to the Pi", usbc_detail, usbc_st))
    sound = player.present
    if player.phone_active:
        out.append(item("input", "Sound from the music device",
                        "The phone's media is the source now — the SMO path is idle on purpose", "ok"))
    else:
        out.append(item("input", "Sound from the music device",
                        "Arriving" if sound else ("Silent (paused)" if not playing else "Silent, but it should be playing"),
                        "ok" if sound else ("idle" if not playing else "bad")))
    # ---- PROCESSING: the Pi ----
    try:
        loop = subprocess.run(["pgrep", "-f", "pw-loopback.*to_tesla"], capture_output=True).returncode == 0
    except OSError:
        loop = False
    if player.phone_active:
        out.append(item("processing", "Pi audio link", "The phone is playing straight to the car", "ok"))
    else:
        out.append(item("processing", "Pi audio link",
                        "Streaming to the car" if loop else ("Stopped (music paused)" if not playing else "Not running"),
                        "ok" if loop else ("idle" if not playing else "bad")))
    # ---- OUTPUT: Bluetooth to the car ----
    car = CONF.get("CAR", "").upper()
    connected, tstate, codec = False, "", ""
    try:
        om = dbus.Interface(dbus.SystemBus().get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        dev = car.replace(":", "_")
        for path, ifaces in om.GetManagedObjects().items():
            if path.endswith("dev_" + dev) and "org.bluez.Device1" in ifaces:
                connected = connected or bool(ifaces["org.bluez.Device1"].get("Connected"))
            t = ifaces.get("org.bluez.MediaTransport1")
            if t and ("dev_" + dev) in path:
                tstate = str(t.get("State", ""))
                codec = {0: "SBC", 1: "MP3", 2: "AAC", 255: "aptX"}.get(int(t.get("Codec", 0)), "")
    except dbus.DBusException:
        pass
    spec = ""
    try:
        pw = pwd.getpwnam(AUDIO_USER)
        r = subprocess.run(["/usr/sbin/runuser", "-u", AUDIO_USER, "--", "env",
                            f"XDG_RUNTIME_DIR=/run/user/{pw.pw_uid}", "pactl", "list", "sinks"],
                           capture_output=True, text=True, timeout=5)
        block = ""
        for b in r.stdout.split("Sink #"):
            if "bluez_output." + car.replace(":", "_") in b:
                block = b
        m = re.search(r"Sample Specification: \S+ (\d+)ch (\d+)Hz", block)
        if m:
            spec = f"{int(m.group(2)) // 1000} kHz {'stereo' if m.group(1) == '2' else m.group(1) + ' ch'}"
        m = re.search(r'api\.bluez5\.codec = "([^"]+)"', block)
        if m:
            codec = m.group(1).upper().replace("_", "-")
    except (OSError, KeyError, subprocess.TimeoutExpired):
        pass
    out.append(item("output", "Bluetooth to the car",
                    "Not connected" if not connected else "  ·  ".join(x for x in (
                        {"active": "Streaming", "pending": "Starting", "idle": "Idle"}.get(tstate, "Connected"),
                        codec, spec) if x),
                    "bad" if not connected else ("ok" if tstate == "active" else ("idle" if not playing else "warn"))))
    # Playing with sound, or paused and quiet, is consistent. Mix mode holds
    # the car on Playing while the phone is the only sound, so a quiet SMO
    # then is expected, not a fault.
    told = player.status
    if player.phone_mix_playing and not sound:
        told = "Playing (phone in the mix; music device is quiet)"
    elif player.phone_active:
        told = player.status + " (phone is the source)"
    told_ok = playing == bool(sound) or player.phone_mix_playing or player.phone_active
    out.append(item("output", "Car is told", told, "ok" if told_ok else "warn"))
    return out


def pi_status():
    """The Pi's network and basics, for the app's AuxLink tab."""
    def nm(*args):
        try:
            return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=3).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""
    st = {"wifi": "off", "ssid": "", "signal": None, "ip": "", "setup_wifi": False, "eth_ip": ""}
    for line in nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device").splitlines():
        parts = line.split(":")
        if len(parts) < 4:
            continue
        dev, kind, state, con = parts[0], parts[1], parts[2], ":".join(parts[3:])
        if dev == "wlan0":
            if con == "auxlink-setup" and state == "connected":
                st["setup_wifi"] = True
                st["wifi"] = "setup"
                st["ip"] = "10.42.0.1"
            elif state == "connected":
                st["wifi"] = "connected"
                st["ssid"] = nm("-g", "802-11-wireless.ssid", "connection", "show", con) or con
                st["ip"] = nm("-g", "IP4.ADDRESS", "device", "show", "wlan0").split("|")[0].split("/")[0]
                for w in nm("-t", "-f", "ACTIVE,SIGNAL", "device", "wifi").splitlines():
                    if w.startswith("yes:"):
                        try:
                            st["signal"] = int(w.split(":")[1])
                        except ValueError:
                            pass
            elif state.startswith("connecting"):
                st["wifi"] = "connecting"
            elif state in ("disconnected", "unavailable"):
                st["wifi"] = "disconnected" if state == "disconnected" else "off"
        elif kind == "ethernet" and state == "connected":
            st["eth_ip"] = nm("-g", "IP4.ADDRESS", "device", "show", dev).split("|")[0].split("/")[0]
    try:
        st["version"] = open("/usr/local/share/auxlink/VERSION").read().strip()
    except OSError:
        st["version"] = ""
    try:
        st["uptime"] = int(float(open("/proc/uptime").read().split()[0]))
    except (OSError, ValueError):
        st["uptime"] = 0
    st["host"] = socket.gethostname()
    st["source_override"] = SRC_STATE["override"]   # auto | smo | phone
    st["source_active"] = SRC_STATE["active"]       # smo | phone (what owns the car audio)
    st["has_phone"] = bool(PHONE_ADDR)
    return st


def app_command(player, cmd):
    """A button in the AuxLink app (over USB via the XIAO, or Bluetooth)."""
    if cmd == "ping":
        return                      # the app saying it is connected (nothing playing)
    if cmd in ("answer", "decline"):
        log(f"App: {cmd} the call")
        try:
            os.makedirs(os.path.dirname(CALL_CMD_FILE), exist_ok=True)
            with open(CALL_CMD_FILE, "w") as f:
                f.write(cmd)
        except OSError as e:
            log(f"Cannot write {CALL_CMD_FILE}: {e}")
        return
    if cmd == "fix":
        log("App: fix sound - restarting the car's stream")
        player.kick_audio()
    elif cmd == "usbc-replug":
        log("App: force USB-C re-plug")
        if MUSIC_SOURCE == "usbc":
            USBC_SILENT["note"] = "USB-C re-plug requested from the app"
            USBC_SILENT["note_at"] = time.time()
            usbc_repair(force=True)
        else:
            log("usbc-replug: MUSIC_SOURCE is not usbc — ignored")
    elif cmd == "reboot":
        log("App: restart the Pi")
        try:
            with open("/run/auxlink/events.log", "a") as f:
                f.write(time.strftime("%H:%M:%S ") + "Restarting the Pi (from the Phone Link app)\n")
        except OSError:
            pass
        # A moment's delay so the app's command finishes cleanly first.
        subprocess.Popen(["sh", "-c", "sleep 2; systemctl reboot"], start_new_session=True)
    elif cmd == "setup":
        log("App: turn on the setup Wi-Fi")
        try:
            os.makedirs(os.path.dirname(SETUP_WIFI_FILE), exist_ok=True)
            with open(SETUP_WIFI_FILE, "w") as f:
                f.write(str(time.time()))
        except OSError as e:
            log(f"Cannot write {SETUP_WIFI_FILE}: {e}")
    elif cmd == "wifi-on":
        log("App: Wi-Fi on (known networks, then setup)")
        r = web_api("wifi/on")
        if r.get("error"):
            log("wifi-on: " + r["error"])
    elif cmd == "wifi-off":
        log("App: Wi-Fi off")
        r = web_api("wifi/radio-off")
        if r.get("error"):
            log("wifi-off: " + r["error"])
    elif cmd == "wifi-known":
        log("App: search known Wi-Fi networks")
        r = web_api("wifi/known")
        if r.get("error"):
            log("wifi-known: " + r["error"])
    elif cmd == "wifi-setup":
        log("App: force the setup Wi-Fi on")
        r = web_api("wifi/setup-force")
        if r.get("error"):
            log("wifi-setup: " + r["error"])
    elif cmd in ("source-auto", "source-media", "source-phone", "source-both",
                 "source-merge"):
        global SOURCE_OVERRIDE
        SOURCE_OVERRIDE = normalize_override(cmd.split("-", 1)[1])
        SRC_STATE["override"] = SOURCE_OVERRIDE
        write_source_state()
        persist_override(SOURCE_OVERRIDE)
        # Leaving Auto/Phone take-over for Both/Merge: clear exclusive flag now
        # so auxlink-audio keeps the SMO stream on the next tick.
        if mixes_phone_and_smo(SOURCE_OVERRIDE) and player.phone_active:
            resume = player.smo_was_playing
            player.phone_release()
            write_phone_flag(False)
            SRC_STATE["active"] = "smo"
            write_source_state()
            if resume or player.app_state == "Playing" or player.present:
                app_send({"media": "play"})
            log("App: Both/Merge — released phone take-over; SMO keeps playing")
        log(f"App: music source set to {SOURCE_OVERRIDE}")
    else:
        log(f"App: unknown command {cmd!r}")


class AppLink(dbus.service.Object):
    """Bluetooth serial service for the now-playing app (Bluetooth source)."""

    def __init__(self, bus, on_data):
        super().__init__(bus, APP_PATH)
        self.on_data = on_data

    @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device, fd, props):
        addr = str(device).rsplit("dev_", 1)[-1].replace("_", ":").upper()
        sock = socket.socket(fileno=fd.take())
        if addr != SOURCE:
            log(f"Now-playing app link from {addr} refused (not the music source)")
            sock.close()
            return
        self.drop()
        sock.setblocking(False)
        APP_LINK["sock"] = sock
        APP_LINK["watch"] = GLib.io_add_watch(sock.fileno(), GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
                                              self.event)
        log("Now-playing app connected over Bluetooth (track info + album art)")

    def event(self, fd, cond):
        data = b""
        if cond & GLib.IO_IN:
            try:
                data = APP_LINK["sock"].recv(4096)
            except BlockingIOError:
                return True
            except OSError:
                data = b""
        if not data:
            APP_LINK["watch"] = None
            self.drop()
            log("Now-playing app disconnected; using the source's own track info")
            return False
        self.on_data(data)
        return True

    @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
    def RequestDisconnection(self, device):
        self.drop()

    @staticmethod
    def drop():
        if APP_LINK["watch"]:
            GLib.source_remove(APP_LINK["watch"])
        if APP_LINK["sock"] is not None:
            try:
                APP_LINK["sock"].close()
            except OSError:
                pass
        APP_LINK["sock"] = APP_LINK["watch"] = None


class NotifLink(dbus.service.Object):
    """Bluetooth serial service the AuxLink app connects to in forwarder mode
    (on the phone) to mirror the phone's notifications. Each JSON line it sends
    is relayed to the music device's app as {"notif": {...}}.

    Stage 3: the music device can send {"notif_action": {...}} back; we write
    that line to the phone so the forwarder can fire the Notification.Action
    (reply / mark read) on the original notification."""

    def __init__(self, bus, relay, on_phoneart=None):
        super().__init__(bus, NOTIF_PATH)
        self.relay = relay
        self.on_phoneart = on_phoneart   # the phone app's own now-playing artwork
        self.sock = None
        self.watch = None
        self.buf = bytearray()

    @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device, fd, props):
        addr = str(device).rsplit("dev_", 1)[-1].replace("_", ":").upper()
        sock = socket.socket(fileno=fd.take())
        if PHONE_ADDR and addr != PHONE_ADDR:
            log(f"Notification forwarder link from {addr} refused (not the phone)")
            sock.close()
            return
        self.drop()
        sock.setblocking(False)
        self.sock = sock
        self.buf = bytearray()
        self.watch = GLib.io_add_watch(sock.fileno(), GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.event)
        log(f"Notification forwarder connected ({addr})")

    def event(self, fd, cond):
        data = b""
        if cond & GLib.IO_IN:
            try:
                data = self.sock.recv(4096)
            except BlockingIOError:
                return True
            except OSError:
                data = b""
        if not data:
            self.drop()
            log("Notification forwarder disconnected")
            return False
        self.buf += data
        while b"\n" in self.buf:
            line, _, rest = bytes(self.buf).partition(b"\n")
            self.buf = bytearray(rest)
            line = line.strip()
            if not line:
                continue
            try:
                info = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(info, dict) and "notif" in info:
                self.relay({"notif": info["notif"]})
            elif isinstance(info, dict) and "phoneart" in info and self.on_phoneart:
                self.on_phoneart(info["phoneart"])
        return True

    def to_phone(self, obj):
        """Send one JSON line to the phone forwarder (reply / mark-read / mute)."""
        if self.sock is None:
            log("notif to phone: forwarder not connected")
            return False
        try:
            self.sock.sendall((json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8"))
            return True
        except OSError as e:
            log(f"notif to phone failed: {e}")
            self.drop()
            return False

    @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
    def RequestDisconnection(self, device):
        self.drop()

    def drop(self):
        if self.watch:
            GLib.source_remove(self.watch)
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = self.watch = None


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    player = Player(bus)
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), "org.freedesktop.DBus.ObjectManager")
    registered = set()

    def try_register(path, ifaces):
        a = ifaces.get("org.bluez.Adapter1")
        if path in registered or "org.bluez.Media1" not in ifaces or not a:
            return
        if str(a.get("Address", "")).upper() != CAR_ADAPTER:
            return
        dbus.Interface(bus.get_object(BLUEZ, path), "org.bluez.Media1").RegisterPlayer(
            dbus.ObjectPath(PATH), player.props())
        registered.add(path)
        log(f"Registered player on {path} (car adapter {CAR_ADAPTER})")

    for path, ifaces in om.GetManagedObjects().items():
        try_register(path, ifaces)

    def added(path, ifaces):
        # Media1 appears separately from Adapter1; look at the whole object.
        try_register(path, om.GetManagedObjects().get(path, {}))

    def removed(path, ifaces):
        if path in registered and ("org.bluez.Media1" in ifaces or "org.bluez.Adapter1" in ifaces):
            registered.discard(path)
            log(f"Car adapter {path} went away; will re-register when it returns")

    om.connect_to_signal("InterfacesAdded", added)
    om.connect_to_signal("InterfacesRemoved", removed)
    if not registered:
        log(f"Car adapter {CAR_ADAPTER} not present yet; waiting for it")

    # When the car reconnects (leave the car and come back) it re-reads the
    # now-playing text but doesn't refetch the cover image until the next track
    # change, so the art is missing until then. Watch the car's Connected
    # property and re-announce the art once the link has settled.
    car_dev = "dev_" + CONF.get("CAR", "").upper().replace(":", "_") if CONF.get("CAR") else ""
    car_conn = {"up": None}

    def car_props_changed(iface, changed, invalidated, path=None):
        if iface != "org.bluez.Device1" or not car_dev or car_dev not in (path or ""):
            return
        if "Connected" in changed:
            up = bool(changed["Connected"])
            was = car_conn["up"]
            car_conn["up"] = up
            if up and was is not True:   # (re)connected
                for delay in (4000, 9000):   # two tries: land after the car re-subscribes
                    GLib.timeout_add(delay, player.reannounce_art)
                # A fresh drive: re-arm the USB-C cold-start watchdog. The SMO
                # may have just powered the Pi and not be ready to drive the
                # sound card yet; give it a grace window, then re-advertise.
                USBC_BOOT.update(ever_sound=False, attempts=0, said=False,
                                 since=time.monotonic())

    if car_dev:
        bus.add_signal_receiver(car_props_changed, signal_name="PropertiesChanged",
                                dbus_interface="org.freedesktop.DBus.Properties",
                                bus_name=BLUEZ, path_keyword="path", arg0="org.bluez.Device1")

    buf = bytearray()
    mic = {"on": False, "seen": 0.0}
    usbc_mic = UsbcMic() if MUSIC_SOURCE == "usbc" else None

    def set_mic(on):
        if on:
            mic["seen"] = time.time()
        if on == mic["on"]:
            return
        mic["on"] = on
        log("SMO mic " + ("opened: borrowing the car's mic" if on else "closed"))
        if usbc_mic:
            usbc_mic.start() if on else usbc_mic.stop()
        try:
            with open(MIC_REQUEST_FILE, "w") as f:
                f.write("1" if on else "0")
        except OSError as e:
            log(f"Cannot write {MIC_REQUEST_FILE}: {e}")

    set_mic(True)   # make sure the file starts out matching...
    set_mic(False)  # ...the closed state

    def mic_watchdog():
        if mic["on"] and time.time() - mic["seen"] > MIC_TIMEOUT:
            log("No mic refresh from the XIAO")
            set_mic(False)
        return True

    GLib.timeout_add(250, mic_watchdog)

    # USB-C stays plugged in, whatever Phone Link is doing: nothing here
    # re-plugs it. The serial port is read (and reopened every 3 s if it
    # drops) all the time, so the moment Phone Link sends anything, it works.

    if usbc_mic:
        def usbc_mic_poll():
            if usbc_mic.host_recording():
                set_mic(True)            # also the refresh the watchdog wants
            elif mic["on"]:
                set_mic(False)
            return True
        GLib.timeout_add(300, usbc_mic_poll)

    # Pause the SMO's music when the car has really gone (so Spotify, running
    # on the always-powered SMO, doesn't keep playing in the background after
    # you leave). auxlink-reconnect sets /run/auxlink/car-off once the car has
    # been gone long enough and the vehicle is stationary - the same moment it
    # drops the phone - and removes it when the car returns. The SMO stays
    # powered, so the app link is still up to carry the pause.
    CAR_OFF_FLAG = "/run/auxlink/car-off"
    car_left = {"flagged": os.path.exists(CAR_OFF_FLAG)}

    def car_off_watch():
        present = os.path.exists(CAR_OFF_FLAG)
        if present and not car_left["flagged"]:
            car_left["flagged"] = True
            if load_conf().get("PAUSE_ON_CAR_OFF", "1") == "1":
                # Forget any "resume SMO after phone media" intent — the phone is
                # dropped at this same moment, and that release used to send play.
                player.smo_was_playing = False
                already = (
                    player.status != "Playing"
                    and player.app_seen[1] != "Playing"
                    and not player.present
                )
                if already:
                    log("Car gone; SMO already paused — leaving it paused")
                else:
                    log("Car gone; pausing the music so it doesn't play on after you leave")
                    # Explicit pause (not play/pause toggle) via the Phone Link app.
                    app_send({"media": "pause"})
                    player.status = player.app_state = "Paused"
                    player.paused_at = time.monotonic()
                    player.publish()
        elif not present and car_left["flagged"]:
            car_left["flagged"] = False
        return True

    GLib.timeout_add(1000, car_off_watch)

    def readable(fd, cond):
        try:
            data = os.read(fd, 1024)
        except BlockingIOError:
            return True
        except OSError as e:
            log(f"Serial read error: {e}")
            return True
        return feed(data)

    def feed(data):
        nonlocal buf
        buf += data
        # Mic tokens from the XIAO can land anywhere, even inside a JSON
        # line (0x01 never appears in the text itself).
        while True:
            i = buf.find(b"\x01")
            if i < 0:
                break
            if len(buf) - i < 3:
                break                     # token still arriving
            if buf[i + 1:i + 2] == b"M":
                set_mic(buf[i + 2:i + 3] == b"1")
            del buf[i:i + 3]
        while b"\n" in buf:
            line, _, rest = bytes(buf).partition(b"\n")
            buf = bytearray(rest)
            line = line.strip()
            if not line:
                continue
            try:
                info = json.loads(line.decode("utf-8", "replace"))
                # The app sends a line at least every 5 s while connected: the
                # first after a long gap means the SMO has (re)connected.
                now = time.time()
                if info.get("ctl"):
                    APP_CTL["seen"] = now
                    try:
                        APP_CTL["ver"] = int(info["ctl"])
                    except (TypeError, ValueError):
                        pass
                if now - VOLUME["last_line"] > 20:
                    smo_volume_max("the SMO connected")
                elif info.get("ctl") and "pending" in VOLUME:
                    # A held "volume max" (see smo_volume_max): Phone Link has
                    # now said it can do it. Only if the request is recent.
                    why, at = VOLUME.pop("pending")
                    if now - at < 120:
                        smo_volume_max(why)
                VOLUME["last_line"] = now
                if now - APP_SEEN_AT[0] > 5:
                    # For the debug log: when Phone Link last spoke.
                    APP_SEEN_AT[0] = now
                    try:
                        with open("/run/auxlink/app-seen", "w"):
                            pass
                    except OSError:
                        pass
                # USB/BT (re)linked: deliver notifs that arrived during the gap.
                if APP_PENDING:
                    GLib.idle_add(flush_app_pending)
                if "clock" in info:
                    set_clock(info["clock"])
                elif "moving" in info:
                    # The SMO app's view of whether the vehicle is moving (from
                    # the car's location). auxlink-reconnect reads this file (and
                    # its mtime for freshness) to avoid dropping the phone while
                    # the car is still moving.
                    try:
                        os.makedirs("/run/auxlink", exist_ok=True)
                        with open(MOVING_FILE, "w") as f:
                            f.write("1" if info["moving"] else "0")
                    except OSError as e:
                        log(f"Cannot write {MOVING_FILE}: {e}")
                elif "fw" in info:
                    handle_fw(info["fw"])
                elif info.get("req") == "pi":
                    # All off the main loop: pi_status runs several nmcli
                    # calls, and this loop also carries the wheel buttons,
                    # now-playing and the car-mic audio for voice search.
                    def more():
                        pi = pi_status()
                        GLib.idle_add(lambda: (app_send({"pi": pi}), False)[-1])
                        bt, flow = bt_status(), audio_flow(player)
                        GLib.idle_add(lambda: (app_send({"bt": bt}), app_send({"flow": flow}), False)[-1])
                    threading.Thread(target=more, daemon=True).start()
                elif "bt_do" in info:
                    def do(a=info["bt_do"]):
                        action = str(a.get("action", ""))
                        if action not in ("pair", "pair/cancel", "forget", "connect"):
                            return
                        r = web_api(action, {"role": a.get("role", ""), "seconds": 120}, timeout=15)
                        log(f"App: Bluetooth {action} {a.get('role', '')}: {r.get('error') or 'ok'}")
                        bt = bt_status()
                        GLib.idle_add(lambda: (app_send({"bt_result": {"action": action, "error": r.get("error", "")}}),
                                               app_send({"bt": bt}), False)[-1])
                    threading.Thread(target=do, daemon=True).start()
                elif info.get("req") == "check":
                    def chk(fix=bool(info.get("fix"))):
                        r = web_api("check", {"fix": fix}, timeout=150)
                        text = r.get("output") or r.get("error") or ""
                        GLib.idle_add(lambda: (app_send({"check": {"fix": fix, "output": text}}), False)[-1])
                    threading.Thread(target=chk, daemon=True).start()
                elif "notif_action" in info:
                    # Head unit → phone: fire a Notification.Action (reply / mark read).
                    link = NOTIF_LINK.get("link")
                    if link is not None:
                        link.to_phone({"notif_action": info["notif_action"]})
                    else:
                        log("notif_action: forwarder service not registered")
                elif "notif_mute" in info:
                    # Head unit → phone: permanently mute a package in the forwarder.
                    link = NOTIF_LINK.get("link")
                    if link is not None:
                        link.to_phone({"notif_mute": info["notif_mute"]})
                        log("notif_mute: " + str((info.get("notif_mute") or {}).get("pkg", "")))
                    else:
                        log("notif_mute: forwarder service not registered")
                elif PHONE["link"] and ("req" in info or "dial" in info or "dtmf" in info or "sms" in info):
                    PHONE["link"].handle(info)
                elif "cmd" in info:
                    app_command(player, str(info["cmd"]))
                elif "art" in info:
                    player.smo_art(info)
                else:
                    player.smo_update(info)
            except (ValueError, TypeError) as e:
                log(f"Bad line from SMO: {line[:80]!r} ({e})")
        if len(buf) > 131072:      # an album-art line is ~20 KB; this is far beyond
            buf = bytearray()
        return True

    def watch_port():
        global FD
        if FD is None:
            FD = open_port()
            if FD is None:
                return True               # try again shortly
        GLib.io_add_watch(FD, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, port_event)
        log(f"Reading track info from {PORT}")
        return False

    def port_event(fd, cond):
        global FD, OUT_WATCH
        if cond & (GLib.IO_HUP | GLib.IO_ERR) and not cond & GLib.IO_IN:
            # The USB-C host went away (or the port vanished): reopen later.
            # Drop any half-written buffer so a stale notif can't appear minutes
            # later when a new FD becomes writable.
            try:
                os.close(FD)
            except OSError:
                pass
            FD = None
            OUT.clear()
            if OUT_WATCH is not None:
                GLib.source_remove(OUT_WATCH)
                OUT_WATCH = None
            GLib.timeout_add_seconds(3, watch_port)
            return False
        return readable(fd, cond)

    if PORT:
        if watch_port():
            GLib.timeout_add_seconds(3, watch_port)

    phone_media_monitor(bus, om, player)   # SMO <-> phone source arbitration

    # Notification forwarder service (the phone's AuxLink app connects here to
    # mirror its notifications). Always on, regardless of the music source.
    # Pin a fixed RFCOMM channel so BlueZ actually listens and publishes SDP;
    # auth is relaxed so a bonded phone can open the channel directly.
    notif_link = NotifLink(bus, app_send, player.phone_art)
    NOTIF_LINK["link"] = notif_link
    try:
        dbus.Interface(bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.ProfileManager1") \
            .RegisterProfile(NOTIF_PATH, NOTIF_UUID, dbus.Dictionary({
                "Name": "auxlink notifications",
                "Role": "server",
                "Channel": dbus.UInt16(NOTIF_CHANNEL),
                "RequireAuthentication": dbus.Boolean(False),
                "RequireAuthorization": dbus.Boolean(False),
            }, signature="sv"))
        log(f"Notification forwarder service registered (RFCOMM channel {NOTIF_CHANNEL})")
    except dbus.DBusException as e:
        log(f"Cannot register the notification service: {e.get_dbus_message()}")

    if MUSIC_SOURCE == "bluetooth":
        setup_bt_source(bus, om, player)
        app_link = AppLink(bus, feed)
        try:
            dbus.Interface(bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.ProfileManager1") \
                .RegisterProfile(APP_PATH, APP_UUID, dbus.Dictionary({
                    "Name": "auxlink now playing",
                    "Role": "server",
                    "Channel": dbus.UInt16(APP_CHANNEL),
                    "RequireAuthentication": dbus.Boolean(False),
                    "RequireAuthorization": dbus.Boolean(False),
                }, signature="sv"))
            log(f"Now-playing app service registered (Bluetooth, RFCOMM channel {APP_CHANNEL})")
        except dbus.DBusException as e:
            log(f"Cannot register the now-playing app service: {e.get_dbus_message()}")

    # The car's mic from hfp-relay (8 kHz s16le) -> mu-law frames to the XIAO.
    try:
        os.unlink(MIC_SOCKET)
    except OSError:
        pass
    msock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    msock.bind(MIC_SOCKET)
    msock.setblocking(False)

    def mic_audio(fd, cond):
        try:
            data = msock.recv(4096)
        except OSError:
            return True
        if usbc_mic:
            if mic["on"]:
                if usbc_mic.proc is None:
                    usbc_mic.start()
                usbc_mic.write(data[:len(data) & ~1])
            return True
        if not mic["on"] or len(OUT) > OUT_LIMIT:
            return True                   # SMO not listening, or port backed up
        pcm = array.array("h")
        pcm.frombytes(data[:len(data) & ~1])
        if sys.byteorder != "little":
            pcm.byteswap()
        u = bytes(ULAW[x & 0xFFFF] for x in pcm)
        for k in range(0, len(u), 255):
            chunk = u[k:k + 255]
            send(bytes([0x01, len(chunk)]) + chunk)
        return True

    GLib.io_add_watch(msock.fileno(), GLib.IO_IN, mic_audio)

    def poll_call():
        try:
            busy = open(CALL_STATE_FILE).read().strip() == "1"
        except OSError:
            busy = False
        player.call_state(busy)
        try:
            present = open(PRESENT_FILE).read().strip() == "1"
        except OSError:
            present = False
        player.sound_check(present)
        player.check_pending_play()
        player.voice_check()
        return True

    GLib.timeout_add(CALL_POLL_MS, poll_call)
    player.write_play_state()
    player.cover_check()
    GLib.timeout_add(1000, player.cover_check)
    GLib.timeout_add(500, Notify().tick)

    USBC_BOOT["since"] = time.monotonic()

    def usbc_boot_watchdog():
        """Cold-start race recovery (MUSIC_SOURCE=usbc): the SMO powers the Pi,
        so on a car start the Pi advertises its sound card before the SMO's USB
        host / Phone Link are ready. If audio never starts for a drive, re-plug
        the gadget in software (what restarting the Pi or SMO does by hand).
        Stands down for good once sound has arrived once this drive."""
        if MUSIC_SOURCE != "usbc" or load_conf().get("USBC_AUTO_REPLUG", "1") == "0":
            return True
        if player.present:
            USBC_BOOT["ever_sound"] = True
        # Only the cold-start window: never touch a link that has worked, and
        # never during a call or while the phone's media owns the car audio.
        if USBC_BOOT["ever_sound"] or player.phone_active or player.in_call:
            return True
        if car_conn["up"] is not True:
            return True            # no car yet: nothing to play to
        grace = int(load_conf().get("USBC_REPLUG_GRACE", "60") or 60)
        if time.monotonic() - USBC_BOOT["since"] < grace:
            return True            # let the SMO finish booting first
        configured, card = usbc_host_state()
        link = app_link_live()
        want = player.app_state == "Playing" or player.status == "Playing"
        # Stuck if the host isn't using the card: it never enumerated / the app
        # serial never came up, or it is configured but silent while we want to
        # play. A booted, ready SMO shows up as link-live + audio within the
        # grace window, so reaching here means the link is genuinely dead.
        stuck = (not configured) or (not card) or (not link) or (want and not player.present)
        if not stuck:
            return True
        if not USBC_BOOT["said"]:
            USBC_BOOT["said"] = True
            log(f"USB-C: no audio since this car start (host {'configured' if configured else 'not configured'}, "
                f"card {'present' if card else 'missing'}, app link {'live' if link else 'down'}) "
                f"- will re-advertise the gadget to wake the SMO's audio")
        max_tries = int(load_conf().get("USBC_REPLUG_MAX", "3") or 3)
        every = int(load_conf().get("USBC_REPLUG_EVERY", "60") or 60)
        if USBC_BOOT["attempts"] >= max_tries:
            return True            # gave it a fair go; leave the manual path
        if time.monotonic() - USBC_BOOT["last"] < every:
            return True
        USBC_BOOT["last"] = time.monotonic()
        USBC_BOOT["attempts"] += 1
        log(f"USB-C cold-start re-advertise {USBC_BOOT['attempts']}/{max_tries} "
            "(same as restarting the Pi, without the reboot)")
        USBC_SILENT["note"] = f"auto re-plug {USBC_BOOT['attempts']}/{max_tries} (no audio since car start)"
        USBC_SILENT["note_at"] = time.time()
        usbc_repair(force=True)
        return True

    if MUSIC_SOURCE == "usbc":
        GLib.timeout_add_seconds(10, usbc_boot_watchdog)

    if MUSIC_SOURCE == "usbc":
        PHONE["link"] = PhoneLink()
    GLib.MainLoop().run()


if __name__ == "__main__":
    sys.exit(main())
