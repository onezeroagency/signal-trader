#!/usr/bin/env python3
"""Live READ-ONLY Telegram listener for Ilja's trade signals.

Daniel channel  : new post that parses as a signal -> signal_exec.py execute --channel daniel (MARKET entry)
Danny channel   : "DANNY LIVE | VIP марафон" - same as Daniel (execute --channel danny); direction is inferred from the LEVELS by signal_exec
                  (his LONG/SHORT header is often wrong); "Заполняю X Short/Long" pre-posts and chatter are logged only.
Big Whale/SIGNAL: new post that parses as a signal -> execute --channel whale --equity-basis usdt (auto, standing permission 14 Dec 11:01)
Every event     : appended to events.jsonl and POSTed to $SIGNAL_WEBHOOK_URL (if set)

Env: TG_API_HASH (required), SIGNAL_WEBHOOK_URL, SIGNAL_WEBHOOK_SECRET (optional),
     LISTENER_DRY=1 (use 'plan' instead of 'execute'), TG_LISTENER_DATA (data dir override, tests),
     TG_BYBIT_DIR (signal_exec data dir: ledger.json + logs/), TG_API_ID (falls back to the api_id file),
     TG_STRING_SESSION (optional Telethon StringSession; otherwise the SQLite session in the data dir)
Render: code in the repo root, TG_LISTENER_DATA=/var/data/telegram, TG_BYBIT_DIR=/var/data/bybit (persistent disk).
Never sends/reads-marks/reacts in Telegram. Never prints secrets.
"""
import asyncio, json, os, re, subprocess, sys, tempfile, time, logging, threading, urllib.request, urllib.error, fcntl, shutil
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
# Runtime dir = LOCAL disk (the /cursor/stores FUSE mount is slow (~0.3s/write) and its sqlite locking is flaky, which froze the event loop).
# The store keeps the master copy of the code and periodic backups of session/state (see supervisor.sh / start.sh).
DATA = os.environ.get("TG_LISTENER_DATA", HERE)
os.makedirs(DATA, exist_ok=True)
STORE_TRADING = os.environ.get("TG_STORE_TRADING", "/cursor/stores/store-a8a17ffe-b66e-4899-95c8-d14c4e48fe92/trading")
BYBIT = os.environ.get("TG_BYBIT_DIR", os.path.join(STORE_TRADING, "bybit"))
# signal_exec.py CODE lives next to this file (repo root on Render); BYBIT is only its data dir (ledger/logs) when the code
# is not there. Falls back to BYBIT for the box layout where code + data share the store directory.
EXEC = os.path.join(HERE, "signal_exec.py")
if not os.path.exists(EXEC): EXEC = os.path.join(BYBIT, "signal_exec.py")
EXEC_CWD = BYBIT if os.path.isdir(BYBIT) else HERE
RIGA = ZoneInfo("Europe/Riga")
PROXY = ("http", "127.0.0.1", 8791)
# Connection paths, tried in this order; on a failed connect the next one is used (wraps around).
#  ws    : Telethon -> local SOCKS5 bridge (ws_bridge.py) -> wss://<dc>.web.telegram.org/apiws over the box's OWN network.
#          Works with the owner's computer offline (primary).
#  proxy : raw MTProto through the 127.0.0.1:8791 egress proxy. NOTE: that proxy only reaches Telegram while the owner's
#          computer is connected (its "desktop" egress route); with the computer offline it answers 502 / closes.
#  direct: raw MTProto without proxy (blocked from the box as of 2026-12-14; kept as a last resort).
CONN_PATHS = [p.strip() for p in os.environ.get("LISTENER_CONN_PATHS", "ws,proxy,direct").split(",") if p.strip()]
_path_idx = 0
_client = None
DANNY_CHAT_ID = -1003812270579   # "DANNY LIVE | VIP марафон"
MAX_AGE_S = int(os.environ.get("LISTENER_MAX_AGE_S", "1800"))   # 23 Dec 2026: 30 min (was 6h); signal_exec also checks 1m candles since the post (--posted-ms)   # late signals still go to signal_exec, whose price check (<=0.5% past entry, not past TP1/stop) decides; only >6h old is skipped
DRY = os.environ.get("LISTENER_DRY") == "1"
CONFIG = os.path.join(DATA, "config.json")
STATE = os.path.join(DATA, "state.json")
EVENTS = os.path.join(DATA, "events.jsonl")
HEARTBEAT = os.path.join(DATA, "heartbeat")        # event-loop health (written by a loop task)
TG_OK_FILE = os.path.join(DATA, "tg_ok")           # last time a real Telegram round-trip succeeded
LOCK_FILE = os.path.join(DATA, "listener.lock")
LOOP_STALE_S = int(os.environ.get("LISTENER_LOOP_STALE_S", "60"))     # thread watchdog: loop not ticking -> hard exit
# Box freeze detection (2026-12-17): every multi-minute "stall" in the logs coincided with the WHOLE box VM being paused /
# hibernated (supervisor + manage loop frozen too, 'virtual machine fork' in dmesg). Nothing inside the box can run while it is
# paused, so the goal is the fastest possible recovery on resume: the watchdog thread ticks every 2s, and a wall-clock jump
# > BOX_FREEZE_S between two ticks means we were frozen -> log it and hard-exit so the supervisor starts a fresh client
# (old TCP/WS links to Telegram are dead after a pause) and the startup catch-up poll picks up anything posted meanwhile.
BOX_FREEZE_S = int(os.environ.get("LISTENER_BOX_FREEZE_S", "20"))
FREEZE_LOG = os.path.join(DATA, "freezes.log")
TG_SOFT_STALE_S = int(os.environ.get("LISTENER_TG_SOFT_S", "90"))     # no Telegram round-trip -> reconnect the client
TG_HARD_STALE_S = int(os.environ.get("LISTENER_TG_HARD_S", "240"))    # still nothing -> hard exit (supervisor restarts)
_last_loop_tick = time.time()
_last_tg_ok = time.time()

