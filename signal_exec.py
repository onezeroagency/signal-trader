#!/usr/bin/env python3
"""Telegram trade signal -> Bybit V5 USDT-perpetual orders (one-way mode, positionIdx 0).

Commands:
  parse   --channel daniel|whale --text "..."          offline parse (add --resolve to look up the symbol)
  plan    --channel ... --text "..."                   dry run with live prices/instrument info (reads only)
  execute --channel ... --text "..."                   REAL execution (places orders)
  manage  [--dry-run]                                  backstop: TPs / stop if execute could not finish, move SL to fee-inclusive break-even after TP1, record P&L
  status  [--dry-run]                                  ledger + exchange state of tool-tagged trades only

Credentials come from the env (BYBIT_API_KEY / BYBIT_API_SECRET) via bybit.py and are never printed.
Output: human-readable lines, then a final JSON line.
"""
import os, sys, re, json, time, uuid, hashlib, argparse, math, copy, contextlib
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP, ROUND_HALF_UP, InvalidOperation

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bybit  # noqa: E402

D = Decimal
# Ledger location: --ledger > SIGNAL_LEDGER > SIGNAL_DATA_DIR / TG_BYBIT_DIR (Render persistent disk, e.g. /var/data/bybit) > next to this file.
_DATA_DIR = os.environ.get("SIGNAL_DATA_DIR") or os.environ.get("TG_BYBIT_DIR") or HERE
if _DATA_DIR != HERE:
    try: os.makedirs(_DATA_DIR, exist_ok=True)
    except OSError: pass
DEFAULT_LEDGER = os.environ.get("SIGNAL_LEDGER") or os.path.join(_DATA_DIR, "ledger.json")
PREFIX = {"daniel": "tg-daniel-", "whale": "tg-whale-", "danny": "tg-danny-"}
FIXED_MARGIN = ("daniel", "danny")   # channels that post "$ margin + leverage" (Daniel-style sizing); danny = "DANNY LIVE | VIP марафон" (added 14 Dec 2026)
ACTIVE = ("placing", "pending_entry", "open", "closing")
TP_RATIOS = {1: [D(1)], 2: [D("0.5"), D("0.5")], 3: [D("0.3"), D("0.5"), D("0.2")]}
MISSED_PCT = D("0.005")
ENTRY_MAX_AGE_MS = 24 * 3600 * 1000
WHALE_RISK_PCT = D("0.03"); WHALE_RISK_PCT_AFTER_LOSSES = D("0.02")
MAX_OPEN_RISK_PCT = D("0.06"); WHALE_MARGIN_FRAC = D("0.20"); LOSS_STREAK_N = 3
LIQ_MMR = D("0.005")        # maintenance-margin allowance in the conservative liquidation estimate 1/lev - 0.005
# Fee-inclusive break-even after TP1 (all channels, 14 Dec 2026): market entry taker fee + market stop taker fee + slippage buffer
BE_ENTRY_FEE = D("0.00055"); BE_STOP_FEE = D("0.00055"); BE_FEES = BE_ENTRY_FEE + BE_STOP_FEE
# 16 Dec 2026 (Ilja): Danny + Daniel trades move the stop to the BARE average entry after TP1 (FARTCOIN got wicked out 3 ticks under the fee BE); Whale keeps fee-inclusive BE
BARE_BE_CHANNELS = {"danny", "daniel"}   # these also wait for TP2 (not TP1) before moving the stop
BE_BUFFER_PCT = D("0.0002")   # slippage buffer = max(1 tick, 0.02% of the average fill)
LIQ_SAFETY = D("0.8")       # the stop must sit within 80% of that estimated liquidation distance
# On this Bybit UNIFIED account the conservative 1/lev estimate is treated as the truth: the real liqPrice of the 25x GRASS cross
# short (entry 0.3050, liq 0.3109) was only ~1.9% away. A lower leverage means more margin for the same notional, not a smaller position.

def liq_distance(lev):
    """Estimated liquidation distance as a fraction of price at leverage lev (conservative)."""
    return D(1) / D(int(lev)) - LIQ_MMR

def stop_safe_at(lev, stop_frac):
    ld = liq_distance(lev)
    return ld > 0 and stop_frac <= LIQ_SAFETY * ld

def max_safe_leverage(stop_frac, cap, floor=1):
    """Highest integer leverage L, floor <= L <= cap, with stop_frac <= 0.8 * (1/L - 0.005); None if even floor is not safe."""
    for L in range(int(cap), int(floor) - 1, -1):
        if stop_safe_at(L, stop_frac): return L
    return None

class Refuse(Exception):
    """Hard refusal: signal cannot / must not be executed."""
class ApiError(Exception):
    pass

# ----------------------------------------------------------------------------- numbers
def dec(x):
    return x if isinstance(x, Decimal) else D(str(x))
def floor_step(x, step):
    return (dec(x) / step).to_integral_value(ROUND_DOWN) * step
def round_tick(x, tick):
    return (dec(x) / tick).to_integral_value(ROUND_HALF_UP) * tick
def ceil_tick(x, tick):
    return (dec(x) / tick).to_integral_value(ROUND_UP) * tick
def floor_tick(x, tick):
    return (dec(x) / tick).to_integral_value(ROUND_DOWN) * tick
def fee_breakeven(avg, long_, tick):
    """Stop price that covers the taker entry fee + market-stop fee + slippage buffer (max(1 tick, 0.02%)).
    LONG: avg*(1 + fees + buffer) rounded UP to the tick; SHORT: avg*(1 - fees - buffer) rounded DOWN to the tick."""
    avg = dec(avg); tick = dec(tick)
    buf = max(tick / avg, BE_BUFFER_PCT)
    if long_: return ceil_tick(avg * (1 + BE_FEES + buf), tick)
    return floor_tick(avg * (1 - BE_FEES - buf), tick)
def be_on_wrong_side(px, long_, last):
    """A long stop must be below the last price, a short stop above it."""
    return px >= last if long_ else px <= last
def fmt(x):
    x = dec(x)
    if x == 0: return "0"
    return format(x.normalize(), "f")
def now_ms(): return int(time.time() * 1000)
def iso(ms): return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

NUM = r"(?:\d{1,3}(?:,\d{3})+\.\d+|\d+(?:[.,]\d+)?)"   # "3,742.26" (thousands comma + decimal point) | "2,522" / "2.522"
def to_num(s):
    s = s.strip()
    if "," in s and "." in s: s = s.replace(",", "")
    else: s = s.replace(",", ".")
    return D(s)
def extract_nums(s):
    s = re.sub(NUM + r"\s*%", " ", s)                       # drop percentages
    s = re.sub(r"(?<![\w.])[xх×]\s*\d+|\d+\s*[xх×](?![\w.])", " ", s, flags=re.I)  # leverage tokens
    return [to_num(m) for m in re.findall(NUM, s)]

# ----------------------------------------------------------------------------- split of TPs
def split_tps(total_qty, tp_prices, qty_step, min_qty, min_notional=D(0)):
    """Return list of (tp_price, qty) summing to total_qty. 30/50/20 (3 TPs), 50/50 (2), 100 (1).
    Rounded down to qty_step, remainder goes on TP2. Slices below min qty / min notional merge into TP2."""
    total_qty = dec(total_qty)
    tps = [dec(p) for p in tp_prices][:3]
    n = len(tps)
    if n == 0: raise Refuse("no take-profits")
    ratios = TP_RATIOS[n]
    if n == 1:
        return [(tps[0], total_qty)]
    qs = [floor_step(total_qty * r, qty_step) for r in ratios]
    main = 1  # index of TP2 (or TP2 in the 50/50 case)
    qs[main] = total_qty - sum(q for i, q in enumerate(qs) if i != main)
    def ok(q, p): return q >= min_qty and q * p >= min_notional
    for i in range(n):
        if i != main and qs[i] > 0 and not ok(qs[i], tps[i]):
            qs[main] += qs[i]; qs[i] = D(0)
        elif i != main and qs[i] == 0:
            pass
    out = [(tps[i], qs[i]) for i in range(n) if qs[i] > 0]
    if len(out) == 1 and out[0][0] != tps[main]:
        out = [(tps[main], total_qty)]
    if not out:
        out = [(tps[main], total_qty)]
    assert sum(q for _, q in out) == total_qty, "TP split does not sum to total"
    return out

