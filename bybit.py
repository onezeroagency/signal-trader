#!/usr/bin/env python3
"""Minimal Bybit V5 client. Reads BYBIT_API_KEY / BYBIT_API_SECRET from env. Never prints them."""
import os, sys, time, hmac, hashlib, json, urllib.request, urllib.parse
BASE = os.environ.get("BYBIT_BASE", "https://api.bybit.com")
KEY = os.environ.get("BYBIT_API_KEY", ""); SEC = os.environ.get("BYBIT_API_SECRET", "")
RW = "5000"
def _req(method, path, params=None):
    params = params or {}
    ts = str(int(time.time() * 1000))
    if method == "GET":
        payload = urllib.parse.urlencode(sorted(params.items())); url = BASE + path + ("?" + payload if payload else ""); body = None
    else:
        payload = json.dumps(params, separators=(",", ":")); url = BASE + path; body = payload.encode()
    sign = hmac.new(SEC.encode(), (ts + KEY + RW + payload).encode(), hashlib.sha256).hexdigest()
    h = {"X-BAPI-API-KEY": KEY, "X-BAPI-SIGN": sign, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": RW, "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    r = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp: return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return {"retCode": e.code, "retMsg": e.read().decode()[:300]}
def balance(): return _req("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
def positions(symbol=None):
    p = {"category": "linear", "settleCoin": "USDT"} if not symbol else {"category": "linear", "symbol": symbol}
    return _req("GET", "/v5/position/list", p)
def open_orders(symbol=None):
    p = {"category": "linear", "settleCoin": "USDT"} if not symbol else {"category": "linear", "symbol": symbol}
    return _req("GET", "/v5/order/realtime", p)
def key_info(): return _req("GET", "/v5/user/query-api")
def place(**kw): return _req("POST", "/v5/order/create", {"category": "linear", **kw})
def cancel(symbol, orderId): return _req("POST", "/v5/order/cancel", {"category": "linear", "symbol": symbol, "orderId": orderId})
def trading_stop(**kw): return _req("POST", "/v5/position/trading-stop", {"category": "linear", "positionIdx": 0, **kw})
if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        ki = key_info(); r = ki.get("result", {}) or {}
        print("key_info:", ki.get("retCode"), ki.get("retMsg"), "| readOnly:", r.get("readOnly"), "| perms:", json.dumps(r.get("permissions")), "| ips:", r.get("ips"), "| expires:", r.get("expiredAt"))
        b = balance(); print("balance:", b.get("retCode"), b.get("retMsg"))
        for a in (b.get("result") or {}).get("list", []):
            print("  equity", a.get("totalEquity"), "| avail", a.get("totalAvailableBalance"), "| wallet", a.get("totalWalletBalance"))
        p = positions(); print("positions:", p.get("retCode"), p.get("retMsg"))
        for x in (p.get("result") or {}).get("list", []):
            if float(x.get("size") or 0): print("  ", x["symbol"], x["side"], x["size"], "@", x["avgPrice"], "uPnL", x["unrealisedPnl"], "SL", x.get("stopLoss"), "TP", x.get("takeProfit"), "lev", x.get("leverage"))
        o = open_orders(); print("open_orders:", o.get("retCode"), o.get("retMsg"))
        for x in (o.get("result") or {}).get("list", []):
            print("  ", x["symbol"], x["side"], x["orderType"], x["qty"], "@", x["price"], x.get("timeInForce"), x.get("stopOrderType"))