log = logging.getLogger("listener")
log.setLevel(logging.INFO)
_h = RotatingFileHandler(os.path.join(DATA, "listener.log"), maxBytes=1_000_000, backupCount=3)
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_h)
if sys.stderr.isatty(): log.addHandler(logging.StreamHandler())

class _Dedup(logging.Filter):
    """telethon logs the same connection error many times per second; keep one line per message per 60s."""
    def __init__(self): super().__init__(); self.last = {}
    def filter(self, rec):
        k = rec.getMessage()[:120]; now = time.time()
        if now - self.last.get(k, 0) < 60: return False
        self.last[k] = now
        if len(self.last) > 500: self.last.clear()
        return True
_tl = logging.getLogger("telethon")
_tl.setLevel(logging.WARNING); _tl.propagate = False
_th = RotatingFileHandler(os.path.join(DATA, "listener.log"), maxBytes=1_000_000, backupCount=3)
_th.setFormatter(logging.Formatter("%(asctime)s TELETHON %(levelname)s %(message)s")); _th.addFilter(_Dedup())
_tl.addHandler(_th)

exec_lock = asyncio.Lock() if False else None  # created in main (needs running loop)

# ---------------------------------------------------------------- state
def load_json(p, default):
    try:
        with open(p) as f: return json.load(f)
    except Exception: return default

def save_json(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w") as f: json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)

state = {"seen": [], "last_ids": {}}

def mark_seen(chat_id, msg_id):
    key = "%s:%s" % (chat_id, msg_id)
    if key in state["seen"]: return False
    state["seen"].append(key)
    state["seen"] = state["seen"][-3000:]
    # last_ids (poll watermark) is advanced only by the poll loop, in id order
    try: save_json(STATE, state)
    except Exception: log.exception("state save failed")
    return True

# ---------------------------------------------------------------- output
def riga(dt):
    if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(RIGA).strftime("%Y-%m-%d %H:%M:%S %Z")

def write_event(ev):
    try:
        with open(EVENTS, "a") as f: f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception: log.exception("events write failed")

def post_webhook(payload):
    url = os.environ.get("SIGNAL_WEBHOOK_URL")
    if not url: return "no-webhook-url"
    hdrs = {"Content-Type": "application/json"}
    sec = os.environ.get("SIGNAL_WEBHOOK_SECRET")
    if sec: hdrs["Authorization"] = "Bearer " + sec
    data = json.dumps(payload, ensure_ascii=False).encode()
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=20) as r:
                return "webhook-%s" % r.status
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
        except Exception as e:
            last = type(e).__name__
        time.sleep(2 * (i + 1))
    log.error("webhook failed after 3 tries: %s", last)
    return "webhook-failed(%s)" % last