# ----------------------------------------------------------------------------- parsing
DIR_MAP = {"long": "LONG", "short": "SHORT", "лонг": "LONG", "шорт": "SHORT", "buy": "LONG", "sell": "SHORT"}
KW_STOP = re.compile(r"(стоп|\bstop|\bsl\b|stoploss|stop-loss)", re.I)
KW_TP = re.compile(r"(\btp\s*\d*|\bтп\s*\d*|take|тейк|тэйк|target|цел[иья])", re.I)
KW_ENTRY = re.compile(r"(\bentry|\benter|вход|цена|buy\s*zone|sell\s*zone|\bzone|зона)", re.I)
TP_STRIP = re.compile(r"(?:take[\s-]*profits?|take\w*|тейк\w*|тэйк\w*|target\w*|цел\w+|\btp|\bтп)(?:\s*#?\d{1,2}(?![.,]?\d))?\s*[:\)\.\-=]*", re.I)
EMOJI_STRIP = re.compile(r"[^\w\s.,:;/\-+%$()#=\[\]]", re.U)

def _clean_coin(c):
    c = c.upper().lstrip("#$")
    c = re.sub(r"[/\-_ ]?USDT(\.P)?$", "", c)
    c = re.sub(r"\.P$", "", c)
    return c

def _parse_levels(lines):
    """Generic extraction of entry / tps / stop from lines."""
    entry = stop = None; tps = []; mode = None
    for raw in lines:
        line = EMOJI_STRIP.sub(" ", raw)
        if not line.strip(): mode = None; continue
        if re.search(r"входим\s+на", line, re.I): mode = None; continue
        if KW_STOP.search(line):
            nums = extract_nums(line)
            if nums and stop is None: stop = nums[0]
            mode = None; continue
        if KW_TP.search(line):
            body = TP_STRIP.sub(" ", line)
            nums = extract_nums(body)
            tps.extend(nums)
            mode = "tp" if not nums else None
            continue
        if KW_ENTRY.search(line) and entry is None:
            body = re.sub(r"(?:entry|enter|вход\w*|цена|price|buy\s*zone|sell\s*zone|zone|зона)", " ", line, flags=re.I)
            nums = extract_nums(body)
            if nums:
                entry = nums[:2] if len(nums) >= 2 else nums[:1]
                mode = None
            continue
        if mode == "tp":
            m = re.match(r"^\W*(?:\d{1,2}\s*[\)\.:\-]\s*)?(" + NUM + r")\s*$", line)
            if m: tps.append(to_num(m.group(1))); continue
            mode = None
    return entry, tps, stop

def _validate(sig):
    d = sig["direction"]; e_lo, e_hi = sig["entry_low"], sig["entry_high"]; entry = sig["entry"]; stop = sig["stop"]; tps = sig["tps"]
    long_ = d == "LONG"
    if long_ and not stop < e_lo: raise Refuse("LONG: stop (%s) must be below entry (%s)" % (fmt(stop), fmt(e_lo)))
    if (not long_) and not stop > e_hi: raise Refuse("SHORT: stop (%s) must be above entry (%s)" % (fmt(stop), fmt(e_hi)))
    for t in tps:
        if long_ and not t > e_hi: raise Refuse("LONG: take-profit %s is not above entry %s" % (fmt(t), fmt(e_hi)))
        if (not long_) and not t < e_lo: raise Refuse("SHORT: take-profit %s is not below entry %s" % (fmt(t), fmt(e_lo)))
    srt = sorted(tps, reverse=not long_)
    if srt != tps:
        sig["warnings"].append("take-profits were not in order; sorted nearest-first")
        sig["tps"] = srt
    if len(sig["tps"]) > 3:
        sig["warnings"].append("%d TPs given; only the first 3 are used (30/50/20)" % len(sig["tps"]))

def _finish(sig, entry_nums, tps, stop, leverage, channel, infer_direction=False):
    missing = []
    if not sig.get("coin"): missing.append("coin")
    if not sig.get("direction"): missing.append("direction")
    if not entry_nums: missing.append("entry")
    if not tps: missing.append("take-profits")
    if stop is None: missing.append("stop")
    if missing: raise Refuse("signal is missing required field(s): " + ", ".join(missing))
    e_lo, e_hi = min(entry_nums), max(entry_nums)
    sig.update(entry_low=e_lo, entry_high=e_hi, entry=(e_lo + e_hi) / 2 if e_lo != e_hi else e_lo,
               tps=tps, stop=stop, leverage=leverage)
    if e_lo != e_hi: sig["warnings"].append("entry is a range %s-%s; using the midpoint %s" % (fmt(e_lo), fmt(e_hi), fmt(sig["entry"])))
    if infer_direction:
        # the LONG/SHORT word in the header is unreliable on these channels: the LEVELS decide (stop above entry + all TPs below = SHORT, the reverse = LONG)
        hdr = sig["direction"]
        if stop > e_hi and all(t < e_lo for t in tps): lvl = "SHORT"
        elif stop < e_lo and all(t > e_hi for t in tps): lvl = "LONG"
        else: raise Refuse("inconsistent levels: stop %s and take-profits %s are not on opposite sides of entry %s, so the direction cannot be determined (header says %s)" % (fmt(stop), "/".join(fmt(t) for t in tps), fmt(e_lo) if e_lo == e_hi else "%s-%s" % (fmt(e_lo), fmt(e_hi)), hdr))
        if lvl != hdr:
            sig["warnings"].append("header says %s but the levels (stop %s, TPs %s vs entry %s) are a %s: trading the %s" % (hdr, fmt(stop), "/".join(fmt(t) for t in tps), fmt(sig["entry"]), lvl, lvl))
        sig["header_direction"] = hdr; sig["direction"] = lvl
    _validate(sig)
    return sig

def parse_daniel(text, channel="daniel"):
    sig = {"channel": channel, "warnings": []}
    m = re.search(r"(?:монета|coin)\s*[:：]?\s*[$#]?([A-Za-z0-9]+(?:\s*/\s*USDT)?)\s+(LONG|SHORT|ЛОНГ|ШОРТ)\b", text, re.I)
    if m:
        sig["coin"] = _clean_coin(m.group(1).replace(" ", "")); sig["direction"] = DIR_MAP[m.group(2).lower()]
    else:
        m = re.search(r"[$#]?([A-Za-z0-9]{2,15})(?:\s*/\s*USDT)?\s+(LONG|SHORT|ЛОНГ|ШОРТ)\b", text, re.I)
        if m:
            sig["coin"] = _clean_coin(m.group(1)); sig["direction"] = DIR_MAP[m.group(2).lower()]
            sig["warnings"].append("no 'Монета:' header found; coin taken from '%s'" % m.group(0).strip())
    lev = None
    m = re.search(r"(?:LONG|SHORT|ЛОНГ|ШОРТ)\s*[xх×]\s*(\d{1,3})\b", text, re.I) or re.search(r"(?<![\w.])[xх×]\s*(\d{1,3})\b", text, re.I) or re.search(r"\b(\d{1,3})\s*[xх×](?![\w.])", text, re.I)
    if m: lev = int(m.group(1))
    if lev is None: raise Refuse("signal is missing required field(s): leverage")
    amt = None
    m = re.search(r"входим\s+на\s*[$]?\s*(" + NUM + r")", text, re.I) or re.search(r"(" + NUM + r")\s*(?:\$|usdt|usd)\b", text, re.I)
    if m: amt = to_num(m.group(1))
    if amt is None or amt <= 0: raise Refuse("signal is missing required field(s): entry amount ('Входим на N$')")
    entry, tps, stop = _parse_levels(text.splitlines())
    sig["margin_usd"] = amt
    return _finish(sig, entry, tps, stop, lev, channel, infer_direction=True)

