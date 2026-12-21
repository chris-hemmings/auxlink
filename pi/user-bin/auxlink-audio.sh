#!/bin/bash
# Keeps music flowing to the car:
#   music input --pw-loopback--> car's Bluetooth (A2DP) output
# The music input is whatever MUSIC_SOURCE selects: the XIAO over I2S
# (wired), a phone/player streaming to the Pi over Bluetooth, or the Pi's
# USB-C port as a USB sound card.
#
# It behaves like a phone: the car only plays a Bluetooth stream it sees START
# (AVDTP start) while it is ready and the source says "Playing". A stream that
# started too early - mid-reconnect, or one that simply ran on through a call -
# is accepted but stays silent. So the stream runs only while the car is
# ready AND the SMO is playing AND there is no call, and every start is a
# fresh one (new loopback) with music in it:
#   * car (re)connects  -> wait until it is ready (HFP set up, or 12 s),
#                          then start it like after a call (see below)
#   * SMO plays         -> start (auxlink-media has already told the car
#                          "Playing" when it writes PLAY_FILE)
#   * SMO pauses        -> hold the stream STREAM_HOLD_SEC (app switches),
#                          then stop + suspend (car sees pause)
#   * call / phone media -> stop immediately (phone media does not suspend)
#
# AUDIO_HUB=1 (default) runs a different, more phone-like topology: the SMO
# feeds a null sink ($HUB) and a single PERMANENT loopback carries its monitor
# to the car. That car loop stops ONLY for a call - a plain pause or an
# SMO<->phone source switch just changes what the SMO feeds in, so the car's
# A2DP stream never stops/suspends and so never loses the right channel. The
# phone's own media goes through a dedicated phone->car pw-loopback into the
# same car sink (not via the hub), so an idle SMO never suspends the phone's
# A2DP. The classic single-loopback path below runs when AUDIO_HUB=0 or if the
# hub cannot be created (automatic fallback). See the hub_stream function.
# A suspend/resume of the car's sink under a live pw-loopback leaves that
# loopback's RIGHT channel silent until it is recreated. The car loop is
# rebuilt on heals; the phone loop must be dropped at the same moments (and
# on car resume even when HUB_HEALS=0) or phone audio stays left-only.
#
# A car can also accept a stream and play SILENCE with everything on the Pi
# looking healthy, which nothing here can detect: the Tesla does that to a
# stream started after a call (seen at 1 s and at 5 s, SBC and SBC-XQ), and
# plays it after a restart with music flowing. So after a call, music waits
# call_settle and the stream is then restarted once, 1 s after it starts
# (the quick version: the mono moment it causes is ~0.3 s). If it is ever silent anyway, pressing play in the car while we stream
# (auxlink-media writes KICK_FILE) restarts the stream - what "Check and fix"
# does.
. /usr/local/lib/auxlink/common.sh
while [ -z "$CAR" ] || [ -z "$CAR_ADAPTER" ]; do sleep 5; . /etc/auxlink.conf; done