async def notify(channel, posted_at, text, action, summary):
    payload = {"channel": channel, "posted_at_riga": posted_at, "text": text, "action": action, "result_summary": summary}
    write_event(dict(payload, logged_at_riga=riga(datetime.now(timezone.utc))))
    st = await asyncio.get_running_loop().run_in_executor(None, post_webhook, payload)
    log.info("notified channel=%s action=%s (%s)", channel, action, st)
    return payload

# ---------------------------------------------------------------- executor calls
def run_exec(args, text, timeout=180):
    """run signal_exec.py; returns (rc, human_text, json_or_None). Never prints secrets."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write(text); fn = f.name
    try:
        p = subprocess.run([sys.executable, EXEC] + args + ["--text-file", fn] if args[0] != "manage" else [sys.executable, EXEC] + args,
                           capture_output=True, text=True, timeout=timeout, cwd=EXEC_CWD)
        out = (p.stdout or "").strip().splitlines()
        j = None
        if out:
            try: j = json.loads(out[-1]); out = out[:-1]
            except Exception: pass
        err = (p.stderr or "").strip()
        human = "\n".join(out) + (("\nSTDERR: " + err[-500:]) if err and p.returncode else "")
        return p.returncode, human, j
    except subprocess.TimeoutExpired:
        return 124, "executor timed out after %ss" % timeout, None
    finally:
        try: os.unlink(fn)
        except Exception: pass

def cap(s, n=1800): return s if len(s) <= n else s[:n] + "…[truncated]"

# ---------------------------------------------------------------- core handler
async def process(channel, chat_id, msg_id, text, date, edited=False, now=None):
    """channel: 'daniel' | 'danny' | 'whale'. Returns the payload that was notified (or None)."""
    posted = riga(date)
    text = text if text and text.strip() else "[no text / media only]"
    loop = asyncio.get_running_loop()
    if edited:
        log.info("EDIT %s msg=%s (logged only)", channel, msg_id)
        return await notify(channel, posted, text, "edit_logged_only", "Message %s was edited; nothing executed." % msg_id)
    if not mark_seen(chat_id, msg_id):
        log.info("dup %s:%s skipped", chat_id, msg_id); return None
    log.info("NEW %s msg=%s posted=%s: %s", channel, msg_id, posted, text[:120].replace("\n", " | "))
    try:
        rc, human, j = await loop.run_in_executor(None, run_exec, ["parse", "--channel", channel], text, 60)
        is_signal = bool(j and j.get("ok"))
        if not is_signal:
            why = (j or {}).get("error") or human[:200]
            if re.search(r"заполня", text, re.I):
                return await notify(channel, posted, text, "logged_not_signal", "Pre-announcement ('Заполняю ...'); logged only, NOT traded (%s)." % why)
            return await notify(channel, posted, text, "logged_not_signal", "Not a parseable trade signal (%s)." % why)
        sig = j.get("signal", {})
        brief = "%s %s lev=%s entry=%s stop=%s TPs=%s margin=$%s" % (sig.get("coin"), sig.get("direction"), sig.get("leverage"), sig.get("entry"), sig.get("stop"), "/".join(sig.get("tps", [])), sig.get("margin_usd", "?"))
        # daniel
        age = ((now or datetime.now(timezone.utc)) - (date if date.tzinfo else date.replace(tzinfo=timezone.utc))).total_seconds()
        if age > MAX_AGE_S:
            return await notify(channel, posted, text, "signal_stale_not_executed",
                                "Signal reached the listener %d s after posting (limit %d s); NOT executed. Parsed: %s" % (age, MAX_AGE_S, brief))
        async with exec_lock:
            mode = "plan" if DRY else "execute"
            extra = ["--equity-basis", "usdt"] if channel == "whale" else []
            _d = date if date.tzinfo else date.replace(tzinfo=timezone.utc)
            extra = extra + ["--posted-ms", str(int(_d.timestamp() * 1000))]
            rc, human, xj = await loop.run_in_executor(None, run_exec, [mode, "--channel", channel] + extra, text, 180)
        res = (xj or {}).get("result")
        if DRY: action = "dry_run_plan_only"
        elif rc != 0 or res in ("failed", "refused", "refused_duplicate"): action = "execute_failed" if res not in ("refused", "refused_duplicate") else "refused"
        elif res == "skipped": action = "skipped"
        elif res == "placed_unconfirmed": action = "executed"   # order placed; manage confirms the fill
        else: action = "executed"
        return await notify(channel, posted, text, action, "Parsed: %s\n%s (rc=%s):\n%s" % (brief, mode.upper(), rc, cap(human)))
    except Exception as e:
        log.exception("handler failed for %s:%s", chat_id, msg_id)
        return await notify(channel, posted, text, "listener_error", "Listener error: %s: %s" % (type(e).__name__, str(e)[:300]))

route_lock = None  # serialises push and poll so one message is never handled twice concurrently

async def route_message(route, chat_id, m, edited=False, source="push"):
    """Shared by push updates and the polling fallback."""
    async with route_lock:
        if chat_id == route["dan_id"]:
            return await process("daniel", chat_id, m.id, m.raw_text, m.date, edited)
        if route.get("dny_id") is not None and chat_id == route["dny_id"]:
            return await process("danny", chat_id, m.id, m.raw_text, m.date, edited)
        if chat_id == route["wh_id"]:
            if topic_of(m) != route["wh_topic"]:
                return await other_topic(chat_id, m, edited)
            return await process("whale", chat_id, m.id, m.raw_text, m.date, edited)
    return None

async def other_topic(chat_id, m, edited):
    """Post in a Big Whale topic that is NOT the SIGNAL topic: never executed, but if it parses as a signal we log+notify loudly
    so a changed topic layout can't silently swallow entries."""
    if edited or not m.raw_text: return None
    if not mark_seen(chat_id, m.id): return None
    loop = asyncio.get_running_loop()
    rc, human, j = await loop.run_in_executor(None, run_exec, ["parse", "--channel", "whale"], m.raw_text, 60)
    if j and j.get("ok"):
        log.warning("SIGNAL-LOOKING post msg=%s in NON-signal topic %s (not executed)", m.id, topic_of(m))
        return await notify("whale", riga(m.date), m.raw_text, "signal_in_other_topic_not_executed",
                            "Parsed as a signal but posted in topic %s, not the SIGNAL topic; NOT executed." % topic_of(m))
    log.info("whale msg=%s in other topic %s ignored (not a signal)", m.id, topic_of(m))
    return None

