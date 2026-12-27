#!/bin/bash
# Supervisor: keeps listener.py alive (runs from LOCAL disk), runs 'signal_exec.py manage' every 60s, backs up session/state to the store.
# Render: code in the repo root, mutable state on the persistent disk: TG_LISTENER_DATA=/var/data/telegram, TG_BYBIT_DIR=/var/data/bybit.
# Store (/cursor/stores) backups run only when that directory exists, so they are skipped cleanly on Render.
# Single instance via flock. Checks every 5s; restarts the listener if its event-loop heartbeat (written every 5s) is stale > 75s,
# or its last successful Telegram round-trip is older than 300s. Also logs whole-box freezes (VM pause/hibernate): a wall-clock
# jump > 20s between two 5s ticks. Every FUSE (/cursor/stores) touch is time-limited so a slow store can never stall this loop.
CODE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STORE_TRADING="${TG_STORE_TRADING:-/cursor/stores/store-a8a17ffe-b66e-4899-95c8-d14c4e48fe92/trading}"
BYB="${TG_BYBIT_DIR:-$STORE_TRADING/bybit}"
# Render has no /cursor/stores: if no data dir is given and the store is absent, keep ledger/logs next to the code
if [ -z "${TG_BYBIT_DIR:-}" ] && [ ! -d "$STORE_TRADING" ]; then BYB="$CODE"; fi
STORE_T="$STORE_TRADING/telegram"
DIR="${TG_LISTENER_DATA:-$CODE}"          # listener runtime/state dir (logs, heartbeat, state, session)
mkdir -p "$DIR" "$BYB/logs" "$CODE/logs"
# signal_exec.py code: repo root if present, otherwise the data dir (box layout)
EXEC="$CODE/signal_exec.py"; [ -f "$EXEC" ] || EXEC="$BYB/signal_exec.py"
# seed config.json into the data dir on first start (channel ids are re-resolved from Telegram anyway)
[ -f "$DIR/config.json" ] || [ ! -f "$CODE/config.json" ] || cp -f "$CODE/config.json" "$DIR/config.json"
export TG_LISTENER_DATA="$DIR" TG_BYBIT_DIR="$BYB"
# Shadow mode (LISTENER_DRY=1): the manage backstop is read-only too, so a shadow instance never touches orders.
MANAGE_ARGS="manage"; [ "${LISTENER_DRY:-}" = "1" ] && MANAGE_ARGS="manage --dry-run"
HB_STALE=${SUP_HB_STALE_S:-75}; TG_STALE=${SUP_TG_STALE_S:-300}; GRACE=${SUP_START_GRACE_S:-90}; TICK=5
exec 9>/tmp/tg_supervisor.lock
flock -n 9 || exit 0
mkdir -p "$DIR/logs"
LPID=""; MPID=""; BPID=""; LSTART=0; LAST_M=0; LAST_B=0; PREV=$(date +%s)
slog() { echo "$(date '+%F %T') supervisor: $*" | tee -a "$DIR/supervisor.log"; }   # also stdout so Render's Logs tab shows it
trim() { f="$1"; sz=$(timeout 10 stat -c %s "$f" 2>/dev/null) || return 0; [ "${sz:-0}" -gt 5000000 ] && { timeout 30 tail -c 1000000 "$f" > "/tmp/tg_trim.tmp" && timeout 30 cp -f /tmp/tg_trim.tmp "$f"; rm -f /tmp/tg_trim.tmp; }; return 0; }
backup() {   # best effort, never blocks the supervisor loop (runs in background, every call time-limited)
  [ -d "$STORE_TRADING" ] || return 0      # no store (e.g. Render): skip
  B="$STORE_T/backup"; timeout 15 mkdir -p "$B" || return 0
  for f in state.json config.json; do [ -f "$DIR/$f" ] && timeout 15 cp -f "$DIR/$f" "$B/$f.tmp" && timeout 15 mv -f "$B/$f.tmp" "$B/$f"; done
  [ -f "$DIR/events.jsonl" ] && { tail -n 3000 "$DIR/events.jsonl" > /tmp/tg_events.tmp; timeout 15 cp -f /tmp/tg_events.tmp "$B/events.jsonl"; }
  [ -f "$DIR/session.session" ] || return 0   # StringSession (TG_STRING_SESSION) deployments have no sqlite session file
  timeout 40 python3 - "$DIR/session.session" "$B/session.session" <<'PY'
import sqlite3, sys, os
src, dst = sys.argv[1], sys.argv[2]
tmp = "/tmp/tg_session_backup.sqlite"
try: os.remove(tmp)
except OSError: pass
a = sqlite3.connect("file:%s?mode=ro" % src, uri=True, timeout=5); b = sqlite3.connect(tmp)
a.backup(b); b.close(); a.close()
import shutil; shutil.copyfile(tmp, dst + ".tmp"); os.replace(dst + ".tmp", dst)
PY
}
start_listener() {
  # never a second copy: listener.py also holds an exclusive flock on listener.lock
  slog "starting listener ($1)"
  ( cd "$CODE" && exec python3 "$CODE/listener.py" >> "$DIR/listener.out" 2>&1 9>&- ) &
  LPID=$!; LSTART=$(date +%s)
}
# Stream listener output to stdout for Render's Logs tab (listener.py logs to listener.log; its stdout/stderr go to listener.out).
# 9>&-: the tail must never inherit the supervisor flock.
touch "$DIR/listener.log" "$DIR/listener.out"
tail -n 20 -F "$DIR/listener.log" "$DIR/listener.out" 2>/dev/null 9>&- &
slog "supervisor up (pid $$; heartbeat stale>${HB_STALE}s, telegram stale>${TG_STALE}s, tick ${TICK}s)"
while true; do
  now=$(date +%s)
  gap=$((now-PREV)); PREV=$now
  if [ "$gap" -gt 20 ]; then
    slog "BOX FREEZE: whole box was paused ~${gap}s (VM pause/hibernate; nothing on the box runs then) - checking listener now"
    echo "$(date '+%F %T') supervisor: box paused ~${gap}s" >> "$DIR/freezes.log"
  fi
  # --- listener
  if [ -n "$LPID" ] && kill -0 "$LPID" 2>/dev/null; then
    hb=$(cat "$DIR/heartbeat" 2>/dev/null); hb=${hb:-0}; tgok=$(cat "$DIR/tg_ok" 2>/dev/null); tgok=${tgok:-0}
    reason=""
    if [ $((now-LSTART)) -gt "$GRACE" ]; then
      [ $((now-hb)) -gt "$HB_STALE" ] && reason="event-loop heartbeat stale ($((now-hb))s > ${HB_STALE}s)"
      [ -z "$reason" ] && [ $((now-tgok)) -gt "$TG_STALE" ] && reason="no Telegram round-trip for $((now-tgok))s (> ${TG_STALE}s)"
    fi
    if [ -n "$reason" ]; then
      slog "$reason, killing listener $LPID"
      kill "$LPID" 2>/dev/null
      for i in 1 2 3 4; do kill -0 "$LPID" 2>/dev/null || break; sleep 0.5; done
      kill -9 "$LPID" 2>/dev/null; wait "$LPID" 2>/dev/null
      start_listener "restart after: $reason"
    fi
  else
    if [ -n "$LPID" ]; then wait "$LPID" 2>/dev/null; rc=$?; start_listener "previous listener $LPID exited rc=$rc"; else start_listener "supervisor start"; fi
  fi
  # --- manage loop (every 60s, never overlapping)
  if { [ -z "$MPID" ] || ! kill -0 "$MPID" 2>/dev/null; } && [ $((now-LAST_M)) -ge 60 ]; then
    ( cd "$BYB" && echo "--- $(date '+%F %T')" >> "$BYB/logs/manage.log" && exec timeout 120 python3 "$EXEC" $MANAGE_ARGS >> "$BYB/logs/manage.log" 2>&1 9>&- ) &
    MPID=$!; LAST_M=$now
  fi
  # --- backup of session/state to the store (every 5 min, background)
  if { [ -z "$BPID" ] || ! kill -0 "$BPID" 2>/dev/null; } && [ -d "$STORE_TRADING" ] && [ $((now-LAST_B)) -ge 300 ]; then
    ( backup >> "$DIR/supervisor.log" 2>&1 9>&- ) &
    BPID=$!; LAST_B=$now
  fi
  # --- log trimming (about once a minute; store path time-limited)
  if [ $((now % 60)) -lt $TICK ]; then { trim "$DIR/listener.out"; trim "$DIR/supervisor.log"; trim "$BYB/logs/manage.log"; } 9>&-; fi
  sleep $TICK 9>&-   # 9>&-: a child must never inherit the supervisor lock (a killed supervisor's sleep kept it held)
done