PLAY_FILE=/run/auxlink/play          # "1"/"0" from auxlink-media (missing = play)
# Not every app reports its play state to the SMO app (YouTube often does
# not), so sound actually arriving on the music input also counts as playing.
# Published for auxlink-media, which then tells the car "Playing".
PRESENT_FILE=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/auxlink-audio-present
# Touched once the car's stream runs again after a call: auxlink-media holds
# the music source's "play" until then, so no music is missed.
READY_FILE=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/auxlink-stream-ready
PRESENT=0; LAST_SOUND=0; NEXT_LEVEL=0
CAR_SLC_FILE=/run/auxlink/car-slc    # "1" once hfp-relay has the car's HFP set up
KICK_FILE=/run/auxlink/audio-kick    # touched by auxlink-media when the car presses play
KICK_SEEN=$(stat -c %Y "$KICK_FILE" 2>/dev/null || echo 0)
RECHECK=""        # why the stream is restarted (play pressed in the car)
RECHECK_AT=0      # when to do it (0 = not pending)
CALL_ENDED_AT=0; WAS_CALL=0; WAS_PHONE=0
# s after a call / voice search before the car's stream restarts (the car
# leaves call mode; the silent restart that follows covers the rest). Editable
# on the setup page (CALL_SETTLE). Separate from the page's "Resume music after
# a call", which is when the SOURCE is played again (wired: auxlink-media holds
# it until this stream runs anyway). Too low and the Tesla swallows the first
# second of music while it's still leaving call mode.
call_settle() { echo "${CALL_SETTLE:-2}"; }
# Keep the car A2DP stream up across short SMO pause / silent gaps (app
# switches, Spotify buffering). Calls and phone-media take-over still stop
# immediately. 0 = old behaviour (stop as soon as should_stream is false).
stream_hold() { echo "${STREAM_HOLD_SEC:-20}"; }
HOLD_UNTIL=0
LOOP=""; LOOP_SINK_ID=""; LOOP_INPUT=""; LOOP_STARTED=0; UNLINKED=0; GONE=2; NO_CARD=0; NOT_ACTIVE=0; LAST_NUDGE=0
CONNECTED_AT=0; WAITING_SAID=""; NEXT_STEREO=0; STEREO_BAD=0; STOPPED_FOR=""; CAR_SUSP=0
# Hub pipeline (AUDIO_HUB=1): the SMO feeds a null sink ($HUB) and one permanent
# loopback carries the hub to the car; it stops only for a call, so pauses and
# source switches never drop the car's A2DP stream. The phone's own media goes
# to the car through its OWN loopback (phone -> car), always consumed, so its
# A2DP transport never suspends and it keeps playing through an SMO pause.
HUB=auxlink_hub
FEED_LOOP=""; FEED_INPUT=""; CAR_LOOP=""; CAR_LOOP_SINK_ID=""; CAR_LOOP_STARTED=0
# The phone's own media goes to the car through OUR loopback (phone -> car), so
# its A2DP transport is always consumed and never suspends. PHONE_SRC is its
# bluez_input node, found each loop.
PHONE_LOOP=""; PHONE_LOOP_SRC=""; PHONE_LOOP_SINK_ID=""; PHONE_LOOP_STARTED=0; PHONE_SRC=""
NEXT_PHONE_STEREO=0; PHONE_STEREO_BAD=0; PHONE_HEAL_COUNT=0
HUB_MODE=""   # which path ran last iteration (1=hub, 0=classic), to switch cleanly
HUB_FRESH=0   # recreate the hub once per start so property changes take effect
XQ_FAILS=0   # SBC-XQ attempts since this script started (never reset by a disconnect)
INPUT=""; INPUT_SAID=""
# A Bluetooth music source must become an INPUT (not a stream WirePlumber
# plays straight to the default speaker, which may be the car - that would
# bypass this loopback and play twice). Only that one device: other phones'
# media (e.g. the Oppo's) still mixes into the car's audio as before.
WP_RULE=${XDG_CONFIG_HOME:-$HOME/.config}/wireplumber/wireplumber.conf.d/83-auxlink-music-source.conf
wp_rule() {
  local want=""
  if [ "${MUSIC_SOURCE:-wired}" = bluetooth ] && [ -n "$SOURCE" ]; then
    want="# Written by auxlink-audio: the music source is an input, not a playback stream.
monitor.bluez.rules = [
  {
    matches = [ { node.name = \"~bluez_input.${SOURCE//:/_}.*\" } ]
    actions = { update-props = { bluez5.media-source-role = \"input\", node.autoconnect = false } }
  }
]"
  fi
  local have; have=$(cat "$WP_RULE" 2>/dev/null)
  [ "$have" = "$want" ] && return
  if [ -n "$want" ]; then mkdir -p "$(dirname "$WP_RULE")"; printf '%s\n' "$want" > "$WP_RULE"
  else rm -f "$WP_RULE"; fi
  [ -z "$have" ] && [ -z "$want" ] && return
  echo "Music source changed: restarting WirePlumber to apply it"
  stop_loop
  systemctl --user restart wireplumber
  sleep 3
}

# In hub mode the phone's own media must NOT be auto-routed by WirePlumber: we
# loop it to the car ourselves (phone -> car) so its A2DP transport is always
# consumed and never suspends/mutes. Mark its input role=input + autoconnect
# off so only our loopback consumes it (no double audio). Removed (and the
# phone auto-routes normally again) when AUDIO_HUB=0.
PHONE_WP_RULE=${XDG_CONFIG_HOME:-$HOME/.config}/wireplumber/wireplumber.conf.d/84-auxlink-phone.conf
phone_wp_rule() {
  local want=""
  if [ "${AUDIO_HUB:-1}" = 1 ] && [ -n "$PHONE" ]; then
    want="# Written by auxlink-audio: the phone's media is an input we loop back to
# the car ourselves; don't let WirePlumber auto-route it.
monitor.bluez.rules = [
  {
    matches = [ { node.name = \"~bluez_input.${PHONE//:/_}.*\" } ]
    actions = { update-props = { bluez5.media-source-role = \"input\", node.autoconnect = false } }
  }
]"
  fi
  local have; have=$(cat "$PHONE_WP_RULE" 2>/dev/null)
  [ "$have" = "$want" ] && return
  if [ -n "$want" ]; then mkdir -p "$(dirname "$PHONE_WP_RULE")"; printf '%s\n' "$want" > "$PHONE_WP_RULE"
  else rm -f "$PHONE_WP_RULE"; fi
  echo "Phone routing rule changed: restarting WirePlumber to apply it"
  stop_loop
  systemctl --user restart wireplumber
  sleep 3
}

# A phone call, or the car's mic borrowed for voice search (the car is in
# call mode for that too).
car_busy() { in_call || [ "$(cat /run/auxlink/mic-active 2>/dev/null)" = 1 ]; }
# The loop's idle wait, cut short when a call (or the car mic) starts while
# music streams to the car: the car must see its music stream stop before
# hfp-relay opens call audio to it (the Tesla ends call audio that arrives
# while music is still streaming), and hfp-relay waits for exactly that.
nap() {
  local i
  for i in $(seq $(( $1 * 5 ))); do
    { [ -n "$CAR_LOOP" ] || [ -n "$LOOP" ]; } && car_busy && return
    sleep 0.2
  done
}
# The phone's own media has taken over the car audio (auxlink-media decides
# this): stop the SMO loopback so they don't play at once, but DON'T suspend
# the car's sink - the phone's own stream is using it.
# Both/Merge must never drop the SMO stream — ignore a stale take-over flag.
phone_media() {
  [ "$(cat /run/auxlink/phone-media 2>/dev/null)" = 1 ] || return 1
  ov=$(sed -n 's/.*"override"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
         /run/auxlink/source-state 2>/dev/null | head -1)
  case "$ov" in both|merge) return 1 ;; esac
  return 0
}
stop_loop() {
  [ -n "$LOOP" ] && kill "$LOOP" 2>/dev/null; LOOP=""; LOOP_SINK_ID=""
  # Also tear down the hub loops, so every classic teardown point (disconnect,
  # no input, sink recreated, EXIT) tears the hub pipeline down too.
  [ -n "$FEED_LOOP" ] && kill "$FEED_LOOP" 2>/dev/null; FEED_LOOP=""; FEED_INPUT=""
  [ -n "$CAR_LOOP" ] && kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""; CAR_LOOP_SINK_ID=""
  [ -n "$PHONE_LOOP" ] && kill "$PHONE_LOOP" 2>/dev/null; PHONE_LOOP=""; PHONE_LOOP_SRC=""; PHONE_LOOP_SINK_ID=""
}
linked() {
  local links; links=$(timeout 5 pw-link -l 2>/dev/null)
  echo "$links" | grep -A2 "^$INPUT:capture_FL" | grep -q "smo_capture:" &&
  echo "$links" | grep -A2 "^$INPUT:capture_FR" | grep -q "smo_capture:" &&
  echo "$links" | grep -A2 "^to_tesla:output_FL" | grep -q "bluez_output" &&
  echo "$links" | grep -A2 "^to_tesla:output_FR" | grep -q "bluez_output"
}
# Last resort only (rate-limited): pause/resume the car's stream WITH music
# flowing (a car whose stream resumes to silence stays silent), then recreate
# the loopback (the suspend silences its right channel).
nudge() {
  timeout 5 pactl suspend-sink "$1" 1; sleep 0.5; timeout 5 pactl suspend-sink "$1" 0
  sleep 1; stop_loop
}
# The planned restart: the same pause/resume of the car's stream, done with
# the music INPUT muted - the car only needs the stream to stop and start
# again, and the resume's mono side effect (on the old loopback) is then
# silent. The fresh loopback started next unmutes it: stereo straight away.
# (The input, not the car output: muting that would change the car's volume.)
RESTART_MUTED=""
quick_restart() {
  timeout 5 pactl set-source-mute "$INPUT" 1 && RESTART_MUTED=$INPUT
  timeout 5 pactl suspend-sink "$1" 1; sleep 0.2; timeout 5 pactl suspend-sink "$1" 0
  sleep 0.2; stop_loop
}
# Start the loopback (input -> car). The caller has lifted any suspend.
start_loop() {
  [ "$1" = muted ] || unmute_input
  pw-loopback -c 2 -m '[ FL FR ]' \
              --capture-props="target.object=$INPUT node.name=smo_capture audio.position=[ FL FR ]" \
              --playback-props="target.object=$SINK node.name=to_tesla audio.position=[ FL FR ]" &
  LOOP=$!; LOOP_SINK_ID=$SINK_ID; LOOP_INPUT=$INPUT; LOOP_STARTED=$(date +%s); UNLINKED=0; NOT_ACTIVE=0; STEREO_BAD=0
  # Check the stereo early after a fresh start: a mono (right-silent) loopback
  # right after a connect/restart should self-heal in a few seconds, not ~10.
  NEXT_STEREO=$((LOOP_STARTED + 2))
  echo "Streaming to $SINK"
}
unmute_input() {
  [ -n "$RESTART_MUTED" ] && timeout 5 pactl set-source-mute "$RESTART_MUTED" 0
  RESTART_MUTED=""
}
smo_playing() { [ "$(cat "$PLAY_FILE" 2>/dev/null || echo 1)" != 0 ]; }
# Should music be streaming to the car right now? Eager by default: play
# unless the source reports a pause (so apps that never report one still
# play). With WAIT_FOR_AUDIO=1 it waits like a phone - only while real sound
# is actually arriving from the source.
should_stream() {
  if [ "${WAIT_FOR_AUDIO:-0}" = 1 ]; then
    [ "$PRESENT" = 1 ]
  else
    smo_playing || [ "$PRESENT" = 1 ]
  fi
}
# Is sound arriving from the XIAO? 0.4 s sample; the SMO sends digital
# silence when nothing plays, so a very low threshold is enough.
sound_now() {
  local f=/tmp/auxlink-level.wav rms
  rm -f "$f"
  pw-record --target "$INPUT" --channels 2 --format s16 "$f" &
  local p=$!; sleep 0.4; kill "$p" 2>/dev/null; wait "$p" 2>/dev/null
  rms=$(sox "$f" -n stat 2>&1 | awk '/RMS +amplitude/ {print $3}')
  [ -n "$rms" ] && awk "BEGIN{exit !($rms > 0.0003)}"
}
# A level meter that stays attached to the music input, so check_sound reads a
# file instead of starting pw-record + sox (and adding a node to the audio
# graph) every few seconds. 8 kHz mono is plenty to tell sound from the SMO's
# digital silence. METER_FILE holds the last second (epoch) sound was seen.
# If it keeps dying (e.g. a pw-record that can't write raw to a pipe), fall
# back to sampling with sound_now as before.
METER_FILE=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/auxlink-level
METER=""; METER_INPUT=""; METER_STARTED=0; METER_FAILS=0; METER_OFF=0
METER_PY='
import array, os, sys, time
path = sys.argv[1]
def put(t):
    with open(path + ".tmp", "w") as f:
        f.write("%d\n" % t)
    os.replace(path + ".tmp", path)
put(0)
last = 0
while True:
    b = sys.stdin.buffer.read(800)            # 50 ms
    if not b:
        break
    a = array.array("h")
    a.frombytes(b[:len(b) & ~1])
    if a and (max(a) > 9 or min(a) < -9):     # ~ the old 0.0003 RMS threshold
        now = int(time.time())
        if now != last:
            put(now)
            last = now
'
start_meter() {
  pkill -f "[n]ode.name=auxlink_meter" 2>/dev/null
  rm -f "$METER_FILE"
  pw-record --target "$INPUT" --rate 8000 --channels 1 --format s16 \
            -P node.name=auxlink_meter -P node.dont-reconnect=true - 2>/dev/null |
    python3 -c "$METER_PY" "$METER_FILE" &
  METER=$!; METER_INPUT=$INPUT; METER_STARTED=$(date +%s)
}
stop_meter() {
  [ -n "$METER" ] && kill "$METER" 2>/dev/null
  METER=""; METER_INPUT=""
  pkill -f "[n]ode.name=auxlink_meter" 2>/dev/null || true
}
# Keep the meter on the current input; false = use sound_now instead.
meter_ok() {
  [ "$METER_OFF" = 1 ] && return 1
  if [ -n "$METER" ] && kill -0 "$METER" 2>/dev/null && [ "$METER_INPUT" = "$INPUT" ]; then
    return 0
  fi
  if [ -n "$METER" ] && [ "$METER_INPUT" = "$INPUT" ] && [ $(( $(date +%s) - METER_STARTED )) -lt 10 ]; then
    METER_FAILS=$((METER_FAILS + 1))       # died soon after starting
    if [ "$METER_FAILS" -ge 3 ]; then
      echo "Level meter keeps stopping; sampling the input every few seconds instead"
      METER_OFF=1; stop_meter; return 1
    fi
  fi
  stop_meter
  start_meter
}
# Updates PRESENT (sound seen within the last 6 s) and its file.
check_sound() {
  local now t; now=$(date +%s)
  if meter_ok; then
    t=$(cat "$METER_FILE" 2>/dev/null)
    [ -n "$t" ] && [ "$t" -gt "$LAST_SOUND" ] 2>/dev/null && LAST_SOUND=$t
  else
    [ "$now" -lt "$NEXT_LEVEL" ] && return
    if sound_now; then LAST_SOUND=$now; fi
  fi
  local was=$PRESENT
  if [ $((now - LAST_SOUND)) -lt 6 ]; then PRESENT=1; else PRESENT=0; fi
  if [ "$PRESENT" != "$was" ] || [ ! -f "$PRESENT_FILE" ]; then
    echo "$PRESENT" > "$PRESENT_FILE"
    [ "$PRESENT" = 1 ] && echo "Sound arriving from the SMO" || echo "No sound from the SMO"
  fi
  # Quick to notice music starting; relaxed while it plays.
  if [ -n "$LOOP" ] || [ -n "$CAR_LOOP" ]; then NEXT_LEVEL=$((now + 3)); else NEXT_LEVEL=$now; fi
}
car_ready() {
  local up=$(( $(date +%s) - CONNECTED_AT ))
  [ "$up" -ge 3 ] && { [ "$(cat "$CAR_SLC_FILE" 2>/dev/null)" = 1 ] || [ "$up" -ge 12 ]; }
}
# What the car is actually sent, 1 s of it: false if the right channel is
# silent while the left carries music (can't judge quiet passages: true).
stereo_ok() {
  local f=/tmp/auxlink-stereo-check.wav l r
  rm -f "$f"
  pw-record --target "$1" -P stream.capture.sink=true --channels 2 --format s16 "$f" &
  local p=$!; sleep 1.2; kill "$p" 2>/dev/null; wait "$p" 2>/dev/null
  l=$(sox "$f" -n remix 1 stat 2>&1 | awk '/RMS +amplitude/ {print $3}')
  r=$(sox "$f" -n remix 2 stat 2>&1 | awk '/RMS +amplitude/ {print $3}')
  [ -z "$l" ] || [ -z "$r" ] && return 0
  awk "BEGIN{exit !($l < 0.005 || $r > $l / 20)}"
}

# ===== Hub pipeline (AUDIO_HUB=1) =====================================
# The SMO feeds a null sink ($HUB); one permanent loopback carries that hub
# to the car and stops only for a call, so pauses and source switches never
# drop the car's A2DP stream. The phone's own media is a separate loopback
# into the same car sink (manage_phone_loop), not mixed through the hub.
ensure_hub() {
  # Once per start, drop any hub left from a previous run so it is recreated
  # with the current properties (the module survives an auxlink-audio restart).
  if [ "$HUB_FRESH" = 0 ]; then
    for m in $(pactl list short modules 2>/dev/null | awk '/module-null-sink/ && /sink_name=auxlink_hub/ {print $1}'); do
      pactl unload-module "$m" 2>/dev/null
    done
    HUB_FRESH=1; sleep 0.3
  fi
  if ! pactl list short modules 2>/dev/null | grep -q "sink_name=$HUB"; then
    # node.always-process keeps the hub mixing on its own clock, so a quiet SMO
    # feed can't stall it and silence the phone that's also mixed in.
    pactl load-module module-null-sink sink_name=$HUB rate=48000 channels=2 \
      channel_map=front-left,front-right sink_properties=node.always-process=true >/dev/null 2>&1
    sleep 0.5
    # If the property was rejected, the sink won't exist; retry plain so we
    # still get a hub (better than falling back to the classic suspend path).
    pactl list sinks short 2>/dev/null | grep -qw "$HUB" || \
      pactl load-module module-null-sink sink_name=$HUB rate=48000 channels=2 \
        channel_map=front-left,front-right >/dev/null 2>&1
  fi
  pactl list sinks short 2>/dev/null | grep -qw "$HUB" || return 1
  # Keep the CAR as the default sink so the phone's own media plays STRAIGHT to
  # the car - its own independent stream, as before the hub - instead of being
  # routed through the hub (where a quiet SMO feed would stall it and cut it
  # out). The hub carries ONLY the SMO; the SMO feed and the car loop target
  # their nodes explicitly, so they don't depend on the default sink.
  [ -n "$SINK" ] && [ "$(pactl get-default-sink 2>/dev/null)" != "$SINK" ] && \
    pactl set-default-sink "$SINK" >/dev/null 2>&1
  return 0
}
remove_hub() {
  local id; id=$(pactl list short modules 2>/dev/null | awk -v s="sink_name=$HUB" 'index($0,s){print $1; exit}')
  [ -n "$id" ] || return 0
  echo "Hub: removing the audio hub (AUDIO_HUB off / unavailable); phone routes straight to the car again"
  [ -n "$SINK" ] && timeout 5 pactl set-default-sink "$SINK" >/dev/null 2>&1
  timeout 5 pactl unload-module "$id" >/dev/null 2>&1
}
# Mute/unmute the hub's monitor, so the car loop carries silence during a
# planned restart (the car only needs the stream to stop and start again).
hub_silence() { timeout 5 pactl set-source-mute "${HUB}.monitor" "$1" >/dev/null 2>&1; }
start_feed_loop() {
  pw-loopback -c 2 -m '[ FL FR ]' \
    --capture-props="target.object=$INPUT node.name=smo_to_hub audio.position=[ FL FR ]" \
    --playback-props="target.object=$HUB node.name=smo_hub_out audio.position=[ FL FR ]" &
  FEED_LOOP=$!; FEED_INPUT=$INPUT
  echo "Hub: SMO feed up ($INPUT -> hub)"
}
start_car_loop() {
  # Capture the hub's monitor the documented way (target the sink +
  # stream.capture.sink=true); targeting "<sink>.monitor" by name is flaky.
  pw-loopback -c 2 -m '[ FL FR ]' \
    --capture-props="target.object=$HUB stream.capture.sink=true node.name=to_tesla_cap audio.position=[ FL FR ]" \
    --playback-props="target.object=$SINK node.name=to_tesla audio.position=[ FL FR ]" &
  CAR_LOOP=$!; CAR_LOOP_SINK_ID=$SINK_ID; CAR_LOOP_STARTED=$(date +%s); UNLINKED=0; NOT_ACTIVE=0; STEREO_BAD=0
  NEXT_STEREO=$(( $(date +%s) + 2 ))
  echo "Hub: car stream up (hub -> $SINK)"
}
# Linked = the car loop reaches the car on both channels (same proven check as
# the classic path). The capture side is reliable by construction
# (stream.capture.sink=true), so it is not re-checked here.
hub_linked() {
  local links; links=$(timeout 5 pw-link -l 2>/dev/null)
  echo "$links" | grep -A2 "^to_tesla:output_FL" | grep -q "bluez_output" &&
  echo "$links" | grep -A2 "^to_tesla:output_FR" | grep -q "bluez_output"
}
# Drop the phone->car loop so the next manage_phone_loop builds a fresh stereo
# one. Needed whenever the car sink suspends/resumes under a live loopback
# (same right-channel-silent quirk as the car loop).
drop_phone_loop() {
  [ -n "$PHONE_LOOP" ] || { pkill -f "[n]ode.name=phone_to_car" 2>/dev/null || true; return 0; }
  [ -n "${1:-}" ] && echo "Hub: dropping phone->car loop ($1)"
  kill "$PHONE_LOOP" 2>/dev/null
  PHONE_LOOP=""; PHONE_LOOP_SRC=""; PHONE_LOOP_SINK_ID=""; PHONE_LOOP_STARTED=0
  pkill -f "[n]ode.name=phone_to_car" 2>/dev/null || true
  PHONE_STEREO_BAD=0
  NEXT_PHONE_STEREO=$(( $(date +%s) + 2 ))
}
# The planned once-off restart of the CAR loop, carrying silence through it so
# the Tesla's "accepted but silent" first start is never the one with music.
# Also drops the phone loop: suspend/resume under a live phone->car loopback
# leaves that loop left-only until it is recreated.
hub_restart_once() {
  echo "Hub: restarting the car stream once ($1), so a car that took it silently plays it"
  hub_silence 1
  timeout 5 pactl suspend-sink "$SINK" 1; sleep 0.2; timeout 5 pactl suspend-sink "$SINK" 0; sleep 0.2
  [ -n "$CAR_LOOP" ] && kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""
  drop_phone_loop "car stream restart"
  start_car_loop
  for _ in $(seq 20); do hub_linked && break; sleep 0.1; done
  hub_silence 0
}
# The phone's own media -> the car, via OUR loopback. The car sink is driven
# continuously by the car loop, so this loopback is always consumed and the
# phone's A2DP transport never suspends - it keeps playing through an SMO pause
# instead of going silent (which is what happened when it rode the hub, whose
# mix stalls once the SMO feed is idle). Adaptive, so it bridges the phone's
# clock to the car's. Media mode still mutes it via the phone source mute.
start_phone_loop() {
  pw-loopback -c 2 -m '[ FL FR ]' \
    --capture-props="target.object=$PHONE_SRC node.name=phone_to_car_cap audio.position=[ FL FR ]" \
    --playback-props="target.object=$SINK node.name=phone_to_car audio.position=[ FL FR ]" &
  PHONE_LOOP=$!; PHONE_LOOP_SRC=$PHONE_SRC; PHONE_LOOP_SINK_ID=$SINK_ID
  PHONE_LOOP_STARTED=$(date +%s)
  PHONE_STEREO_BAD=0
  NEXT_PHONE_STEREO=$(( $(date +%s) + 2 ))
  echo "Hub: phone -> car loop up ($PHONE_SRC)"
}
# Keep the phone->car loop running whenever the phone is streaming A2DP (its
# bluez_input exists). Rebuild it if the phone's node or the car sink changed.
# Never attach while the car sink is suspended: a suspend under a live
# pw-loopback leaves that loop's right channel silent until it is recreated.
manage_phone_loop() {
  [ -n "$PHONE" ] && [ -n "$SINK" ] || return
  if [ "$SINK_STATE" = SUSPENDED ]; then
    [ -n "$PHONE_LOOP" ] && drop_phone_loop "car sink suspended"
    return
  fi
  PHONE_SRC=$(echo "$SOURCES" | awk -v m="bluez_input.${PHONE//:/_}" 'index($2,m)==1{print $2; exit}')
  if [ -z "$PHONE_SRC" ]; then
    [ -n "$PHONE_LOOP" ] && { echo "Hub: phone stopped streaming; dropping the phone->car loop"; \
      drop_phone_loop; }
    return
  fi
  if [ -z "$PHONE_LOOP" ] || ! kill -0 "$PHONE_LOOP" 2>/dev/null \
     || [ "$PHONE_SRC" != "$PHONE_LOOP_SRC" ] || [ "$SINK_ID" != "$PHONE_LOOP_SINK_ID" ]; then
    drop_phone_loop
    sleep 0.3
    start_phone_loop
  fi
}
# One iteration of the hub pipeline (returns to let the main loop re-run the
# shared prologue). The shared prologue has already set INPUT/SINK/SINK_ID/
# SINK_STATE and handled connect/card/profile/disconnect.
hub_stream() {
  HUB_PASS_AT=$(date +%s)
  check_sound
  manage_phone_loop
  # SMO -> hub feed: up whenever the input is present and the phone has NOT
  # taken over (then the SMO must be silent to the car; the phone plays straight
  # to the car on its own). It carries silence when the SMO is paused - fine,
  # the car loop below stays up regardless.
  if phone_media; then
    [ -n "$FEED_LOOP" ] && { echo "Hub: phone took over; dropping the SMO feed"; kill "$FEED_LOOP" 2>/dev/null; FEED_LOOP=""; FEED_INPUT=""; }
  elif [ -z "$FEED_LOOP" ] || ! kill -0 "$FEED_LOOP" 2>/dev/null || [ "$INPUT" != "$FEED_INPUT" ]; then
    [ -n "$FEED_LOOP" ] && kill "$FEED_LOOP" 2>/dev/null; FEED_LOOP=""
    pkill -f "[n]ode.name=smo_hub_out" 2>/dev/null && sleep 0.3
    start_feed_loop
  fi

  # Play pressed in the car while streaming: restart the car loop so it isn't
  # one the Tesla is playing silently.
  kick=$(stat -c %Y "$KICK_FILE" 2>/dev/null || echo 0)
  if [ "$kick" != "$KICK_SEEN" ]; then
    KICK_SEEN=$kick
    [ -n "$CAR_LOOP" ] && [ $(( $(date +%s) - CAR_LOOP_STARTED )) -ge 3 ] &&
      { RECHECK="play was pressed in the car"; RECHECK_AT=$(date +%s); }
  fi

  # The car-facing loop stops ONLY for a call / voice search, and while the car
  # is still connecting. Pauses and SMO<->phone switches leave it up.
  WHY=""
  if car_busy; then WHY="a call"
  elif [ $(( $(date +%s) - CALL_ENDED_AT )) -lt "$(call_settle)" ]; then WHY="the call just ended"
  elif ! car_ready; then WHY="the car is still connecting"
  fi
  if [ -n "$WHY" ]; then
    if [ -n "$CAR_LOOP" ]; then
      echo "Hub: stopping the car stream: $WHY"
      kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""; CAR_LOOP_SINK_ID=""
      case "$WHY" in "the car is still connecting"|"the call just ended") ;;
        *)
          # Drop the phone loop before the suspend. manage_phone_loop may
          # have just attached it while the sink was still running;
          # suspending under that loop leaves the phone left-only.
          [ -n "$PHONE_LOOP" ] && drop_phone_loop "car stream stopped ($WHY)"
          timeout 5 pactl suspend-sink "$SINK" 1
          ;;
      esac
    fi
    if [ "$WHY" != "$WAITING_SAID" ]; then
      case "$WHY" in "the car is still connecting"|"the call just ended") ;; *) echo "Hub: not streaming: $WHY" ;; esac
      WAITING_SAID=$WHY
    fi
    sleep 0.5; return
  fi
  WAITING_SAID=""

  # Car output recreated -> rebuild the car loop onto the new sink.
  if [ -n "$CAR_LOOP_SINK_ID" ] && [ "$SINK_ID" != "$CAR_LOOP_SINK_ID" ]; then
    echo "Hub: car output recreated; rebuilding the car stream"
    kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""; CAR_LOOP_SINK_ID=""
  fi

  # Bring the car loop up if it is down.
  if [ -z "$CAR_LOOP" ] || ! kill -0 "$CAR_LOOP" 2>/dev/null; then
    pkill -f "[n]ode.name=to_tesla_cap" 2>/dev/null && sleep 0.3
    CAR_LOOP=""; hub_silence 0
    if [ "$(timeout 5 pactl get-sink-mute "$SINK" | awk '{print $2}')" = yes ]; then
      echo "Car output was muted; unmuting"; timeout 5 pactl set-sink-mute "$SINK" 0
    fi
    timeout 5 pactl suspend-sink "$SINK" 0
    if [ -n "$RECHECK" ] && [ "$RECHECK_AT" = 0 ]; then
      # After a call / connect the Tesla often takes the first start silent, so
      # start carrying silence, wait until it is linked, then restart it once
      # with music - heard either way.
      hub_silence 1
      start_car_loop
      for _ in $(seq 20); do hub_linked && break; sleep 0.1; done
      r=$RECHECK; RECHECK=""
      hub_restart_once "$r"
      date +%s > "$READY_FILE"     # auxlink-media now plays the source
    else
      start_car_loop
    fi
    sleep 1; return
  fi

  # Play pressed in the car / Fix sound (the manual "play-pause" fix): restart
  # the car stream once so a stream the car took silently plays. KEPT even when
  # the automatic heals below are bypassed.
  now=$(date +%s)
  if [ "$RECHECK_AT" -gt 0 ] && [ "$now" -ge "$RECHECK_AT" ]; then
    if [ "$PRESENT" = 1 ] || smo_playing; then
      r=$RECHECK; RECHECK=""; RECHECK_AT=0
      hub_restart_once "$r"; return
    fi
    RECHECK_AT=$now               # wait for music before restarting
  fi

  # Car suspended/resumed (chimes, nav): a resume under a live loopback leaves
  # the right channel silent. Always drop the phone loop (HUB_HEALS=0 still
  # hits this). Optionally rebuild the car loop when heals are on.
  if [ "$SINK_STATE" = SUSPENDED ]; then
    CAR_SUSP=1
  elif [ "$CAR_SUSP" = 1 ]; then
    CAR_SUSP=0
    PHONE_HEAL_COUNT=0
    # manage_phone_loop drops the loop while the sink is suspended and, on
    # this pass, starts a new one onto the resumed sink. Only an older loop
    # (started before this pass) is the left-only one.
    if [ -n "$PHONE_LOOP" ] && [ "$PHONE_LOOP_STARTED" -lt "$HUB_PASS_AT" ]; then
      echo "Hub: car resumed its stream; rebuilding phone->car loop to keep both channels"
      drop_phone_loop "car resumed"
    fi
    if [ "${HUB_HEALS:-0}" = 1 ]; then
      echo "Hub: also rebuilding the car loop"
      kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""; sleep 0.3; return
    fi
  fi

  check_links || return

  # ---- automatic heals ----
  # Bypassed by default (HUB_HEALS=0): while the hub keeps the car stream open
  # and running, these preventive rebuilds (link re-check, car stereo re-check,
  # transport nudge) should not be needed. Phone-loop drop on car resume above
  # and on hub_restart_once always run. Set HUB_HEALS=1 to run the rest again.
  if [ "${HUB_HEALS:-0}" != 1 ]; then
    # Backstop: when the phone is the audible source, sample the car sink and
    # rebuild the phone loop if the right channel is gone. SMO stereo masks
    # phone mono, so only check while no SMO PCM is arriving (PRESENT). Do not
    # use smo_playing()/PLAY_FILE: both/merge holds that at 1 while the phone
    # plays, so the car does not mute the mix — which skipped this check
    # exactly when the phone was the only sound. A genuinely mono phone source
    # looks the same as the bug, so stop rebuilding after three misses and
    # look again in five minutes instead of glitching every few seconds.
    if [ -n "$PHONE_LOOP" ] && { phone_media || [ "$PRESENT" != 1 ]; } && [ "$now" -ge "$NEXT_PHONE_STEREO" ]; then
      NEXT_PHONE_STEREO=$((now + 30))
      if stereo_ok "$SINK"; then
        PHONE_STEREO_BAD=0
        PHONE_HEAL_COUNT=0
      else
        PHONE_STEREO_BAD=$((PHONE_STEREO_BAD + 1))
        if [ "$PHONE_STEREO_BAD" -ge 2 ]; then
          PHONE_HEAL_COUNT=$((PHONE_HEAL_COUNT + 1))
          if [ "$PHONE_HEAL_COUNT" -le 3 ]; then
            echo "Hub: right channel silent while phone is the source; rebuilding phone->car loop"
            drop_phone_loop "phone stereo heal"
          else
            echo "Hub: phone still left-only after 3 rebuilds; leaving it and checking again in 5 min"
            NEXT_PHONE_STEREO=$((now + 300))
            PHONE_STEREO_BAD=0
            PHONE_HEAL_COUNT=0
          fi
        else
          NEXT_PHONE_STEREO=$((now + 2))
        fi
      fi
    fi
    nap 2; return
  fi

  if ! hub_linked; then
    UNLINKED=$((UNLINKED + 1))
    if [ "$UNLINKED" -ge 2 ]; then
      echo "Hub: car link dropped; rebuilding it"; UNLINKED=0
      kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""
      drop_phone_loop "car link dropped"
      sleep 0.5; return
    fi
    sleep 1; return
  fi
  UNLINKED=0

  # Both channels really reaching the car? (silence reads as fine)
  if [ "$now" -ge "$NEXT_STEREO" ]; then
    NEXT_STEREO=$((now + 60))
    if stereo_ok "$SINK"; then
      STEREO_BAD=0
    else
      STEREO_BAD=$((STEREO_BAD + 1))
      if [ "$STEREO_BAD" -ge 2 ]; then
        echo "Hub: right channel silent at the car; rebuilding the car and phone loops"
        kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""
        drop_phone_loop "car stereo heal"
        return
      fi
      NEXT_STEREO=$((now + 2))
    fi
  fi
  # Last resort: the car's stream is not taking audio at all.
  ts=$(car_transport_state)
  if [ -n "$ts" ] && [ "$ts" != active ]; then NOT_ACTIVE=$((NOT_ACTIVE + 1)); else NOT_ACTIVE=0; fi
  if [ "$NOT_ACTIVE" -ge 3 ] && [ $((now - LAST_NUDGE)) -ge 60 ]; then
    echo "Hub: car stream is '$ts' while we send audio; nudging it (last resort)"
    hub_silence 1
    timeout 5 pactl suspend-sink "$SINK" 1; sleep 0.5; timeout 5 pactl suspend-sink "$SINK" 0; sleep 1
    kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""
    drop_phone_loop "car transport nudge"
    hub_silence 0
    LAST_NUDGE=$now; NOT_ACTIVE=0; return
  fi
  nap 2
}

# ===== Self-heal =======================================================
# The car is connected but there is no way to play to it (no music channel,
# a profile that will not switch, no output, or audio links that keep going
# missing). Restarting the audio programs is what clears it by hand, so do
# that - and never give up: the wait grows from 30 s to 5 min, and the count
# is forgotten 15 min after the last restart.
STUCK_SINCE=0
STUCK_FILE=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/auxlink-stuck-heals
heal_count() {
  local t n
  t=$(stat -c %Y "$STUCK_FILE" 2>/dev/null) || { echo 0; return; }
  [ $(( $(date +%s) - t )) -lt 900 ] || { echo 0; return; }
  n=$(cat "$STUCK_FILE" 2>/dev/null); echo "${n:-0}"
}
heal_wait() { case "$1" in 0) echo 30 ;; 1) echo 60 ;; 2) echo 120 ;; *) echo 300 ;; esac; }
save_stuck() {   # what it looked like, for later (newest 10 kept)
  local d=$HOME/auxlink-stuck f
  mkdir -p "$d"; f=$d/$(date +%Y%m%d-%H%M%S).log
  {
    echo "$1"
    timeout 5 hcitool con; timeout 5 hciconfig -a
    timeout 5 pactl list cards; timeout 5 pactl list sinks short
    timeout 5 pw-link -l
    timeout 10 journalctl --user -u wireplumber -u pipewire -u auxlink-audio -n 150 --no-pager
  } >"$f" 2>&1
  ls -1t "$d"/*.log 2>/dev/null | tail -n +11 | xargs -r rm -f
}
heal_audio() {   # $1 = why. Ends this script; systemd starts it again.
  local n; n=$(heal_count)
  echo "Stuck: $1. Restarting the audio programs (time $((n + 1)))"
  echo "$(date +%H:%M:%S) Music was stuck ($1): restarted the audio" >> /run/auxlink/events.log 2>/dev/null
  echo $((n + 1)) > "$STUCK_FILE"
  save_stuck "$1"
  stop_loop
  systemctl --user restart wireplumber pipewire pipewire-pulse
  exit 0
}
stuck() {   # call on every pass that cannot reach the car
  local now; now=$(date +%s)
  if car_busy || pairing_active; then STUCK_SINCE=0; return; fi
  [ "$STUCK_SINCE" = 0 ] && STUCK_SINCE=$now
  [ $((now - STUCK_SINCE)) -ge "$(heal_wait "$(heal_count)")" ] || return 0
  heal_audio "$1"
}
# Both halves of the hub path still wired up? Checked for the whole drive,
# not only at start-up: a lost link is silence while everything looks fine.
NEXT_LINK=0; LINK_BAD=0; LINK_REBUILDS=0
# Set once the check has passed on this Pi. Until then a failing check may be
# the check's own fault, so it never restarts the audio on its say-so.
LINKS_SEEN=$HOME/.local/state/auxlink/links-ok
check_links() {
  local now links ok=1
  now=$(date +%s)
  [ "$now" -ge "$NEXT_LINK" ] || return 0
  NEXT_LINK=$((now + 5))
  hub_silence 0        # only ever muted inside a restart, never between passes
  links=$(timeout 5 pw-link -l 2>/dev/null)
  [ -n "$links" ] || return 0      # cannot tell
  hub_linked || ok=0
  if ! phone_media && [ "$(echo "$links" | grep -c '|-> *smo_to_hub:')" -lt 2 ]; then ok=0; fi
  if [ "$ok" = 1 ]; then
    LINK_BAD=0; LINK_REBUILDS=0
    [ -f "$LINKS_SEEN" ] || { mkdir -p "${LINKS_SEEN%/*}"; : > "$LINKS_SEEN"; }
    return 0
  fi
  LINK_BAD=$((LINK_BAD + 1))
  [ "$LINK_BAD" -ge 3 ] || return 0
  LINK_BAD=0
  car_busy && return 0
  if [ "$LINK_REBUILDS" -ge 3 ]; then
    [ -f "$LINKS_SEEN" ] || return 0
    [ $(( now - $(stat -c %Y "$STUCK_FILE" 2>/dev/null || echo 0) )) -ge "$(heal_wait "$(heal_count)")" ] || return 0
    heal_audio "audio links stay missing"
  fi
  LINK_REBUILDS=$((LINK_REBUILDS + 1))
  echo "Hub: an audio link is missing; rebuilding (try $LINK_REBUILDS)"
  [ -n "$FEED_LOOP" ] && kill "$FEED_LOOP" 2>/dev/null; FEED_LOOP=""; FEED_INPUT=""
  [ -n "$CAR_LOOP" ] && kill "$CAR_LOOP" 2>/dev/null; CAR_LOOP=""; CAR_LOOP_SINK_ID=""
  drop_phone_loop "audio link missing"
  return 1
}

trap 'stop_loop; stop_meter; unmute_input' EXIT
INPUT_CACHE=""; INPUT_CACHE_FOR=""; NEXT_PROFILE=0

while true; do
  . /etc/auxlink.conf; CARD=bluez_card.${CAR//:/_}; CAR_RE=${CAR//:/[:_]}
  wp_rule
  phone_wp_rule
  # Every source, once per pass (the phone mute, the music input check and
  # manage_phone_loop all read it) instead of a pactl call for each.
  SOURCES=$(timeout 5 pactl list sources short 2>/dev/null)
  # Media mode: mute the phone's A2DP media so it doesn't blend into the car
  # (auxlink-media sets /run/auxlink/phone-mute). Re-applied each loop so it
  # survives the phone reconnecting (a fresh node comes up unmuted). Only the
  # phone's media source; its call audio (HFP) is separate and unaffected.
  if [ -n "$PHONE" ]; then
    want_mute=$(cat /run/auxlink/phone-mute 2>/dev/null || echo 0)
    pnode=$(echo "$SOURCES" | awk -v m="bluez_input.${PHONE//:/_}" 'index($2,m)==1{print $2; exit}')
    if [ -n "$pnode" ]; then
      cur=$(pactl get-source-mute "$pnode" 2>/dev/null | awk '{print ($2=="yes")?1:0}')
      [ -n "$cur" ] && [ "$cur" != "$want_mute" ] && pactl set-source-mute "$pnode" "$want_mute" 2>/dev/null
    fi
  fi
  # Track the call here, first: a Bluetooth source's stream is closed during
  # a call, and the end must be timed from the call, not from its return.
  if car_busy; then WAS_CALL=1
  elif [ "$WAS_CALL" = 1 ]; then WAS_CALL=0; CALL_ENDED_AT=$(date +%s)
    RECHECK="the call ended"
  fi
  # Note: the "xiaoi2s" ALSA device is the Pi<->XIAO hardware I2S link (fixed
  # by the device-tree overlay) and stays present whether or not the SMO
  # itself is plugged into the XIAO's USB-C port - so it is not a reliable
  # signal for "SMO disconnected". A Bluetooth source's input only exists
  # while it is connected, and the USB-C one only once the port is in
  # gadget mode.
  # The full lookup (music_input reads every source's properties) only when
  # the input we had is gone or the source setting changed.
  if [ -n "$INPUT_CACHE" ] && [ "$INPUT_CACHE_FOR" = "${MUSIC_SOURCE:-wired}" ] &&
     echo "$SOURCES" | awk -v n="$INPUT_CACHE" '$2 == n {f = 1} END {exit !f}'; then
    INPUT=$INPUT_CACHE
  else
    INPUT=$(music_input); INPUT_CACHE=$INPUT; INPUT_CACHE_FOR=${MUSIC_SOURCE:-wired}
  fi
  if [ -z "$INPUT" ]; then
    case "${MUSIC_SOURCE:-wired}" in
      bluetooth) why="Waiting for the Bluetooth music source${SOURCE:+ ($SOURCE)} to connect" ;;
      usbc) why="USB-C music input not found (gadget mode needs a reboot after selecting USB-C)" ;;
      *) why="XIAO I2S input not found (is the xiao-i2s-in overlay loaded? check: arecord -l)" ;;
    esac
    [ "$why" != "$INPUT_SAID" ] && echo "$why"; INPUT_SAID=$why
    # No input = no sound: say so (a Bluetooth source closes its stream on
    # pause - left at "1", the car would keep showing Playing).
    if [ "$PRESENT" = 1 ]; then
      PRESENT=0; LAST_SOUND=0; echo 0 > "$PRESENT_FILE"; echo "No sound from the SMO"
    fi
    stop_loop; stop_meter
    # A Bluetooth source closes its stream on pause: look again quickly, so
    # play is heard at once.
    if [ "${MUSIC_SOURCE:-wired}" = bluetooth ]; then sleep 0.5; else sleep 3; fi
    continue
  fi
  INPUT_SAID=""
  if [ -n "$LOOP" ] && [ "$INPUT" != "$LOOP_INPUT" ]; then
    echo "Music input is now $INPUT; restarting the stream"
    stop_loop
  fi

  if ! bt_connected "$CAR_ADAPTER" "$CAR" 2>/dev/null; then
    GONE=$((GONE + 1))
    if [ "$GONE" -eq 2 ]; then
      [ -n "$LOOP" ] && echo "Car disconnected"
      stop_loop
    fi
    STUCK_SINCE=0
    sleep 2; continue
  fi
  if [ "$GONE" -ge 2 ]; then
    CONNECTED_AT=$(date +%s); WAITING_SAID=""
    echo "Car connected; waiting until it is ready before starting music"
    # A car that connects while music already plays can take the first
    # stream silently, like after a call: start it the same way (a muted
    # first start, then the real one), so it plays either way.
    RECHECK="the car just connected"; RECHECK_AT=0
    NEXT_PROFILE=0
  fi
  GONE=0

  # PipeWire only creates the car's card once the music channel is open.
  if ! timeout 5 pactl list cards short 2>/dev/null | grep -q "$CARD"; then
    NO_CARD=$((NO_CARD + 1))
    if [ "$NO_CARD" -ge 3 ]; then
      echo "Car connected without music; opening the A2DP channel"
      timeout 25 $BT "$CAR_ADAPTER" "$CAR" connect "$A2DP_SINK_UUID" >/dev/null 2>&1
      NO_CARD=0
    fi
    NEXT_PROFILE=0
    stuck "the music channel will not open"
    sleep 2; continue
  fi
  NO_CARD=0

  # Music profile: plain SBC unless SBC_XQ=1. SBC-XQ (high-rate dual
  # channel) keeps the stereo width that plain SBC loses under radio
  # pressure, but the Tesla DISCONNECTS when the profile is switched to it,
  # so it is opt-in and tried at most twice per Pi boot, not per connection
  # (a per-connection retry would knock the car off again on every connect).
  # The full card listing is the heaviest call here, so once the profile is
  # right it is only re-checked every 30 s (and at once after a reconnect).
  if [ "$(date +%s)" -ge "$NEXT_PROFILE" ]; then
    CARDINFO=$(timeout 5 pactl list cards | sed -n "/Name: $CARD/,/^Card #/p")
    ACTIVE=$(echo "$CARDINFO" | awk -F': ' '/Active Profile/ {print $2; exit}')
    WANT=a2dp-sink
    if [ "${SBC_XQ:-0}" = 1 ] && [ "$XQ_FAILS" -lt 2 ] &&
       echo "$CARDINFO" | grep -q "a2dp-sink-sbc_xq:.*available: yes"; then
      WANT=a2dp-sink-sbc_xq
    fi
    if [ "$ACTIVE" != "$WANT" ] && { [[ "$ACTIVE" != a2dp* ]] || ! in_call; }; then
      echo "Switching the car to $WANT"
      # Count every SBC-XQ attempt (per boot): a car that refuses it, or
      # quietly stays on SBC, gets plain SBC after two tries.
      [ "$WANT" = a2dp-sink-sbc_xq ] && XQ_FAILS=$((XQ_FAILS + 1))
      timeout 5 pactl set-card-profile "$CARD" "$WANT" || echo "Profile switch to $WANT failed"
      stuck "the car will not switch to $WANT"
      sleep 2; continue
    fi
    [ "$ACTIVE" = "$WANT" ] && NEXT_PROFILE=$(( $(date +%s) + 30 ))
  fi

  LINE=$(car_sink_line)
  SINK=$(echo "$LINE" | cut -f2)
  SINK_ID=$(echo "$LINE" | cut -f1)
  SINK_STATE=$(echo "$LINE" | awk '{print $NF}')   # RUNNING / IDLE / SUSPENDED
  if [ -z "$SINK" ]; then
    stop_loop; stuck "no output for the car"; sleep 2; continue
  fi
  STUCK_SINCE=0

  if [ -n "$LOOP_SINK_ID" ] && [ "$SINK_ID" != "$LOOP_SINK_ID" ]; then
    echo "Car output was recreated; restarting the stream"
    stop_loop; continue
  fi

  # ---- hub pipeline, or the classic single loopback ----
  # AUDIO_HUB=1 (default): the SMO and the phone feed one null-sink hub and a
  # single permanent loopback carries it to the car, stopping only for a call -
  # so pauses and SMO<->phone switches never drop the car's A2DP stream (no
  # suspend/resume, so no mono/right-channel loss). If the hub cannot be set up,
  # fall through to the classic path. AUDIO_HUB=0 uses the classic path and
  # removes any hub so the phone routes straight to the car again.
  # On a mode change (including the first pass) tear every loop down once, so
  # the two paths - which share the "to_tesla" playback node - never overlap.
  want_hub=0; [ "${AUDIO_HUB:-1}" = 1 ] && want_hub=1
  if [ "$want_hub" != "$HUB_MODE" ]; then
    [ -n "$HUB_MODE" ] && echo "Audio path: switching to $([ "$want_hub" = 1 ] && echo hub || echo classic) mode"
    stop_loop
    pkill -f "[n]ode.name=smo_capture" 2>/dev/null
    pkill -f "[n]ode.name=to_tesla_cap" 2>/dev/null
    pkill -f "[n]ode.name=smo_hub_out" 2>/dev/null
    pkill -f "[n]ode.name=phone_to_car" 2>/dev/null
    HUB_MODE=$want_hub
  fi
  if [ "$want_hub" = 1 ] && ensure_hub; then
    hub_stream
    continue
  fi
  remove_hub

  # ---- should music be streaming right now? ----
  check_sound
  # Play pressed in the car while we are already streaming: the person hears
  # nothing, so restart the stream. (Play after a pause starts a fresh
  # stream anyway - nothing extra then.)
  kick=$(stat -c %Y "$KICK_FILE" 2>/dev/null || echo 0)
  if [ "$kick" != "$KICK_SEEN" ]; then
    KICK_SEEN=$kick
    [ -n "$LOOP" ] && [ $(( $(date +%s) - LOOP_STARTED )) -ge 3 ] &&
      { RECHECK="play was pressed in the car"; RECHECK_AT=$(date +%s); }
  fi
  WHY=""
  now=$(date +%s)
  if car_busy; then WHY="a call"; HOLD_UNTIL=0; WAS_PHONE=0
  elif phone_media; then
    WHY="phone media"; HOLD_UNTIL=0; WAS_PHONE=1
  elif [ "$WAS_PHONE" = 1 ]; then
    # Phone handed back to the SMO: do not just open a plain loopback — Teslas
    # often keep the previous A2DP session silent. Restart like after a call
    # (muted first start + quick_restart) so Spotify comes back without Fix sound.
    WAS_PHONE=0; HOLD_UNTIL=0
    RECHECK="phone media ended"; RECHECK_AT=0
    echo "Phone media ended; will restart the car stream for the SMO"
  elif [ $(( now - CALL_ENDED_AT )) -lt "$(call_settle)" ]; then WHY="the call just ended"; HOLD_UNTIL=0
  elif ! should_stream; then
    hold=$(stream_hold)
    if [ -n "$LOOP" ] && [ "$hold" -gt 0 ] 2>/dev/null; then
      if [ "$HOLD_UNTIL" -le 0 ]; then
        HOLD_UNTIL=$((now + hold))
        echo "Holding the car stream for ${hold}s (app switch / pause gap)"
      fi
      if [ "$now" -lt "$HOLD_UNTIL" ]; then
        WHY=""   # keep the same A2DP stream; do not stop/start
      else
        [ "${WAIT_FOR_AUDIO:-0}" = 1 ] && WHY="no audio is playing" || WHY="the SMO is paused"
        HOLD_UNTIL=0
      fi
    else
      [ "${WAIT_FOR_AUDIO:-0}" = 1 ] && WHY="no audio is playing" || WHY="the SMO is paused"
      HOLD_UNTIL=0
    fi
  elif ! car_ready; then WHY="the car is still connecting"; HOLD_UNTIL=0
  else
    HOLD_UNTIL=0
  fi

  if [ -n "$WHY" ]; then
    unmute_input
    if [ -n "$LOOP" ]; then
      echo "Stopping the music stream: $WHY"
      stop_loop
      # A phone suspends its stream on pause; the car sees it stop.
      case "$WHY" in "the car is still connecting"|"the call just ended"|"phone media") ;;
        *) timeout 5 pactl suspend-sink "$SINK" 1 ;; esac
    fi
    if [ "$WHY" != "$WAITING_SAID" ]; then
      case "$WHY" in "the car is still connecting"|"the call just ended") ;;
        *) echo "Not streaming: $WHY" ;; esac
      WAITING_SAID=$WHY
    fi
    # Phone media plays straight to the car (WirePlumber), not our loopback, so
    # our usual mono-heal doesn't run. Watch the car's right channel and, if it
    # drops (the car's suspend/resume mono quirk), nudge the sink so WirePlumber
    # re-links it in stereo.
    if [ "$WHY" = "phone media" ] && [ -n "$SINK" ]; then
      now=$(date +%s)
      if [ "$now" -ge "${PH_STEREO_AT:-0}" ]; then
        if stereo_ok "$SINK"; then
          PH_BAD=0; PH_STEREO_AT=$((now + 4))
        else
          PH_BAD=$(( ${PH_BAD:-0} + 1 ))
          if [ "$PH_BAD" -ge 2 ]; then
            echo "Phone media: right channel silent at the car; nudging the stream"
            timeout 5 pactl suspend-sink "$SINK" 1; sleep 0.5; timeout 5 pactl suspend-sink "$SINK" 0
            PH_BAD=0; PH_STEREO_AT=$((now + 10))
          else
            PH_STEREO_AT=$((now + 2))     # confirm quickly
          fi
        fi
      fi
    else
      PH_BAD=0
    fi
    sleep 0.5; continue
  fi
  WAITING_SAID=""

  if [ -z "$LOOP" ] || ! kill -0 "$LOOP" 2>/dev/null; then
    # A fresh start every time. Channel layout spelled out on both sides
    # (left unspecified, the right channel was dropped inside the loopback).
    # Only ever one loopback: strays (e.g. one started by hand for a test)
    # feed the car the same music on their own timing - a skip every few s.
    pkill -f "[n]ode.name=smo_capture" && sleep 0.5
    if [ "$(timeout 5 pactl get-sink-mute "$SINK" | awk '{print $2}')" = yes ]; then
      echo "Car output was muted; unmuting"
      timeout 5 pactl set-sink-mute "$SINK" 0
    fi
    # Lift a pause-time suspend BEFORE the loopback exists: resuming under a
    # running loopback is what silences its right channel. With nothing
    # playing yet this starts nothing; the car sees START when the loopback
    # links, with music in it.
    timeout 5 pactl suspend-sink "$SINK" 0
    if [ -n "$RECHECK" ] && [ "$RECHECK_AT" = 0 ]; then
      # After a call the car sometimes ignores this first start and
      # sometimes plays it. So it carries silence (input muted), is restarted
      # as soon as it is linked, and only the fresh stream carries the
      # music: one start heard, in stereo, either way.
      timeout 5 pactl set-source-mute "$INPUT" 1 && RESTART_MUTED=$INPUT
      start_loop muted
      for _ in $(seq 20); do linked && break; sleep 0.1; done
      echo "Restarting the car's stream once ($RECHECK), so a car that ignored the first start plays it"
      RECHECK=""
      quick_restart "$SINK"
      start_loop
      for _ in $(seq 20); do linked && break; sleep 0.1; done
      date +%s > "$READY_FILE"     # auxlink-media now plays the source
    else
      start_loop
    fi
    sleep 1; continue
  fi

  if ! linked; then
    UNLINKED=$((UNLINKED + 1))
    if [ "$UNLINKED" -ge 2 ]; then
      echo "Link to the car dropped; restarting it"
      UNLINKED=0; stop_loop; continue
    fi
    sleep 1; continue
  fi
  UNLINKED=0

  # React to the car suspending/resuming its own A2DP stream (chimes, nav, the
  # link settling after connect). A resume while our loopback is running leaves
  # its right channel silent, so recreate the loopback the instant the car
  # brings the stream back - heals the mono blip at its cause, not by sampling.
  if [ "$SINK_STATE" = SUSPENDED ]; then
    CAR_SUSP=1
  elif [ "$CAR_SUSP" = 1 ]; then
    CAR_SUSP=0
    echo "Car resumed its stream; recreating the loopback to keep both channels"
    stop_loop; continue
  fi

  now=$(date +%s)
  if [ "$RECHECK_AT" -gt 0 ] && [ "$now" -ge "$RECHECK_AT" ]; then
    if [ "$PRESENT" = 1 ] || smo_playing; then
      echo "Restarting the car's stream once ($RECHECK), so a car that took it silently plays it"
      RECHECK=""; RECHECK_AT=0
      quick_restart "$SINK"; continue
    fi
    RECHECK_AT=$now               # wait for music before restarting
  fi
  # Both channels really reaching the car? (two bad checks in a row = act)
  if [ "$now" -ge "$NEXT_STEREO" ]; then
    NEXT_STEREO=$((now + 60))
    if stereo_ok "$SINK"; then
      STEREO_BAD=0
    else
      STEREO_BAD=$((STEREO_BAD + 1))
      if [ "$STEREO_BAD" -ge 2 ]; then
        echo "Right channel silent at the car (car suspended/resumed its stream); recreating the loopback"
        stop_loop; continue
      fi
      NEXT_STEREO=$((now + 2))     # confirm quickly, so a mono blip heals in ~4 s not ~10
    fi
  fi

  # Last resort: the car's stream is not taking audio at all.
  ts=$(car_transport_state)
  if [ -n "$ts" ] && [ "$ts" != active ]; then
    NOT_ACTIVE=$((NOT_ACTIVE + 1))
  else
    NOT_ACTIVE=0
  fi
  if [ "$NOT_ACTIVE" -ge 3 ] && [ $((now - LAST_NUDGE)) -ge 60 ]; then
    echo "Car stream is '$ts' while we are sending audio; nudging it (last resort)"
    nudge "$SINK"; LAST_NUDGE=$now; NOT_ACTIVE=0
    continue
  fi
  nap 2
done