POLL_EVERY_S = int(os.environ.get("LISTENER_POLL_S", "20"))
POLL_LIMIT = 10

async def poll_once(client, route):
    caught = 0
    chans = [("daniel", route["dan_id"]), ("whale", route["wh_id"])] + ([("danny", route["dny_id"])] if route.get("dny_id") is not None else [])
    for name, cid in chans:
        last = int(state["last_ids"].get(str(cid), 0))
        msgs = [m async for m in client.iter_messages(cid, limit=POLL_LIMIT, min_id=last)]
        if len(msgs) == POLL_LIMIT and min(x.id for x in msgs) > last + 1:
            # more than POLL_LIMIT new messages: fetch the whole gap so nothing is skipped
            msgs = [m async for m in client.iter_messages(cid, min_id=last)]
        for m in sorted(msgs, key=lambda x: x.id):
            if m.id <= last: continue
            key = "%s:%s" % (cid, m.id)
            in_topic = not (cid == route["wh_id"] and topic_of(m) != route["wh_topic"])
            if in_topic and key not in state["seen"]:
                log.info("POLL caught %s msg=%s that push missed (posted %s)", name, m.id, riga(m.date))
                caught += 1
            try:
                await route_message(route, cid, m, False, "poll")
            except Exception: log.exception("poll routing failed for %s:%s", cid, m.id)
            if m.id > state["last_ids"].get(str(cid), 0):
                state["last_ids"][str(cid)] = m.id
                try: save_json(STATE, state)
                except Exception: log.exception("state save failed")
    return caught