def parse_whale(text):
    sig = {"channel": "whale", "warnings": []}
    coin = None
    m = re.search(r"(?:монета|coin|pair|пара|symbol|тикер)\s*[:：]?\s*[$#]?([A-Za-z0-9]{2,15}(?:\s*[/\-_]\s*USDT)?(?:\.P)?)", text, re.I)
    if m: coin = _clean_coin(m.group(1).replace(" ", ""))
    if not coin:
        m = re.search(r"[$#]?\b([A-Za-z0-9]{2,15})\s*[/\-_ ]?\s*USDT(?:\.P)?\b", text, re.I)
        if m: coin = _clean_coin(m.group(1))
    if not coin:
        m = re.search(r"#([A-Za-z0-9]{2,15})\b", text) or re.search(r"\$(?=[A-Za-z0-9]{2,15}\b)([0-9]*[A-Za-z]{2,}[A-Za-z0-9]*|[A-Z][0-9]{1,4})\b", text)
        if m: coin = _clean_coin(m.group(1))
    if not coin:
        m = re.search(r"^\W*([A-Za-z0-9]{2,12})\s+(?:LONG|SHORT|ЛОНГ|ШОРТ)\b", text, re.I | re.M)
        if m: coin = _clean_coin(m.group(1))
    sig["coin"] = coin
    m = re.search(r"\b(long|short|лонг|шорт)\b", text, re.I) or re.search(r"\b(buy|sell)\b(?!\s*zone)", text, re.I)
    sig["direction"] = DIR_MAP[m.group(1).lower()] if m else None
    lev = None
    m = (re.search(r"(?:leverage|плечо|lev)\s*[:=]?\s*(?:cross|isolated)?\s*[xх×]?\s*(\d{1,3})\b", text, re.I)
         or re.search(r"(?<![\w.])[xх×]\s*(\d{1,3})\b", text, re.I) or re.search(r"\b(\d{1,3})\s*[xх×](?![\w.])", text, re.I))
    if m: lev = int(m.group(1))
    entry, tps, stop = _parse_levels(text.splitlines())
    return _finish(sig, entry, tps, stop, lev, "whale")

def parse_signal(channel, text):
    if channel in FIXED_MARGIN: return parse_daniel(text, channel)
    if channel == "whale": return parse_whale(text)
    raise Refuse("unknown channel %r" % channel)

def sig_json(sig):
    out = {}
    for k, v in sig.items():
        if isinstance(v, Decimal): out[k] = fmt(v)
        elif isinstance(v, list): out[k] = [fmt(x) if isinstance(x, Decimal) else x for x in v]
        else: out[k] = v
    return out

def text_hash(channel, text):
    norm = re.sub(r"\s+", " ", text).strip()
    return hashlib.sha256((channel + "|" + norm).encode("utf-8")).hexdigest()