async def poll_loop(client, route):
    n = 0
    log.info("poll loop started (every %ss, limit %s)", POLL_EVERY_S, POLL_LIMIT)
    while True:
        await asyncio.sleep(POLL_EVERY_S)
        try:
            await asyncio.wait_for(poll_once(client, route), 120)
            n += 1
            mark_tg_ok()
            with open(os.path.join(DATA, "poll_heartbeat"), "w") as f: f.write(str(int(time.time())))
            if n % 15 == 0: log.info("poll loop alive (%d polls, last-seen %s)", n, state["last_ids"])
        except asyncio.CancelledError: raise
        except asyncio.TimeoutError: log.error("poll timed out (120s)")
        except Exception: log.exception("poll failed")

# ---------------------------------------------------------------- telegram
def topic_of(m):
    """forum topic id of a message in a forum supergroup (General topic = 1)."""
    r = getattr(m, "reply_to", None)
    if r is not None and getattr(r, "forum_topic", False):
        return getattr(r, "reply_to_top_id", None) or getattr(r, "reply_to_msg_id", None) or 1
    return 1

async def resolve(client):
    from telethon import functions
    cfg = load_json(CONFIG, {})
    dan = wh = dny = None
    async for d in client.iter_dialogs():
        n = (d.name or "").lower()
        if dan is None and "икс" in n and "даниэл" in n: dan = d
        if wh is None and "private" in n and "whale" in n: wh = d
        if dny is None and (d.id == DANNY_CHAT_ID or ("danny" in n and "live" in n)): dny = d
        if dan and wh and dny: break
    if not dan or not wh: raise RuntimeError("could not resolve both chats (daniel=%s whale=%s)" % (bool(dan), bool(wh)))
    topics = await client(functions.messages.GetForumTopicsRequest(peer=wh.entity, offset_date=None, offset_id=0, offset_topic=0, limit=100))
    sig = [t for t in topics.topics if "signal" in (getattr(t, "title", "") or "").lower()]
    if not sig: raise RuntimeError("SIGNAL topic not found in %s" % wh.name)
    cfg = {"daniel": {"chat_id": dan.id, "name": dan.name},
           "danny": {"chat_id": dny.id, "name": dny.name} if dny else None,
           "whale": {"chat_id": wh.id, "name": wh.name, "topic_id": sig[0].id, "topic_title": sig[0].title},
           "resolved_at_riga": riga(datetime.now(timezone.utc))}
    if not dny: log.error("DANNY LIVE chat (%s) not found among dialogs: running WITHOUT the danny channel", DANNY_CHAT_ID); cfg.pop("danny")
    save_json(CONFIG, cfg)
    return cfg

def mark_tg_ok():
    global _last_tg_ok
    _last_tg_ok = time.time()
    try:
        with open(TG_OK_FILE, "w") as f: f.write(str(int(_last_tg_ok)))
    except Exception: pass

async def heartbeat(client):
    """Event-loop health: ticks every 5s, in memory (read by the watchdog thread) and on disk (read by the supervisor, stale > 75s = restart)."""
    global _last_loop_tick
    while True:
        _last_loop_tick = time.time()
        try:
            tmp = HEARTBEAT + ".tmp"
            with open(tmp, "w") as f: f.write(str(int(_last_loop_tick)))
            os.replace(tmp, HEARTBEAT)
        except Exception: log.exception("heartbeat")
        await asyncio.sleep(5)

async def link_monitor(client):
    """Real Telegram health: a GetState round-trip every 30s. If nothing succeeded for TG_SOFT_STALE_S, drop the connection
    (main() then rebuilds the client); the watchdog thread hard-exits if even that doesn't recover."""
    from telethon import functions
    while True:
        await asyncio.sleep(30)
        try:
            await asyncio.wait_for(client(functions.updates.GetStateRequest()), 25)
            mark_tg_ok()
        except asyncio.CancelledError: raise
        except Exception as e:
            log.warning("link check failed: %s %s (last ok %ds ago)", type(e).__name__, str(e)[:80], time.time() - _last_tg_ok)
        age = time.time() - _last_tg_ok
        if age > TG_SOFT_STALE_S:
            log.error("no Telegram round-trip for %ds -> reconnecting client", age)
            try: await asyncio.wait_for(client.disconnect(), 20)
            except Exception: log.exception("disconnect during reconnect")
            return

def watchdog_thread():
    """Runs outside the event loop: if the loop stops ticking (blocked I/O, deadlock) or Telegram stays dead, kill the process
    so the supervisor / outer loop starts a fresh one."""
    prev = time.time()
    while True:
        time.sleep(2)
        now = time.time()
        gap = now - prev; prev = now
        if gap > BOX_FREEZE_S:
            msg = "BOX FREEZE: whole box was paused ~%ds (until %s) -> hard exit for a fresh Telegram connection + catch-up" % (gap, riga(datetime.now(timezone.utc)))
            log.error(msg)
            try:
                with open(FREEZE_LOG, "a") as f: f.write("%s listener: %s\n" % (riga(datetime.now(timezone.utc)), msg))
            except Exception: pass
            logging.shutdown(); os._exit(6)
        if now - _last_loop_tick > LOOP_STALE_S:
            log.error("WATCHDOG: event loop stalled %ds -> hard exit", now - _last_loop_tick)
            logging.shutdown(); os._exit(3)
        if now - _last_tg_ok > TG_HARD_STALE_S:
            log.error("WATCHDOG: no Telegram round-trip for %ds -> hard exit", now - _last_tg_ok)
            logging.shutdown(); os._exit(4)

def acquire_single_instance():
    """One listener per session file, ever (the session sqlite must not be shared)."""
    global _lock_fh
    _lock_fh = open(LOCK_FILE, "w")
    try: fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.error("another listener already holds %s; exiting", LOCK_FILE); raise SystemExit(0)
    _lock_fh.write(str(os.getpid())); _lock_fh.flush()
_lock_fh = None