# ----------------------------------------------------------------------------- API layer
class Api:
    """Thin semantic wrapper over bybit.py (which does the V5 HMAC signing). All calls have a 15s timeout (bybit._req)."""
    def __init__(self):
        if not bybit.KEY or not bybit.SEC:
            raise Refuse("BYBIT_API_KEY / BYBIT_API_SECRET are not set in this shell")
    def raw(self, method, path, params=None, retries=0):
        last = None
        for i in range(retries + 1):
            try:
                r = bybit._req(method, path, params or {})
                if isinstance(r, dict) and r.get("retCode") in (429, 10006) and i < retries:
                    time.sleep(1.5); continue
                return r
            except Exception as e:  # network / timeout; message carries no credentials
                last = {"retCode": -1, "retMsg": "%s: %s" % (type(e).__name__, str(e)[:150])}
                if i < retries: time.sleep(0.7)
        return last
    def get(self, path, params=None):
        r = self.raw("GET", path, params, retries=2)
        if r.get("retCode") != 0:
            raise ApiError("%s -> %s %s" % (path, r.get("retCode"), r.get("retMsg")))
        return r.get("result") or {}
    # reads
    def instrument(self, symbol):
        r = self.raw("GET", "/v5/market/instruments-info", {"category": "linear", "symbol": symbol}, retries=2)
        if r.get("retCode") == 0:
            lst = (r.get("result") or {}).get("list") or []
            return lst[0] if lst else None
        if r.get("retCode") in (10001, 10029, 110025):  # invalid symbol
            return None
        raise ApiError("instruments-info %s -> %s %s" % (symbol, r.get("retCode"), r.get("retMsg")))
    def last_price(self, symbol):
        res = self.get("/v5/market/tickers", {"category": "linear", "symbol": symbol})
        lst = res.get("list") or []
        if not lst: raise ApiError("no ticker for " + symbol)
        return D(lst[0]["lastPrice"])
    def balance(self):
        """account = totalEquity (all coins, incl. non-collateral holdings); usdt = USDT coin equity;
        available = margin actually usable for derivatives (totalAvailableBalance is blank on this account type,
        so it is USDT wallet - position IM - order IM, since only USDT has collateralSwitch on)."""
        res = self.get("/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        acc = (res.get("list") or [{}])[0]
        def f(v): return D(v) if v not in (None, "") else None
        usdt = next((c for c in acc.get("coin", []) if c.get("coin") == "USDT"), None) or {}
        usdt_eq = f(usdt.get("equity")) or D(0)
        used = (f(usdt.get("totalPositionIM")) or D(0)) + (f(usdt.get("totalOrderIM")) or D(0)) + (f(usdt.get("locked")) or D(0))
        avail = f(acc.get("totalAvailableBalance"))
        if avail is None: avail = max(usdt_eq - used, D(0))
        return {"equity": f(acc.get("totalEquity")) or usdt_eq, "usdt_equity": usdt_eq, "available": avail}
    def positions(self, symbol=None):
        p = {"category": "linear", "symbol": symbol} if symbol else {"category": "linear", "settleCoin": "USDT", "limit": "200"}
        return (self.get("/v5/position/list", p).get("list")) or []
    def open_orders(self, symbol=None):
        p = {"category": "linear", "symbol": symbol} if symbol else {"category": "linear", "settleCoin": "USDT", "limit": "50"}
        return (self.get("/v5/order/realtime", p).get("list")) or []
    def order_by_link(self, symbol, link):
        for path in ("/v5/order/realtime", "/v5/order/history"):
            lst = self.get(path, {"category": "linear", "symbol": symbol, "orderLinkId": link}).get("list") or []
            if lst: return lst[0]
        return None
    def closed_pnl(self, symbol, start_ms):
        n = now_ms(); start = max(start_ms, n - 6 * 86400 * 1000)
        return self.get("/v5/position/closed-pnl", {"category": "linear", "symbol": symbol, "startTime": str(start), "endTime": str(n), "limit": "50"}).get("list") or []
    def account_info(self):
        r = self.raw("GET", "/v5/account/info", {}, retries=1)
        return r.get("result") if r.get("retCode") == 0 else None
    # writes (return raw response; callers check retCode)
    def set_leverage(self, symbol, lev):
        return self.raw("POST", "/v5/position/set-leverage", {"category": "linear", "symbol": symbol, "buyLeverage": str(lev), "sellLeverage": str(lev)})
    def create_order(self, params):
        return self.raw("POST", "/v5/order/create", {"category": "linear", **params})
    def cancel_order(self, symbol, link):
        return self.raw("POST", "/v5/order/cancel", {"category": "linear", "symbol": symbol, "orderLinkId": link})
    def trading_stop(self, params):
        return self.raw("POST", "/v5/position/trading-stop", {"category": "linear", "positionIdx": 0, **params})

def ok(r): return isinstance(r, dict) and r.get("retCode") == 0

# ----------------------------------------------------------------------------- ledger
class Ledger:
    def __init__(self, path, lock=False):
        self.path = path; self.lockf = None; self.want_lock = lock
        self.data = {"version": 1, "trades": [], "skipped": []}
    def __enter__(self):
        if self.want_lock:
            try:
                import fcntl
                self.lockf = open(self.path + ".lock", "w"); fcntl.flock(self.lockf, fcntl.LOCK_EX)
            except Exception:
                self.lockf = None
        self.load(); return self
    def __exit__(self, *a):
        if self.lockf:
            try: self.lockf.close()
            except Exception: pass
    def load(self):
        if os.path.exists(self.path):
            with open(self.path) as f: self.data = json.load(f)
            self.data.setdefault("trades", []); self.data.setdefault("skipped", [])
    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f: json.dump(self.data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.path)
    @property
    def trades(self): return self.data["trades"]
    def find_hash(self, h):
        for t in self.trades:
            if t.get("text_hash") == h and t["status"] not in ("failed",): return t
        return None
    def open_risk(self):
        return sum((D(t.get("risk_usd", "0")) for t in self.trades if t["status"] in ACTIVE and not t.get("be_moved")), D(0))
    def whale_ledger_risk(self):
        return sum((D(t.get("risk_usd", "0")) for t in self.trades if t["channel"] == "whale" and t["status"] in ACTIVE and not t.get("be_moved")), D(0))
    def whale_loss_streak(self):
        closed = sorted([t for t in self.trades if t["channel"] == "whale" and t["status"] == "closed" and t.get("pnl") is not None], key=lambda t: t.get("closed_ms", 0))
        n = 0
        for t in reversed(closed):
            if D(t["pnl"]) < 0: n += 1
            else: break
        return n
    def active_symbols(self): return {t["symbol"] for t in self.trades if t["status"] in ACTIVE}

# ----------------------------------------------------------------------------- instrument / symbol resolution
def whale_open_risk(api, ledger):
    """17 Dec 2026 (Ilja): Big Whale's 6% cap counts ONLY open Whale trades (Danny/Daniel wide stops no longer block Whale).
    Live remaining risk per Whale trade from the actual Bybit position: stop at/past entry (BE) -> $0, else qty * |avg - stop|,
    qty = min(live size, tool fill qty) so a manual add on the same symbol is not counted. Not-yet-filled entries and any
    failure to read positions fall back to the ledger risk. Returns (total, details, source)."""
    wt = [t for t in ledger.trades if t["channel"] == "whale" and t["status"] in ACTIVE]
    if not wt: return D(0), [], "none"
    try:
        pos = {p["symbol"]: p for p in api.positions() if int(p.get("positionIdx", 0) or 0) == 0}
    except Exception:
        pos = None
    def ledger_r(t): return D(0) if t.get("be_moved") else D(t.get("risk_usd") or "0")
    total = D(0); det = []; src = "live"
    for t in wt:
        filled = D(t.get("filled_qty") or "0")
        if pos is None or (t["status"] != "open" and filled <= 0):
            r = ledger_r(t); how = "ledger"; src = "live+ledger" if pos is not None else "ledger"
        else:
            p = pos.get(t["symbol"]) or {}
            try:
                size = D(p.get("size") or "0"); avg = D(p.get("avgPrice") or "0")
                sl = D(p.get("stopLoss")) if p.get("stopLoss") not in (None, "", "0") else D(t["stop"])
                if size <= 0 or avg <= 0:
                    r = D(0); how = "live: no position"
                else:
                    q = min(size, filled) if filled > 0 else size
                    long_ = t["side"] == "Buy"
                    if (long_ and sl >= avg) or (not long_ and sl <= avg): r = D(0); how = "live: stop at/past entry"
                    else: r = q * abs(avg - sl); how = "live: %s x |%s - %s|" % (fmt(q), fmt(avg), fmt(sl))
            except Exception:
                r = ledger_r(t); how = "ledger (bad live data)"; src = "live+ledger"
        total += r; det.append({"id": t["id"], "symbol": t["symbol"], "risk_usd": fmt(r.quantize(D("0.01"))), "how": how})
    return total, det, src

def inst_info(raw):
    lot = raw.get("lotSizeFilter") or {}; pf = raw.get("priceFilter") or {}; lf = raw.get("leverageFilter") or {}
    return {"symbol": raw["symbol"], "status": raw.get("status"), "contractType": raw.get("contractType"), "quote": raw.get("quoteCoin"),
            "tick": D(pf["tickSize"]), "qty_step": D(lot["qtyStep"]), "min_qty": D(lot["minOrderQty"]), "max_qty": D(lot.get("maxOrderQty") or "0"),
            "min_notional": D(lot.get("minNotionalValue") or "5"), "max_lev": int(D(lf.get("maxLeverage") or "1")), "min_lev": int(D(lf.get("minLeverage") or "1"))}

def resolve_symbol(api, coin, ref_price):
    """<COIN>USDT, else 1000/10000/... prefixed. Picks the candidate whose price scale matches the signal."""
    coin = coin.upper()
    cands = [(coin + "USDT", 1)]
    if not re.match(r"^\d", coin):
        cands += [("%d%sUSDT" % (m, coin), m) for m in (1000, 10000, 100000, 1000000, 10000000)]
    found = []
    for sym, mult in cands:
        raw = api.instrument(sym)
        if not raw: continue
        info = inst_info(raw)
        if info["status"] != "Trading" or info["contractType"] not in ("LinearPerpetual",) or info["quote"] != "USDT": continue
        found.append((sym, mult, info))
    if not found: raise Refuse("no tradeable USDT linear perpetual found for coin %s (tried %s)" % (coin, ", ".join(c[0] for c in cands)))
    best = None
    for sym, mult, info in found:
        last = api.last_price(sym); ratio = float(ref_price * mult / last)
        if 0.5 < ratio < 2.0:
            score = abs(math.log(ratio))
            if best is None or score < best[0]: best = (score, sym, mult, info, last)
    if not best:
        raise Refuse("signal prices do not match the market for %s (checked: %s)" % (coin, "; ".join("%s last=%s" % (s, fmt(api.last_price(s))) for s, _, _ in found)))
    _, sym, mult, info, last = best
    return {"symbol": sym, "mult": mult, "inst": info, "last": last}

# ----------------------------------------------------------------------------- planning
def build_plan(api, channel, text, ledger, risk_pct=None, ts=None, equity_basis="usdt"):
    ts = ts or now_ms()
    sig = parse_signal(channel, text)
    plan = {"channel": channel, "hash": text_hash(channel, text), "signal": sig_json(sig), "warnings": list(sig["warnings"]), "action": "place", "refusals": []}
    dup = ledger.find_hash(plan["hash"])
    plan["duplicate_of"] = dup["id"] if dup else None
    res = resolve_symbol(api, sig["coin"], sig["entry"])
    inst, mult, last, sym = res["inst"], res["mult"], res["last"], res["symbol"]
    tick, step = inst["tick"], inst["qty_step"]
    if mult != 1: plan["warnings"].append("%s is quoted per %d coins: signal prices multiplied by %d" % (sym, mult, mult))
    entry = round_tick(sig["entry"] * mult, tick); stop = round_tick(sig["stop"] * mult, tick)
    e_lo = round_tick(sig["entry_low"] * mult, tick); e_hi = round_tick(sig["entry_high"] * mult, tick)
    tps = [round_tick(t * mult, tick) for t in sig["tps"]][:3]
    long_ = sig["direction"] == "LONG"
    if (long_ and not stop < entry < tps[0]) or ((not long_) and not tps[0] < entry < stop):
        raise Refuse("levels collapse after rounding to tick %s (entry %s stop %s tp1 %s)" % (fmt(tick), fmt(entry), fmt(stop), fmt(tps[0])))
    for a, b in zip(tps, tps[1:]):
        if a == b: plan["warnings"].append("two take-profits are identical after tick rounding")
    # position mode / conflicts
    pos = api.positions(sym)
    if pos and not any(int(p.get("positionIdx", 0)) == 0 for p in pos):
        raise Refuse("account is in hedge mode for %s (positionIdx 1/2); this tool only supports one-way mode" % sym)
    plan["position_mode"] = "one-way (positionIdx 0)"
    trade_mode = int(pos[0].get("tradeMode", 0)) if pos else 0
    plan["margin_mode"] = "isolated" if trade_mode == 1 else "cross"
    if any(D(p.get("size") or "0") > 0 for p in pos):
        plan["refusals"].append("an open position already exists on %s that this tool did not create; refusing to touch/stack it" % sym)
    if api.open_orders(sym):
        plan["refusals"].append("open orders already exist on %s; refusing to mix with them" % sym)
    if sym in ledger.active_symbols():
        plan["refusals"].append("this tool already has an active trade on %s" % sym)
    bal = api.balance(); avail = bal["available"]
    eq = bal["usdt_equity"] if equity_basis == "usdt" else bal["equity"]
    plan["equity"] = fmt(eq.quantize(D("0.01"))); plan["equity_basis"] = equity_basis
    plan["account_equity"] = fmt(bal["equity"].quantize(D("0.01"))); plan["available"] = fmt(avail.quantize(D("0.01")))
    px = last                      # market entry: size from the actual current price
    dist = abs(px - stop)
    sizing_dist = dist if dist > 0 else inst["tick"]   # price exactly at the stop: skipped below
    stop_frac = dist / px
    floor_lev = max(1, inst["min_lev"])
    posted_lev = None
    if channel in FIXED_MARGIN:
        margin = sig["margin_usd"]; posted_lev = min(sig["leverage"], inst["max_lev"]); posted_lev = max(posted_lev, inst["min_lev"])
        if posted_lev != sig["leverage"]: plan["warnings"].append("leverage capped from x%d to symbol max x%d" % (sig["leverage"], inst["max_lev"]))
        lev = posted_lev
        notional = margin * posted_lev; qty = floor_step(notional / px, step)   # notional = posted margin x posted leverage, kept even if leverage is lowered
        sizing = {"mode": "fixed margin", "margin_usd": fmt(margin), "posted_leverage": posted_lev, "leverage": lev}
    else:
        pct = D(str(risk_pct)) / 100 if risk_pct is not None else (WHALE_RISK_PCT_AFTER_LOSSES if ledger.whale_loss_streak() >= LOSS_STREAK_N else WHALE_RISK_PCT)
        risk_usd = eq * pct
        qty = floor_step(risk_usd / sizing_dist, step); notional = qty * px
        if avail is None or avail <= 0: raise Refuse("no available balance")
        lev = max(1, int(math.ceil(notional / (WHALE_MARGIN_FRAC * avail)))) if notional > 0 else 1
        lev = min(max(lev, inst["min_lev"]), inst["max_lev"])
        sizing = {"mode": "risk-based", "risk_pct": fmt(pct * 100), "target_risk_usd": fmt(risk_usd.quantize(D("0.01"))), "loss_streak": ledger.whale_loss_streak(), "leverage": lev}
    # liquidation safety: keep qty, lower leverage (more margin) until the stop sits within 80% of the estimated liquidation distance
    lev_before = lev
    if not stop_safe_at(lev, stop_frac):
        safe = max_safe_leverage(stop_frac, lev, floor_lev)
        if safe is None:
            plan["refusals"].append("stop %s is %.2f%% away from the market price %s: even at x%d the stop would be beyond 80%% of the approximate liquidation distance (~%.2f%%), so no leverage keeps liquidation behind the stop" % (fmt(stop), float(stop_frac * 100), fmt(px), floor_lev, float(liq_distance(floor_lev) * LIQ_SAFETY * 100)))
        else:
            lev = safe
            m_after = (qty * px) / lev
            plan["warnings"].append("leverage lowered x%d\u2192x%d so the stop (%.2f%% away) triggers before liquidation (est. ~%.2f%% at x%d, limit 80%% of that); qty unchanged, margin $%s" % (
                lev_before, lev, float(stop_frac * 100), float(liq_distance(lev) * 100), lev, fmt(m_after.quantize(D("0.01")))))
            sizing["leverage_lowered_from"] = lev_before
    sizing["leverage"] = lev
    notional = qty * px; margin_needed = notional / lev; risk_actual = qty * dist
    sizing.update(qty=fmt(qty), notional=fmt(notional.quantize(D("0.01"))), margin_needed=fmt(margin_needed.quantize(D("0.01"))), risk_usd=fmt(risk_actual.quantize(D("0.01"))))
    plan["sizing"] = sizing
    # hard checks
    if qty < inst["min_qty"]: plan["refusals"].append("qty %s below minOrderQty %s" % (fmt(qty), fmt(inst["min_qty"])))
    if notional < inst["min_notional"]: plan["refusals"].append("notional %s below minNotionalValue %s" % (fmt(notional.quantize(D("0.01"))), fmt(inst["min_notional"])))
    if inst["max_qty"] and qty > inst["max_qty"]: plan["refusals"].append("qty %s above maxOrderQty %s" % (fmt(qty), fmt(inst["max_qty"])))
    if avail is not None and margin_needed > avail: plan["refusals"].append("margin needed %s exceeds available balance %s" % (fmt(margin_needed.quantize(D("0.01"))), fmt(avail.quantize(D("0.01")))))
    if channel == "whale" and margin_needed > WHALE_MARGIN_FRAC * avail * D("1.0001"):
        plan["warnings"].append("leverage x%d: margin $%s exceeds 20%% of available balance" % (lev, fmt(margin_needed.quantize(D("0.01")))))
    liq = liq_distance(lev)
    risk_cap = eq * MAX_OPEN_RISK_PCT
    if channel == "whale":
        cur, rdet, rsrc = whale_open_risk(api, ledger)
    else:
        cur, rdet, rsrc = ledger.open_risk(), [], "ledger (all channels)"
    plan["open_risk"] = {"current_usd": fmt(cur.quantize(D("0.01"))), "after_usd": fmt((cur + risk_actual).quantize(D("0.01"))), "cap_usd": fmt(risk_cap.quantize(D("0.01"))),
                         "scope": "whale only" if channel == "whale" else "all tool trades", "source": rsrc, "trades": rdet}
    if channel == "whale" and cur + risk_actual > risk_cap + D("0.0001"):
        plan["refusals"].append("open Whale risk would be $%s > 6%% cap $%s" % (fmt((cur + risk_actual).quantize(D("0.01"))), fmt(risk_cap.quantize(D("0.01")))))
    if channel in FIXED_MARGIN and cur + risk_actual > risk_cap:
        plan["warnings"].append("total open tool risk would exceed 6% of equity (not enforced for daniel/danny)")
    # skip logic (rules of 14 Dec 11:01): reference entry = range edge nearest to price (price inside range = at entry)
    plan["last"] = fmt(last)
    if e_lo != e_hi:
        if last < e_lo: ref = e_lo; ref_note = "price below the range, reference = lower edge %s" % fmt(e_lo)
        elif last > e_hi: ref = e_hi; ref_note = "price above the range, reference = upper edge %s" % fmt(e_hi)
        else: ref = last; ref_note = "price inside the entry range %s-%s: at entry" % (fmt(e_lo), fmt(e_hi))
    else:
        ref = entry; ref_note = "single entry %s" % fmt(entry)
    plan["reference_entry"] = fmt(ref); plan["reference_note"] = ref_note
    skip = None; progress = None
    if long_:
        if last <= stop: skip = "stop already crossed (last %s <= stop %s)" % (fmt(last), fmt(stop))
        elif last >= tps[0]: skip = "TP1 already hit/passed (last %s >= TP1 %s)" % (fmt(last), fmt(tps[0]))
        elif last > ref:
            progress = (last - ref) / (tps[0] - ref)
    else:
        if last >= stop: skip = "stop already crossed (last %s >= stop %s)" % (fmt(last), fmt(stop))
        elif last <= tps[0]: skip = "TP1 already hit/passed (last %s <= TP1 %s)" % (fmt(last), fmt(tps[0]))
        elif last < ref:
            progress = (ref - last) / (ref - tps[0])
    if progress is not None:
        plan["progress_to_tp1_pct"] = fmt((progress * 100).quantize(D("0.1")))
        if progress > D("0.5"):
            skip = "price %s has already covered %.1f%% of the distance from reference entry %s to TP1 %s (limit 50%%)" % (fmt(last), float(progress * 100), fmt(ref), fmt(tps[0]))
    if skip:
        plan["action"] = "skip"; plan["skip_reason"] = skip
        plan["refusals"] = [r for r in plan["refusals"] if "liquidation" not in r]   # nothing will be placed anyway
    elif progress is None:
        plan["warnings"].append("price %s is at/on the better side of reference entry %s: taking it at market" % (fmt(last), fmt(ref)))
    # orders
    side = "Buy" if long_ else "Sell"; close = "Sell" if long_ else "Buy"; link = PREFIX[channel] + "<id>"
    plan["orders"] = {
        "set_leverage": {"symbol": sym, "buyLeverage": str(lev), "sellLeverage": str(lev)},
        "entry": {"symbol": sym, "side": side, "orderType": "Market", "qty": fmt(qty), "positionIdx": 0,
                  "stopLoss": fmt(stop), "slTriggerBy": "LastPrice", "slOrderType": "Market", "tpslMode": "Full", "orderLinkId": link},
    }
    if qty >= inst["min_qty"]:
        split = split_tps(qty, tps, step, inst["min_qty"], inst["min_notional"])
        plan["orders"]["take_profits_after_fill"] = [{"symbol": sym, "side": close, "orderType": "Limit", "qty": fmt(q), "price": fmt(p), "timeInForce": "GTC", "reduceOnly": True, "positionIdx": 0, "orderLinkId": "%s-tp%d" % (link, i + 1)} for i, (p, q) in enumerate(split)]
    _be_px = fee_breakeven(px, long_, inst["tick"])
    plan["orders"]["after_TP1_fills"] = {"endpoint": "/v5/position/trading-stop", "stopLoss": "fee-inclusive break-even = actual average fill %s fees %.2f%% %s slippage buffer max(1 tick, %.2f%%), rounded %s to the tick (approx. %s now if filled at %s); falls back to the bare avg fill if that is on the wrong side of the last price, and keeps the current stop if even that is invalid" % ("+" if long_ else "-", float(BE_FEES * 100), "+" if long_ else "-", float(BE_BUFFER_PCT * 100), "up" if long_ else "down", fmt(_be_px), fmt(px)), "slTriggerBy": "LastPrice", "tpslMode": "Full", "positionIdx": 0}
    plan["_ctx"] = {"symbol": sym, "mult": mult, "inst": inst, "entry": entry, "ref": ref, "stop": stop, "tps": tps, "qty": qty, "lev": lev, "side": side, "risk": risk_actual, "last": last}
    return plan

def print_plan(plan):
    s = plan["signal"]; z = plan["sizing"]; c = plan["_ctx"]
    P = print
    P("SIGNAL  %s  %s %s  lev=%s  entry=%s  stop=%s  TPs=%s" % (plan["channel"], s["coin"], s["direction"], s.get("leverage"), s["entry"], s["stop"], " ".join(s["tps"])))
    P("SYMBOL  %s%s  last=%s  tick=%s step=%s minQty=%s minNotional=%s maxLev=%s" % (c["symbol"], "" if c["mult"] == 1 else " (x%d scale)" % c["mult"], plan["last"], fmt(c["inst"]["tick"]), fmt(c["inst"]["qty_step"]), fmt(c["inst"]["min_qty"]), fmt(c["inst"]["min_notional"]), c["inst"]["max_lev"]))
    P("SIZING  %s: qty=%s notional=$%s leverage=x%s margin=$%s risk-to-stop=$%s (%s equity $%s [account total $%s], available margin $%s)" % (z["mode"], z["qty"], z["notional"], z["leverage"], z["margin_needed"], z["risk_usd"], plan["equity_basis"].upper(), plan["equity"], plan["account_equity"], plan["available"]))
    P("ENTRY   market at signal time; reference entry %s (%s)%s" % (plan["reference_entry"], plan["reference_note"], (" ; progress to TP1 %s%%" % plan["progress_to_tp1_pct"]) if "progress_to_tp1_pct" in plan else ""))
    P("MODE    %s, %s margin   open risk: now $%s -> $%s (cap $%s)" % (plan["position_mode"], plan["margin_mode"], plan["open_risk"]["current_usd"], plan["open_risk"]["after_usd"], plan["open_risk"]["cap_usd"]))
    for w in plan["warnings"]: P("WARNING " + w)
    for r in plan["refusals"]: P("REFUSE  " + r)
    if plan["duplicate_of"]: P("REFUSE  duplicate: this exact signal text was already executed (%s)" % plan["duplicate_of"])
    if plan["refusals"] or plan["duplicate_of"]: P("DECISION REFUSED -> execute would not place anything")
    elif plan["action"] == "skip": P("DECISION SKIP -> " + plan["skip_reason"] + " (no orders would be placed)")
    else: P("DECISION PLACE -> execute would place the orders below")
    o = plan["orders"]
    P("  1) set leverage   " + json.dumps(o["set_leverage"]))
    P("  2) entry (MARKET) " + json.dumps(o["entry"]))
    for i, t in enumerate(o.get("take_profits_after_fill", [])): P("  3.%d) TP after fill %s" % (i + 1, json.dumps(t)))
    P("  4) after TP1 fill " + json.dumps(o["after_TP1_fills"]))

def plan_public(plan):
    p = {k: v for k, v in plan.items() if k != "_ctx"}
    p["ok"] = not plan["refusals"] and not plan["duplicate_of"]
    return p

# ----------------------------------------------------------------------------- TP placement / manage
def place_tps(api, t, inst, filled_qty, dry, acts):
    long_ = t["side"] == "Buy"; close = "Sell" if long_ else "Buy"
    split = split_tps(dec(filled_qty), [D(x) for x in t["tps"]], inst["qty_step"], inst["min_qty"], inst["min_notional"])
    t["tp_orders"] = []; all_ok = True
    for i, (p, q) in enumerate(split):
        link = "%s-tp%d" % (t["link"], i + 1)
        params = {"symbol": t["symbol"], "side": close, "orderType": "Limit", "qty": fmt(q), "price": fmt(p), "timeInForce": "GTC", "reduceOnly": True, "positionIdx": 0, "orderLinkId": link}
        if dry:
            acts.append("WOULD place TP%d %s %s @ %s (%s)" % (i + 1, close, fmt(q), fmt(p), link)); t["tp_orders"].append({"link": link, "qty": fmt(q), "price": fmt(p)}); continue
        r = api.create_order(params)
        if ok(r) or r.get("retCode") == 110072:  # created, or duplicate orderLinkId (already there)
            acts.append("placed TP%d %s %s @ %s" % (i + 1, close, fmt(q), fmt(p))); t["tp_orders"].append({"link": link, "qty": fmt(q), "price": fmt(p)})
        else:
            acts.append("FAILED TP%d %s: %s %s" % (i + 1, link, r.get("retCode"), r.get("retMsg"))); all_ok = False
    t["tps_placed"] = all_ok
    return all_ok

def _cancel(api, t, link, dry, acts, why):
    assert link.startswith("tg-"), "refusing to cancel a non-tool order"
    if dry: acts.append("WOULD cancel %s (%s)" % (link, why)); return True
    r = api.cancel_order(t["symbol"], link)
    good = ok(r) or r.get("retCode") in (110001, 110008)  # not exists / already closed
    acts.append(("cancelled %s (%s)" if good else "FAILED to cancel %s (%s)") % (link, why)); return good

def manage_trade(api, t, dry, ts, acts):
    sym = t["symbol"]; long_ = t["side"] == "Buy"; age = ts - t["created_ms"]
    raw_inst = api.instrument(sym)
    if not raw_inst: acts.append("%s: instrument not found" % t["id"]); return
    inst = inst_info(raw_inst)
    if t["status"] == "placing":
        o = api.order_by_link(sym, t["link"])
        if o: t["status"] = "pending_entry"; acts.append("%s: found 'placing' entry order on exchange -> pending_entry" % t["id"])
        elif age > 120000: t["status"] = "failed"; t["note"] = "entry order never reached the exchange"; acts.append("%s: entry order not on exchange after 2 min -> failed" % t["id"]); return
        else: return
    if t["status"] == "pending_entry":
        o = api.order_by_link(sym, t["link"])
        if not o: acts.append("%s: entry order %s not found on exchange (leaving as is)" % (t["id"], t["link"])); return
        st = o.get("orderStatus"); cum = D(o.get("cumExecQty") or "0")
        if st == "Filled":
            t.update(status="open", filled_qty=fmt(cum), avg_entry=o.get("avgPrice") or t["entry"], filled_ms=ts); acts.append("%s: entry filled %s @ %s" % (t["id"], fmt(cum), o.get("avgPrice")))
        elif st in ("New", "PartiallyFilled", "Untriggered"):
            last = api.last_price(sym); tp1 = D(t["tps"][0])
            why = None
            if (long_ and last >= tp1) or ((not long_) and last <= tp1): why = "price %s crossed TP1 %s without a full fill" % (fmt(last), fmt(tp1))
            elif age > ENTRY_MAX_AGE_MS: why = "entry unfilled after 24h"
            if why:
                if _cancel(api, t, t["link"], dry, acts, why):
                    o2 = o if dry else (api.order_by_link(sym, t["link"]) or o)
                    cum = D(o2.get("cumExecQty") or "0")
                    if cum > 0: t.update(status="open", filled_qty=fmt(cum), avg_entry=o2.get("avgPrice") or t["entry"], filled_ms=ts); acts.append("%s: partially filled %s before cancel; managing that amount" % (t["id"], fmt(cum)))
                    else: t.update(status="cancelled", closed_ms=ts, note=why)
                return
            acts.append("%s: entry still %s (cum %s, age %.1fh)" % (t["id"], st, fmt(cum), age / 3600000)); return
        else:  # Cancelled / Rejected / Deactivated
            if cum > 0: t.update(status="open", filled_qty=fmt(cum), avg_entry=o.get("avgPrice") or t["entry"], filled_ms=ts)
            else: t.update(status="cancelled", closed_ms=ts, note="entry order %s" % st); acts.append("%s: entry order %s -> cancelled" % (t["id"], st)); return
    if t["status"] == "open":
        pos = [p for p in api.positions(sym) if int(p.get("positionIdx", 0)) == 0]
        size = D(pos[0].get("size") or "0") if pos else D(0)
        if size == 0:
            t["status"] = "closing"; t["zero_ms"] = ts; acts.append("%s: position on %s is flat -> closing" % (t["id"], sym))
        else:
            if not t.get("tps_placed"):
                place_tps(api, t, inst, t["filled_qty"], dry, acts)
            _tps = t.get("tp_orders") or []
            # Daniel/Danny (16 Dec 2026, Ilja): keep the original stop until TP2 fills, then stop -> bare entry; Whale: after TP1 -> fee BE
            _idx = 1 if (t.get("channel") in BARE_BE_CHANNELS and len(_tps) > 1) else 0
            tp1 = _tps[_idx] if _tps else None
            if tp1 and not t.get("be_moved"):
                o = api.order_by_link(sym, tp1["link"])
                if o and o.get("orderStatus") == "Filled":
                    avg = D(pos[0].get("avgPrice") or t["avg_entry"]); tick = inst["tick"]
                    be = fee_breakeven(avg, long_, tick); bare = round_tick(avg, tick); last = api.last_price(sym)
                    kind = "fee-inclusive break-even"
                    if t.get("channel") in BARE_BE_CHANNELS: be = bare; kind = "bare entry"
                    if be_on_wrong_side(be, long_, last):
                        if be_on_wrong_side(bare, long_, last):
                            acts.append("%s: TP1 filled, but fee break-even %s and bare entry %s are both on the wrong side of last price %s -> keeping current stop %s (will retry)" % (t["id"], fmt(be), fmt(bare), fmt(last), pos[0].get("stopLoss") or t["stop"]))
                            return
                        acts.append("%s: fee break-even %s is on the wrong side of last price %s -> falling back to bare entry %s" % (t["id"], fmt(be), fmt(last), fmt(bare)))
                        be = bare; kind = "bare entry (fee break-even invalid)"
                    params = {"symbol": sym, "stopLoss": fmt(be), "slTriggerBy": "LastPrice", "tpslMode": "Full", "slOrderType": "Market"}
                    if dry: acts.append("WOULD move stop to %s %s (TP1 filled, avg fill %s, last %s)" % (kind, fmt(be), fmt(avg), fmt(last))); t["be_moved"] = True; t["risk_usd"] = "0"
                    else:
                        r = api.trading_stop(params)
                        if ok(r) or r.get("retCode") == 34040:
                            t["be_moved"] = True; t["be_ms"] = ts; t["risk_usd"] = "0"; t["be_price"] = fmt(be); acts.append("%s: TP1 filled -> stop moved to %s %s (avg fill %s)" % (t["id"], kind, fmt(be), fmt(avg)))
                        else: acts.append("%s: FAILED to move stop to %s %s: %s %s (will retry)" % (t["id"], kind, fmt(be), r.get("retCode"), r.get("retMsg")))
            return
    if t["status"] == "closing":
        recs = [r for r in api.closed_pnl(sym, t["created_ms"]) if int(r.get("createdTime") or 0) >= t["created_ms"] - 1000]
        if recs:
            pnl = sum((D(r["closedPnl"]) for r in recs), D(0))
            t.update(status="closed", pnl=fmt(pnl), closed_ms=ts, exit_avg=recs[0].get("avgExitPrice"), risk_usd="0")
            acts.append("%s: CLOSED, realised P&L %s USDT" % (t["id"], fmt(pnl)))
        elif ts - t.get("zero_ms", ts) > 15 * 60 * 1000:
            t.update(status="closed", pnl=None, closed_ms=ts, risk_usd="0", note="no closed-pnl record found"); acts.append("%s: closed, P&L unknown" % t["id"])
        else: acts.append("%s: flat, waiting for closed-pnl record" % t["id"]); return
        for tp in t.get("tp_orders") or []:
            o = api.order_by_link(sym, tp["link"])
            if o and o.get("orderStatus") in ("New", "PartiallyFilled", "Untriggered"): _cancel(api, t, tp["link"], dry, acts, "position closed")

def run_manage(api, ledger, dry, ts=None):
    ts = ts or now_ms(); acts = []
    trades = copy.deepcopy(ledger.trades) if dry else ledger.trades
    n = 0
    for t in trades:
        if t["status"] not in ACTIVE: continue
        n += 1; a = []
        try: manage_trade(api, t, dry, ts, a)
        except (ApiError, Refuse) as e: a.append("%s: ERROR %s" % (t["id"], e))
        acts.extend(a)
        if not dry: ledger.save()
    if dry: ledger._dry_view = trades
    return n, acts

# ----------------------------------------------------------------------------- execute
def run_execute(api, channel, text, ledger, risk_pct=None, equity_basis="usdt"):
    plan = build_plan(api, channel, text, ledger, risk_pct, equity_basis=equity_basis)
    print_plan(plan)
    pub = plan_public(plan); c = plan["_ctx"]
    if plan["duplicate_of"]:
        pub["result"] = "refused_duplicate"; return pub, 1
    if plan["refusals"]:
        pub["result"] = "refused"; return pub, 1
    ts = now_ms()
    if plan["action"] == "skip":
        ledger.data["skipped"].append({"ts": iso(ts), "channel": channel, "symbol": c["symbol"], "reason": plan["skip_reason"], "hash": plan["hash"]}); ledger.save()
        pub["result"] = "skipped"; print("RESULT  skipped, nothing placed"); return pub, 0
    tid = uuid.uuid4().hex[:8]; link = PREFIX[channel] + tid
    t = {"id": tid, "link": link, "channel": channel, "text_hash": plan["hash"], "signal_text": text, "symbol": c["symbol"], "side": c["side"], "qty": fmt(c["qty"]),
         "entry": fmt(c["ref"]), "planned_price": fmt(c["last"]), "stop": fmt(c["stop"]), "tps": [fmt(x) for x in c["tps"]], "leverage": c["lev"], "risk_usd": fmt(c["risk"].quantize(D("0.01"))),
         "status": "placing", "created_ms": ts, "created": iso(ts), "tps_placed": False, "be_moved": False, "entry_type": "Market"}
    ledger.trades.append(t); ledger.save()
    sym = c["symbol"]; long_ = c["side"] == "Buy"
    pos = api.positions(sym); cur_lev = pos[0].get("leverage") if pos else None
    if cur_lev is None or D(str(cur_lev)) != c["lev"]:
        r = api.set_leverage(sym, c["lev"])
        if not (ok(r) or r.get("retCode") == 110043):
            t.update(status="failed", note="set-leverage failed: %s %s" % (r.get("retCode"), r.get("retMsg"))); ledger.save()
            pub["result"] = "failed"; print("FAILED  " + t["note"]); return pub, 1
    params = dict(plan["orders"]["entry"]); params["orderLinkId"] = link
    r = api.create_order(params)
    if not ok(r):
        o = None
        if r.get("retCode") in (-1, 10002, 10016, 10006):  # unknown outcome: ask the exchange by orderLinkId
            time.sleep(1); o = api.order_by_link(sym, link)
        if not o:
            t.update(status="failed", note="create-order failed: %s %s" % (r.get("retCode"), r.get("retMsg"))); ledger.save()
            pub["result"] = "failed"; print("FAILED  " + t["note"]); return pub, 1
    t.update(status="pending_entry", order_id=((r.get("result") or {}).get("orderId"))); ledger.save()
    print("PLACED  MARKET entry %s %s %s with SL %s (%s)" % (c["side"], fmt(c["qty"]), sym, fmt(c["stop"]), link))
    # wait for the fill (market orders fill within a second or two)
    o = None
    for _ in range(10):
        time.sleep(0.7)
        o = api.order_by_link(sym, link)
        if o and o.get("orderStatus") in ("Filled", "Cancelled", "Rejected", "Deactivated", "PartiallyFilledCanceled"): break
    cum = D((o or {}).get("cumExecQty") or "0")
    st = (o or {}).get("orderStatus")
    if cum <= 0:
        if st in ("Cancelled", "Rejected", "Deactivated"):
            t.update(status="cancelled", closed_ms=now_ms(), note="market entry %s" % st); ledger.save()
            pub["result"] = "failed"; print("FAILED  market entry %s" % st); return pub, 1
        pub["result"] = "placed_unconfirmed"; print("WARN    fill not confirmed yet; manage will pick it up"); pub["trade"] = {k: t[k] for k in ("id", "link", "status", "symbol", "qty", "entry", "stop", "tps")}
        return pub, 0
    avg = D(o.get("avgPrice") or "0") or c["last"]
    t.update(status="open", filled_qty=fmt(cum), avg_entry=fmt(avg), filled_ms=now_ms()); ledger.save()
    print("FILLED  %s @ %s (avg)" % (fmt(cum), fmt(avg)))
    acts = []
    # stop: verify it is on the position, otherwise set it now (Market, LastPrice)
    p0 = None
    for _ in range(4):
        ps = [p for p in api.positions(sym) if int(p.get("positionIdx", 0)) == 0]
        p0 = ps[0] if ps else None
        if p0 and D(p0.get("size") or "0") > 0: break
        time.sleep(0.7)
    sl_now = D((p0 or {}).get("stopLoss") or "0")
    if sl_now == 0:
        rr = api.trading_stop({"symbol": sym, "stopLoss": fmt(c["stop"]), "slTriggerBy": "LastPrice", "tpslMode": "Full", "slOrderType": "Market"})
        if ok(rr) or rr.get("retCode") == 34040: print("STOP    set via trading-stop at %s" % fmt(c["stop"])); t["stop_set"] = True
        else:
            print("CRITICAL stop could NOT be set: %s %s" % (rr.get("retCode"), rr.get("retMsg"))); t["stop_set"] = False
            acts.append("stop not set")
    else:
        print("STOP    attached at %s" % fmt(sl_now)); t["stop_set"] = True
    # emergency: if the fill is already beyond the stop, the stop is useless -> close at market (reduce-only)
    if (long_ and avg <= c["stop"]) or ((not long_) and avg >= c["stop"]):
        print("CRITICAL fill %s is beyond the stop %s" % (fmt(avg), fmt(c["stop"])))
    # recompute risk from the actual fill
    t["risk_usd"] = fmt((cum * abs(avg - c["stop"])).quantize(D("0.01")))
    # take-profits right away, sized from the actual filled qty
    raw_inst = api.instrument(sym); inst = inst_info(raw_inst)
    place_tps(api, t, inst, cum, False, acts)
    for x in acts: print("TP      " + x)
    ledger.save()
    pub["result"] = "placed"; pub["trade"] = {k: t.get(k) for k in ("id", "link", "status", "symbol", "qty", "filled_qty", "avg_entry", "stop", "tps", "stop_set", "tps_placed")}
    if not t.get("stop_set"): pub["warning"] = "stop-loss not confirmed on the position"
    if not t.get("tps_placed"): pub["warning"] = (pub.get("warning", "") + " take-profits not fully placed; manage will retry").strip()
    return pub, 0

# ----------------------------------------------------------------------------- status
def run_status(api, ledger, equity_basis="usdt"):
    ts = now_ms(); out = {}
    bal = api.balance(); allpos = api.positions()
    tool_syms = ledger.active_symbols()
    foreign = [p for p in allpos if D(p.get("size") or "0") > 0 and p["symbol"] not in tool_syms]
    mine = [p for p in allpos if D(p.get("size") or "0") > 0 and p["symbol"] in tool_syms]
    orders = [o for o in api.open_orders() if str(o.get("orderLinkId", "")).startswith("tg-")]
    foreign_orders = len([o for o in api.open_orders() if not str(o.get("orderLinkId", "")).startswith("tg-")])
    eqb = bal["usdt_equity"] if equity_basis == "usdt" else bal["equity"]
    print("ACCOUNT USDT equity=$%s, account total=$%s, available margin=$%s" % (fmt(bal["usdt_equity"].quantize(D("0.01"))), fmt(bal["equity"].quantize(D("0.01"))), fmt(bal["available"].quantize(D("0.01")))))
    by = {}
    for t in ledger.trades: by[t["status"]] = by.get(t["status"], 0) + 1
    print("LEDGER  %d trades %s, %d skipped signals" % (len(ledger.trades), json.dumps(by), len(ledger.data["skipped"])))
    try: _wr = whale_open_risk(api, ledger)[0]
    except Exception: _wr = ledger.whale_ledger_risk()
    print("RISK    open Whale risk (live) $%s of Whale cap $%s (6%%); all-channel ledger risk $%s" % (fmt(_wr.quantize(D("0.01"))), fmt((eqb * MAX_OPEN_RISK_PCT).quantize(D("0.01"))), fmt(ledger.open_risk().quantize(D("0.01")))))
    print("RISK    open tool risk $%s of cap $%s (6%%); whale loss streak %d -> whale risk %s%%" % (fmt(ledger.open_risk().quantize(D("0.01"))), fmt((eqb * MAX_OPEN_RISK_PCT).quantize(D("0.01"))), ledger.whale_loss_streak(), "2" if ledger.whale_loss_streak() >= LOSS_STREAK_N else "3"))
    for t in ledger.trades:
        if t["status"] in ACTIVE:
            print("ACTIVE  %s %s %s %s qty=%s entry=%s sl=%s status=%s be_moved=%s" % (t["id"], t["channel"], t["symbol"], t["side"], t["qty"], t["entry"], t["stop"], t["status"], t.get("be_moved")))
    print("EXCHANGE tool-tagged open positions: %d, tool-tagged open orders: %d" % (len(mine), len(orders)))
    print("IGNORED not created by this tool: %d position(s) %s, %d open order(s)" % (len(foreign), [p["symbol"] for p in foreign], foreign_orders))
    out = {"usdt_equity": fmt(bal["usdt_equity"]), "account_equity": fmt(bal["equity"]), "available": fmt(bal["available"]), "ledger_counts": by, "active": [t["id"] for t in ledger.trades if t["status"] in ACTIVE],
           "ignored_positions": [p["symbol"] for p in foreign], "tool_positions": [p["symbol"] for p in mine], "tool_orders": len(orders)}
    return out

# ----------------------------------------------------------------------------- CLI
def emit(obj): print(json.dumps(obj, ensure_ascii=False, default=str))

def get_text(a):
    if a.text_file: return open(a.text_file, encoding="utf-8").read()
    if a.text == "-": return sys.stdin.read()
    if a.text is None: raise Refuse("--text is required")
    return a.text

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ledger", default=DEFAULT_LEDGER)
    sp = ap.add_subparsers(dest="cmd", required=True)
    for name in ("parse", "plan", "execute"):
        s = sp.add_parser(name); s.add_argument("--channel", required=True, choices=["daniel", "whale", "danny"]); s.add_argument("--text"); s.add_argument("--text-file")
        s.add_argument("--risk-pct", type=float, help="whale only: override risk %% of equity (e.g. 2)")
        s.add_argument("--equity-basis", choices=["usdt", "account"], default="usdt", help="equity the whale risk %% and the 6%% cap are taken from: USDT coin equity (default) or total account equity incl. non-collateral coins")
        if name == "parse": s.add_argument("--resolve", action="store_true", help="also look up the Bybit symbol")
    for name in ("manage", "status"):
        s = sp.add_parser(name); s.add_argument("--dry-run", action="store_true", help="read-only: no orders/ledger writes")
        s.add_argument("--equity-basis", choices=["usdt", "account"], default="usdt")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "parse":
            sig = parse_signal(a.channel, get_text(a)); j = sig_json(sig)
            print("PARSED  %s %s %s lev=%s entry=%s stop=%s TPs=%s%s" % (a.channel, sig["coin"], sig["direction"], sig.get("leverage"), j["entry"], j["stop"], " ".join(j["tps"]), " margin=$" + j["margin_usd"] if "margin_usd" in j else ""))
            for w in sig["warnings"]: print("WARNING " + w)
            if a.resolve:
                api = Api(); r = resolve_symbol(api, sig["coin"], sig["entry"]); j["symbol"] = r["symbol"]; j["price_multiplier"] = r["mult"]; print("SYMBOL  %s (multiplier %d, last %s)" % (r["symbol"], r["mult"], fmt(r["last"])))
            emit({"ok": True, "signal": j}); return 0
        if a.cmd == "plan":
            api = Api()
            with Ledger(a.ledger) as L: plan = build_plan(api, a.channel, get_text(a), L, a.risk_pct, equity_basis=a.equity_basis)
            print_plan(plan); emit(plan_public(plan)); return 0
        if a.cmd == "execute":
            api = Api()
            with Ledger(a.ledger, lock=True) as L: pub, rc = run_execute(api, a.channel, get_text(a), L, a.risk_pct, a.equity_basis)
            emit(pub); return rc
        if a.cmd == "manage":
            api = Api()
            with Ledger(a.ledger, lock=not a.dry_run) as L:
                n, acts = run_manage(api, L, a.dry_run)
            print("MANAGE  %s%d active trade(s) examined" % ("[DRY-RUN, nothing written] " if a.dry_run else "", n))
            for x in acts: print("  - " + x)
            emit({"ok": True, "dry_run": a.dry_run, "active": n, "actions": acts}); return 0
        if a.cmd == "status":
            api = Api()
            with Ledger(a.ledger) as L: out = run_status(api, L, a.equity_basis)
            out["ok"] = True; emit(out); return 0
    except Refuse as e:
        print("ERROR   " + str(e)); emit({"ok": False, "error": str(e)}); return 1
    except ApiError as e:
        print("ERROR   exchange/API: " + str(e)); emit({"ok": False, "error": "api: " + str(e)}); return 1

if __name__ == "__main__":
    sys.exit(main())