async def main():
    global exec_lock, state
    from telethon import TelegramClient, events
    global route_lock
    exec_lock = asyncio.Lock()
    route_lock = asyncio.Lock()
    hb = asyncio.create_task(heartbeat(None))   # tick from the very start, so a slow connect/startup is not mistaken for a stall
    state = load_json(STATE, {"seen": [], "last_ids": {}})
    if os.environ.get("TG_API_ID", "").strip():
        api_id = int(os.environ["TG_API_ID"].strip())
    else:
        api_id = int(open(os.path.join(DATA if os.path.exists(os.path.join(DATA, "api_id")) else HERE, "api_id")).read().strip())
    global _client, _path_idx
    from telethon import connection as tconn
    path = CONN_PATHS[_path_idx % len(CONN_PATHS)]
    kw = dict(connection_retries=3, retry_delay=3, timeout=15, auto_reconnect=True, request_retries=4)
    if path == "ws":
        from ws_bridge import start_bridge
        _srv, bport = await start_bridge()
        kw.update(proxy=("socks5", "127.0.0.1", bport), connection=tconn.ConnectionTcpObfuscated)
    elif path == "proxy":
        kw.update(proxy=PROXY)
    log.info("connecting via path=%s", path)
    _ss = os.environ.get("TG_STRING_SESSION", "").strip()
    if _ss:
        from telethon.sessions import StringSession
        session = StringSession(_ss)
    else:
        session = os.path.join(DATA, "session")
    client = TelegramClient(session, api_id, os.environ["TG_API_HASH"], **kw)
    _client = client
    try:
        await asyncio.wait_for(client.connect(), 60)
        if not await asyncio.wait_for(client.is_user_authorized(), 30): raise SystemExit("session not authorized")
    except SystemExit: raise
    except BaseException as e:
        log.error("connect via path=%s failed: %s %s -> next path", path, type(e).__name__, str(e)[:120])
        _path_idx += 1
        raise
    log.info("connected via path=%s", path)
    mark_tg_ok()
    cfg = await asyncio.wait_for(resolve(client), 120)
    startup = datetime.now(timezone.utc)
    dan_id, wh_id, wh_topic = cfg["daniel"]["chat_id"], cfg["whale"]["chat_id"], cfg["whale"]["topic_id"]
    dny_id = cfg["danny"]["chat_id"] if cfg.get("danny") else None
    latest = {}
    async def _latest(name, cid):
        async for m in client.iter_messages(cid, limit=1):
            latest[str(cid)] = m.id
            log.info("startup: current latest message id in %s = %s (%s)", name, m.id, riga(m.date))
    for name, cid in (("daniel", dan_id), ("whale", wh_id)) + ((("danny", dny_id),) if dny_id is not None else ()):
        await asyncio.wait_for(_latest(name, cid), 30)   # a stuck RPC must never hang startup
    if not state.get("poll_v1_baseline"):
        # first start after the polling change: start from the CURRENT latest ids, never touch older messages
        for cid, mid in latest.items(): state["last_ids"][cid] = mid
        state["poll_v1_baseline"] = True
        log.info("startup: poll baseline set to current latest ids %s (older messages will not be processed)", latest)
    else:
        for cid, mid in latest.items(): state["last_ids"].setdefault(cid, mid)
        log.info("startup: resuming from stored last-seen ids %s", state["last_ids"])
    save_json(STATE, state)
    try:
        await asyncio.wait_for(client.catch_up(), 60)
        log.info("startup: catch_up() done")
    except Exception: log.exception("startup: catch_up() failed")
    log.info("listener up (dry=%s, path=%s) daniel=%s whale=%s topic=%s danny=%s", DRY, path, dan_id, wh_id, wh_topic, dny_id)

    route = {"dan_id": dan_id, "wh_id": wh_id, "wh_topic": wh_topic, "dny_id": dny_id}
    # catch up RIGHT NOW from the stored watermark (posts made while we were down), not after the first 20s poll tick.
    # process() still applies the >6h age rule and signal_exec applies its price rules (TP1/stop/50% of the way to TP1).
    try:
        n_caught = await asyncio.wait_for(poll_once(client, route), 180)
        log.info("startup: catch-up poll done (%s message(s) caught that push never saw)", n_caught)
    except Exception: log.exception("startup catch-up poll failed (the 20s poll loop will retry)")

    async def on_msg(ev, edited):
        try:
            mark_tg_ok()
            m = ev.message
            cid = ev.chat_id
            if not edited and m.id <= state["last_ids"].get(str(cid), 0) and "%s:%s" % (cid, m.id) not in state["seen"]:
                log.info("push: message %s in %s ignored (at/below last-seen watermark, never processed)", m.id, cid); return
            await route_message(route, cid, m, edited, "push")
        except Exception: log.exception("on_msg failed")

    watch = [dan_id, wh_id] + ([dny_id] if dny_id is not None else [])
    @client.on(events.NewMessage(chats=watch))
    async def _new(ev): await on_msg(ev, False)
    @client.on(events.MessageEdited(chats=watch))
    async def _edit(ev): await on_msg(ev, True)

    poll = asyncio.create_task(poll_loop(client, route))
    lm = asyncio.create_task(link_monitor(client))
    try: await client.run_until_disconnected()
    finally:
        hb.cancel(); poll.cancel(); lm.cancel()
        try: await asyncio.wait_for(client.disconnect(), 15)
        except Exception: pass

def close_client():
    """Release the session sqlite after a crashed/ended run. Without this, a client from a failed run kept an open
    write transaction on session.session and every later run in this process died with 'database is locked'."""
    global _client
    c, _client = _client, None
    if c is None: return
    try:
        if c.is_connected(): asyncio.run(asyncio.wait_for(c.disconnect(), 10))
    except Exception: pass
    try: c.session.close()
    except Exception: pass

if __name__ == "__main__":
    acquire_single_instance()
    threading.Thread(target=watchdog_thread, daemon=True).start()
    while True:
        try:
            asyncio.run(main()); log.warning("disconnected; restarting in 5s")
        except SystemExit: raise
        except KeyboardInterrupt: break
        except Exception as e:
            log.exception("main crashed; restarting in 5s")
            if "database is locked" in str(e):
                log.error("session db locked -> hard exit so the supervisor starts a clean process"); logging.shutdown(); os._exit(5)
        finally:
            close_client()
        _last_loop_tick = time.time(); _last_tg_ok = time.time()   # fresh grace period for the new client
        time.sleep(5)
