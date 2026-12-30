#!/usr/bin/env python3
"""Offline tests for signal_exec.py. Uses a mock exchange: NO network, NO real orders."""
import os, sys, json, tempfile, unittest, random, copy
from decimal import Decimal as D
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("BYBIT_API_KEY", "x"); os.environ.setdefault("BYBIT_API_SECRET", "y")
import signal_exec as S

JUP = "Монета: JUP LONG Х25\n🔵Цена входа: 0.2011\n✅Тэйки: 0.2030 0.2050 0.2121\n🛑Стоп: 0.1942\nВходим на 10$"

def raw_inst(sym, tick="0.0001", step="1", minq="1", minn="5", maxlev="50", maxq="1000000"):
    return {"symbol": sym, "status": "Trading", "contractType": "LinearPerpetual", "quoteCoin": "USDT",
            "priceFilter": {"tickSize": tick}, "lotSizeFilter": {"qtyStep": step, "minOrderQty": minq, "maxOrderQty": maxq, "minNotionalValue": minn},
            "leverageFilter": {"maxLeverage": maxlev, "minLeverage": "1"}}

class Mock:
    def __init__(self):
        self.inst = {"JUPUSDT": raw_inst("JUPUSDT"), "1000PEPEUSDT": raw_inst("1000PEPEUSDT", "0.000001", "100", "100"), "BTCUSDT": raw_inst("BTCUSDT", "0.1", "0.001", "0.001", "5", "100"),
                     "NEARUSDT": raw_inst("NEARUSDT", "0.001", "0.1", "0.1", "5", "75")}
        self.last = {"JUPUSDT": D("0.2005"), "1000PEPEUSDT": D("0.003642"), "BTCUSDT": D("47300"), "NEARUSDT": D("2.51")}
        self.bal = {"equity": D("8170"), "usdt_equity": D("417"), "available": D("360")}
        self.pos = {"NEARUSDT": {"symbol": "NEARUSDT", "positionIdx": 0, "size": "552", "avgPrice": "2.518", "leverage": "10", "tradeMode": 0}}
        self.orders = {"near-sl": {"symbol": "NEARUSDT", "orderLinkId": "", "orderStatus": "New", "orderId": "n1"}}
        self.writes = []; self.lev_calls = 0; self.fill_on_create = False; self.sl_missing = False; self.closed = []; self.n = 0
    # reads
    def instrument(self, s): return copy.deepcopy(self.inst.get(s))
    def last_price(self, s): return self.last[s]
    def balance(self): return dict(self.bal)
    def positions(self, symbol=None):
        if symbol: return [dict(self.pos.get(symbol, {"symbol": symbol, "positionIdx": 0, "size": "0", "leverage": "10", "tradeMode": 0}))]
        return [dict(p) for p in self.pos.values()]
    def open_orders(self, symbol=None):
        return [o for o in self.orders.values() if o["orderStatus"] in ("New", "PartiallyFilled") and (not symbol or o["symbol"] == symbol)]
    def order_by_link(self, symbol, link):
        return self.orders.get(link)
    def closed_pnl(self, symbol, start): return self.closed
    def account_info(self): return {}
    # writes
    def set_leverage(self, symbol, lev):
        self.writes.append(("lev", symbol, lev)); return {"retCode": 0}
    def create_order(self, p):
        self.writes.append(("create", p)); self.n += 1
        o = dict(p); o.update(orderId="o%d" % self.n, orderStatus="New", cumExecQty="0", avgPrice="0")
        if (self.fill_on_create or p.get("orderType") == "Market") and not p.get("reduceOnly"):
            px = p.get("price") or str(self.last[p["symbol"]])
            o.update(orderStatus="Filled", cumExecQty=p["qty"], avgPrice=px)
            self.pos[p["symbol"]] = {"symbol": p["symbol"], "positionIdx": 0, "size": p["qty"], "avgPrice": px, "leverage": "25", "tradeMode": 0, "stopLoss": p.get("stopLoss", "") if not self.sl_missing else ""}
        self.orders[p["orderLinkId"]] = o; return {"retCode": 0, "result": {"orderId": o["orderId"]}}
    def cancel_order(self, symbol, link):
        self.writes.append(("cancel", link)); o = self.orders.get(link)
        if o: o["orderStatus"] = "Cancelled"
        return {"retCode": 0}
    def trading_stop(self, p):
        self.writes.append(("stop", p)); return {"retCode": 0}

def mk_ledger(tmp): return S.Ledger(os.path.join(tmp, "ledger.json"))

class TestSplit(unittest.TestCase):
    def test_standard(self):
        r = S.split_tps(D(1243), [D("0.203"), D("0.205"), D("0.2121")], D(1), D(1))
        self.assertEqual([q for _, q in r], [D(621), D(374), D(248)]); self.assertEqual(sum(q for _, q in r), 1243)
    def test_round_numbers(self):
        r = S.split_tps(D(1000), [D(1), D(2), D(3)], D(1), D(1)); self.assertEqual([q for _, q in r], [500, 300, 200])
    def test_two_and_one(self):
        r = S.split_tps(D("0.015"), [D(2), D(1)], D("0.001"), D("0.001")); self.assertEqual([q for _, q in r], [D("0.007"), D("0.008")])
        r = S.split_tps(D("0.5"), [D(2)], D("0.1"), D("0.1")); self.assertEqual(r, [(D(2), D("0.5"))])
    def test_remainder_on_tp2_and_step(self):
        r = S.split_tps(D(54700), [D(1), D(2), D(3)], D(100), D(100)); self.assertEqual([q for _, q in r], [27300, 16500, 10900])
    def test_small_slices_merge(self):
        r = S.split_tps(D(150), [D(1), D(2), D(3)], D(50), D(50))  # 30%/20% slices round to 0 -> all on TP2
        self.assertEqual(r, [(D(1), D(50)), (D(2), D(100))])  # 50/30/20: TP3 slice 20% of 150 = 30 -> rounds to 0 and merges into TP2
        r = S.split_tps(D(9), [D("0.203"), D("0.205"), D("0.2121")], D(1), D(1), D(5)); self.assertEqual(sum(q for _, q in r), 9)
    def test_invariants_random(self):
        random.seed(1)
        for _ in range(500):
            step = random.choice([D("0.001"), D(1), D(10), D("0.1")]); total = step * random.randint(1, 5000); mq = step * random.randint(1, 3)
            tps = [D(1) + D(i) for i in range(random.randint(1, 3))]
            r = S.split_tps(total, tps, step, mq)
            self.assertEqual(sum(q for _, q in r), total)
            for _, q in r: self.assertEqual(q % step, 0); self.assertGreater(q, 0)
    def test_rounding(self):
        self.assertEqual(S.floor_step(D("1243.1539"), D(1)), 1243); self.assertEqual(S.floor_step(D("0.0279"), D("0.001")), D("0.027"))
        self.assertEqual(S.round_tick(D("0.20114"), D("0.0001")), D("0.2011")); self.assertEqual(S.round_tick(D("0.20115"), D("0.0001")), D("0.2012"))

class TestParse(unittest.TestCase):
    def test_jup(self):
        s = S.parse_signal("daniel", JUP)
        self.assertEqual((s["coin"], s["direction"], s["leverage"], s["margin_usd"]), ("JUP", "LONG", 25, 10))
        self.assertEqual(s["tps"], [D("0.2030"), D("0.2050"), D("0.2121")]); self.assertEqual(s["stop"], D("0.1942"))
    def test_variants(self):
        for t in (JUP.replace("Х", "X"), JUP.replace("Х", "x"), JUP.replace("Х25", "х 25"), JUP.replace("LONG", "long"), "🔥🔥\n\n" + JUP + "\n\nУдачи 🚀"):
            self.assertEqual(S.parse_signal("daniel", t)["leverage"], 25)
        s = S.parse_signal("daniel", "Монета: JUP Short X10\n🔴Цена входа: 0,2011\n✅Тэйки: 0,199 0,197\n🛑Стоп: 0,208\nВходим на 7.5$")
        self.assertEqual((s["direction"], s["entry"], s["margin_usd"], len(s["tps"])), ("SHORT", D("0.2011"), D("7.5"), 2))
    def test_daniel_errors(self):
        for bad, frag in ((JUP.replace("Входим на 10$", ""), "amount"), (JUP.replace("🛑Стоп: 0.1942", ""), "stop"), (JUP.replace("Х25", ""), "leverage"),
                          (JUP.replace("0.1942", "0.2500"), "stop"), (JUP.replace("✅Тэйки: 0.2030 0.2050 0.2121", ""), "take-profits"), (JUP.replace("🔵Цена входа: 0.2011", ""), "entry")):
            with self.assertRaises(S.Refuse) as c: S.parse_signal("daniel", bad)
            self.assertIn(frag, str(c.exception))
    def test_whale_formats(self):
        s = S.parse_signal("whale", "🐋 #BTCUSDT LONG\nEntry: 47200 - 47300\nTP1: 47900\nTP2: 48500\nTP3: 49500\nSL: 46800\nLeverage: 10x")
        self.assertEqual((s["coin"], s["direction"], s["entry_low"], s["entry_high"], s["stop"], len(s["tps"]), s["leverage"]), ("BTC", "LONG", 47200, 47300, 46800, 3, 10))
        s = S.parse_signal("whale", "ETH/USDT SHORT\nВход: 3100\nТейк 1: 3000\nТейк 2: 2900\nСтоп: 3200")
        self.assertEqual((s["coin"], s["direction"], s["entry"], s["tps"], s["stop"]), ("ETH", "SHORT", 3100, [3000, 2900], 3200))
        s = S.parse_signal("whale", "$SOL Long x5\nEntry zone: 150-152\nTargets:\n1) 155\n2) 160\n3) 170\nStop loss: 145")
        self.assertEqual((s["coin"], s["tps"], s["leverage"]), ("SOL", [155, 160, 170], 5))
        s = S.parse_signal("whale", "Pair: BTCUSDT.P\nSide: SHORT\nEntry price: 47300\nTake profit: 46900, 46500\nStop: 47700")
        self.assertEqual((s["coin"], s["direction"], s["tps"]), ("BTC", "SHORT", [46900, 46500]))
    def test_whale_missing(self):
        with self.assertRaises(S.Refuse) as c: S.parse_signal("whale", "BTC LONG\nEntry 47000\nSL 46000")
        self.assertIn("take-profits", str(c.exception))
        with self.assertRaises(S.Refuse): S.parse_signal("whale", "just some chatter about the market")
    def test_whale_marscoin_and_long_tickers(self):
        # Regression (19 Dec 2026): 'coin' inside '$MARSCOIN' previously matched the 'coin:' label regex across newlines and captured 'Entry'
        marscoin = "LONG $MARSCOIN\n\nEntry: 0.04394 - 0.04430\nTP1: 0.04452\nTP2: 0.04474\nTP3: 0.04496\nSL: 0.04341"
        s = S.parse_signal("whale", marscoin)
        self.assertEqual(s["coin"], "MARSCOIN")
        self.assertEqual(s["direction"], "LONG")
        self.assertEqual((s["entry_low"], s["entry_high"], s["stop"]), (D("0.04394"), D("0.04430"), D("0.04341")))
        self.assertEqual(s["tps"], [D("0.04452"), D("0.04474"), D("0.04496")])
        # Other *COIN / long / alphanumeric tickers
        for ticker in ("FARTCOIN", "1000PEPE", "CSOPSKHYNIX2L", "1000000MOG", "VERYVERYLONGCOIN18"):
            t = f"LONG ${ticker}\n\nEntry: 1.00 - 1.02\nTP1: 1.05\nTP2: 1.10\nTP3: 1.15\nSL: 0.95"
            self.assertEqual(S.parse_signal("whale", t)["coin"], ticker)
            t_hash = f"SHORT #{ticker}\n\nEntry: 1.00 - 1.02\nTP1: 0.95\nSL: 1.05"
            self.assertEqual(S.parse_signal("whale", t_hash)["coin"], ticker)
        # Field/header words like Entry must never be picked as the coin
        with self.assertRaises(S.Refuse) as c:
            S.parse_signal("whale", "LONG\n\nEntry: 0.04394 - 0.04430\nTP1: 0.04452\nSL: 0.04341")
        self.assertIn("coin", str(c.exception))
        with self.assertRaises(S.Refuse) as c:
            S.parse_signal("whale", "Coin:\nEntry: 0.04394 - 0.04430\nTP1: 0.04452\nSL: 0.04341")
        self.assertIn("coin", str(c.exception))
        # Daniel/Danny fallback with *COIN ticker
        d_post = "$MARSCOIN LONG x25\nЦена входа: 0.044\nТэйки: 0.045 0.046\nСтоп: 0.042\nВходим на 10$"
        self.assertEqual(S.parse_signal("daniel", d_post)["coin"], "MARSCOIN")

class TestPlanExec(unittest.TestCase):
    def setUp(self): self.tmp = tempfile.mkdtemp(); self.api = Mock(); self.L = mk_ledger(self.tmp); self.L.load()
    def test_jup_plan(self):
        p = S.build_plan(self.api, "daniel", JUP, self.L)
        c = p["_ctx"]; self.assertEqual((c["symbol"], c["qty"], c["lev"], c["entry"], c["stop"]), ("JUPUSDT", 748, 15, D("0.2011"), D("0.1942")))   # sized from market 0.2005; x25 -> universal 15x cap (21 Dec); risk $5.4 < 3% of $417
        self.assertEqual(p["action"], "place"); self.assertEqual([o["qty"] for o in p["orders"]["take_profits_after_fill"]], ["374", "225", "149"])   # 50/30/20 since 27 Dec; self.assertFalse(p["refusals"])
        self.assertEqual(p["orders"]["entry"]["orderType"], "Market"); self.assertNotIn("price", p["orders"]["entry"])
        self.assertEqual(self.api.writes, [])
    def test_leverage_cap(self):
        self.api.inst["JUPUSDT"] = raw_inst("JUPUSDT", maxlev="10"); p = S.build_plan(self.api, "daniel", JUP, self.L)
        self.assertEqual(p["_ctx"]["lev"], 10); self.assertEqual(p["_ctx"]["qty"], 498)
    def test_1000_prefix(self):
        t = JUP.replace("JUP", "PEPE").replace("0.2011", "0.00000365").replace("0.2030 0.2050 0.2121", "0.0000037 0.00000375 0.0000039").replace("0.1942", "0.0000035")
        p = S.build_plan(self.api, "daniel", t, self.L); c = p["_ctx"]
        self.assertEqual((c["symbol"], c["mult"], c["entry"]), ("1000PEPEUSDT", 1000, D("0.00365"))); self.assertEqual(c["qty"] % 100, 0)
    def test_skips(self):
        def plan(entry, tp1, stop): return S.build_plan(self.api, "daniel", JUP.replace("0.2011", entry).replace("0.2030", tp1).replace("0.1942", stop), self.L)
        P = lambda: plan("0.2011", "0.2030", "0.1942")
        self.api.last["JUPUSDT"] = D("0.2005"); self.assertEqual(P()["action"], "place")          # better side of entry
        self.api.last["JUPUSDT"] = D("0.2011"); self.assertEqual(P()["action"], "place")          # at entry
        self.api.last["JUPUSDT"] = D("0.2020"); self.assertEqual(P()["action"], "place")          # ~47% of the way to TP1
        self.api.last["JUPUSDT"] = D("0.20205"); self.assertEqual(P()["action"], "place")         # exactly 50% is allowed
        self.api.last["JUPUSDT"] = D("0.2021"); p = P(); self.assertEqual(p["action"], "skip"); self.assertIn("covered", p["skip_reason"])
        self.api.last["JUPUSDT"] = D("0.2025"); self.assertEqual(P()["action"], "skip")
        self.api.last["JUPUSDT"] = D("0.2030"); p = P(); self.assertEqual(p["action"], "skip"); self.assertIn("TP1", p["skip_reason"])
        self.api.last["JUPUSDT"] = D("0.2031"); p = P(); self.assertEqual(p["action"], "skip"); self.assertIn("TP1", p["skip_reason"])
        self.api.last["JUPUSDT"] = D("0.1942"); p = P(); self.assertEqual(p["action"], "skip"); self.assertIn("stop", p["skip_reason"])
        self.api.last["JUPUSDT"] = D("0.1940"); self.assertIn("stop", P()["skip_reason"])
        short = "Монета: JUP SHORT X25\nЦена входа: 0.2011\nТэйки: 0.1990 0.1970 0.1900\nСтоп: 0.2080\nВходим на 10$"
        self.api.last["JUPUSDT"] = D("0.2015"); self.assertEqual(S.build_plan(self.api, "daniel", short, self.L)["action"], "place")   # better side for a short
        self.api.last["JUPUSDT"] = D("0.2001"); self.assertEqual(S.build_plan(self.api, "daniel", short, self.L)["action"], "place")   # ~48%
        self.api.last["JUPUSDT"] = D("0.1995"); p = S.build_plan(self.api, "daniel", short, self.L); self.assertEqual(p["action"], "skip"); self.assertIn("covered", p["skip_reason"])
        self.api.last["JUPUSDT"] = D("0.1990"); self.assertIn("TP1", S.build_plan(self.api, "daniel", short, self.L)["skip_reason"])
        self.api.last["JUPUSDT"] = D("0.2090"); self.assertIn("stop", S.build_plan(self.api, "daniel", short, self.L)["skip_reason"])
    def test_range_reference_entry(self):
        w = "SHORT $XAG\n\nEntry: 43.22 - 42.89\nTP1: 42.68\nTP2: 42.46\nTP3: 42.25\nSL: 43.65"
        self.api.inst["XAGUSDT"] = raw_inst("XAGUSDT", "0.01", "0.001", "0.001", "5", "150")
        self.api.last["XAGUSDT"] = D("42.85")                       # below the range -> reference = lower edge 42.89
        p = S.build_plan(self.api, "whale", w, self.L); self.assertEqual(p["reference_entry"], "42.89"); self.assertEqual(p["action"], "place")
        self.assertEqual(p["_ctx"]["qty"], S.floor_step(D("417") * D("0.03") / (D("0.80") + D("42.85") * D("0.0030")), D("0.001")))   # risk / (|market - stop| + 0.30% allowance, XAG non-major)
        self.api.last["XAGUSDT"] = D("43.00"); p = S.build_plan(self.api, "whale", w, self.L)   # inside range = at entry
        self.assertEqual(p["action"], "place"); self.assertIn("inside", p["reference_note"])
        self.api.last["XAGUSDT"] = D("43.40"); p = S.build_plan(self.api, "whale", w, self.L)   # above range: better side for a short
        self.assertEqual(p["reference_entry"], "43.22"); self.assertEqual(p["action"], "place")
        self.api.last["XAGUSDT"] = D("42.78"); p = S.build_plan(self.api, "whale", w, self.L)   # (42.89-42.78)/(42.89-42.68) = 52%
        self.assertEqual(p["action"], "skip")
        self.api.last["XAGUSDT"] = D("42.68"); self.assertIn("TP1", S.build_plan(self.api, "whale", w, self.L)["skip_reason"])
        self.api.last["XAGUSDT"] = D("43.65"); self.assertIn("stop", S.build_plan(self.api, "whale", w, self.L)["skip_reason"])
    def test_daniel_liquidation_refusal(self):
        # since the auto-leverage change (14 Dec ~16:30) a stop too far for the posted leverage lowers the leverage instead of refusing
        self.api.last["JUPUSDT"] = D("0.2005")
        self.api.pos["JUPUSDT"] = {"symbol": "JUPUSDT", "positionIdx": 0, "size": "0", "leverage": "10", "tradeMode": 1}
        p = S.build_plan(self.api, "daniel", JUP.replace("Х25", "Х50").replace("0.1942", "0.1900"), self.L)
        self.assertFalse(p["refusals"]); self.assertLess(p["_ctx"]["lev"], 50); self.assertEqual(p["_ctx"]["qty"], S.floor_step(D(150) / D("0.2005"), D(1)))   # $10 x 15x cap
        p = S.build_plan(self.api, "daniel", JUP, self.L); self.assertFalse(p["refusals"])
    def test_min_notional_and_qty(self):
        p = S.build_plan(self.api, "daniel", JUP.replace("25", "1").replace("10$", "2$"), self.L); self.assertTrue(any("minNotional" in r for r in p["refusals"]))
        p = S.build_plan(self.api, "daniel", JUP.replace("10$", "0.1$"), self.L); self.assertTrue(any("minOrderQty" in r or "minNotional" in r for r in p["refusals"]))
    def test_foreign_position_refused(self):
        t = "Монета: NEAR LONG X10\nЦена входа: 2.51\nТэйки: 2.6 2.7 2.8\nСтоп: 2.4\nВходим на 10$"
        p = S.build_plan(self.api, "daniel", t, self.L); self.assertTrue(any("already exists" in r for r in p["refusals"]))
    def test_hedge_refused(self):
        self.api.pos["JUPUSDT"] = {"symbol": "JUPUSDT", "positionIdx": 1, "size": "0"}
        with self.assertRaises(S.Refuse): S.build_plan(self.api, "daniel", JUP, self.L)
    WH = "#BTCUSDT LONG\nEntry: 47300\nTP1: 47900\nTP2: 48500\nTP3: 49500\nSL: 46800"
    def test_whale_sizing(self):
        p = S.build_plan(self.api, "whale", self.WH, self.L); c = p["_ctx"]
        risk = D("417") * D("0.03"); self.assertEqual(c["qty"], S.floor_step(risk / (max(D(500), abs(p["_ctx"]["entry"] - D(46800))) + D(47300) * D("0.0030")), D("0.001"))); self.assertLessEqual(c["risk"], risk)   # stop ~1.06% away -> 0.30% allowance
        self.assertLessEqual(c["qty"] * c["entry"] / c["lev"], D("0.2") * 360); self.assertGreater(c["qty"] * c["entry"] / (c["lev"] - 1), D("0.2") * 360)
        p2 = S.build_plan(self.api, "whale", self.WH, self.L, risk_pct=2); self.assertLess(p2["_ctx"]["qty"], c["qty"])
    def test_whale_streak_and_cap(self):
        for pnl in ("-5", "-6", "-7"): self.L.trades.append({"id": "x", "channel": "whale", "status": "closed", "pnl": pnl, "closed_ms": len(self.L.trades) + 1, "symbol": "A"})
        self.assertEqual(self.L.whale_loss_streak(), 3)
        p = S.build_plan(self.api, "whale", self.WH, self.L); self.assertEqual(p["sizing"]["risk_pct"], "2")
        self.L.trades.append({"id": "w", "channel": "whale", "status": "closed", "pnl": "3", "closed_ms": 99, "symbol": "A"}); self.assertEqual(self.L.whale_loss_streak(), 0)
        self.assertEqual(S.build_plan(self.api, "whale", self.WH, self.L)["sizing"]["risk_pct"], "3")
        # 17 Dec 2026: the 6% cap counts only Whale trades, using live position risk (ledger risk as fallback)
        self.L.trades.append({"id": "o1", "channel": "whale", "status": "pending_entry", "risk_usd": "12", "symbol": "ETHUSDT", "side": "Buy", "stop": "1"})
        self.assertFalse(S.build_plan(self.api, "whale", self.WH, self.L)["refusals"])           # 12 + 12.4 < 25.02
        self.L.trades.append({"id": "o2", "channel": "whale", "status": "pending_entry", "risk_usd": "5", "symbol": "SOLUSDT", "side": "Buy", "stop": "1"})
        pc = S.build_plan(self.api, "whale", self.WH, self.L); self.assertFalse(pc["refusals"]); self.assertIn("clamped_to_headroom_usd", pc["sizing"])   # 23 Dec: clamp to headroom instead of refusing
        self.L.trades[-1]["be_moved"] = True; self.assertFalse(S.build_plan(self.api, "whale", self.WH, self.L)["refusals"])  # BE'd trade carries no risk

    def test_execute_fill_and_manage_lifecycle(self):
        S.time.sleep = lambda s: None
        with mk_ledger(self.tmp) as L:
            pub, rc = S.run_execute(self.api, "daniel", JUP, L); self.assertEqual((rc, pub["result"]), (0, "placed"))
        creates = [w[1] for w in self.api.writes if w[0] == "create"]
        e = creates[0]
        self.assertTrue(e["orderLinkId"].startswith("tg-daniel-")); self.assertEqual((e["orderType"], e["stopLoss"], e["slOrderType"], e["slTriggerBy"], e["positionIdx"]), ("Market", "0.1942", "Market", "MarkPrice", 0))
        self.assertIn(("lev", "JUPUSDT", 15), self.api.writes)   # capped from the posted x25 (universal 15x cap)
        tps = [x for x in creates if x.get("reduceOnly")]
        self.assertEqual(len(tps), 3); self.assertEqual(sum(D(x["qty"]) for x in tps), D(creates[0]["qty"]))   # TPs placed right after the fill
        self.assertTrue(all(x["orderType"] == "Limit" and x["timeInForce"] == "GTC" for x in tps))
        self.assertFalse(any(w[0] == "stop" for w in self.api.writes))                                     # SL was attached to the entry
        with mk_ledger(self.tmp) as L:
            self.assertEqual(L.trades[0]["status"], "open"); self.assertTrue(L.trades[0]["tps_placed"])
            pub, rc = S.run_execute(self.api, "daniel", JUP, L); self.assertEqual((rc, pub["result"]), (1, "refused_duplicate"))
        with mk_ledger(self.tmp) as L:
            t = L.trades[0]; n_before = len(self.api.writes)
            S.run_manage(self.api, L, False); self.assertEqual(len(self.api.writes), n_before)   # idempotent
            # TP1 fills -> stop to entry (actual avg fill)
            self.api.orders[t["link"] + "-tp1"].update(orderStatus="Filled"); self.api.pos["JUPUSDT"]["size"] = "871"; self.api.last["JUPUSDT"] = D("0.2030")
            S.run_manage(self.api, L, False)
            # 30 Dec 2026: daniel moves to fee-inclusive break-even (0.2009) after TP1, without waiting for TP2
            self.assertNotEqual(self.api.orders[t["link"] + "-tp2"]["orderStatus"], "Filled")
            stops = [w[1] for w in self.api.writes if w[0] == "stop"]; self.assertEqual(len(stops), 1); self.assertEqual(stops[0]["stopLoss"], "0.2009"); self.assertTrue(L.trades[0]["be_moved"])
            self.assertEqual(stops[0]["slTriggerBy"], "MarkPrice")
            self.api.orders[t["link"] + "-tp2"].update(orderStatus="Filled"); self.api.pos["JUPUSDT"]["size"] = "248"
            S.run_manage(self.api, L, False)   # TP2 does not move the stop again
            S.run_manage(self.api, L, False); self.assertEqual(len([w for w in self.api.writes if w[0] == "stop"]), 1)
            # position closes -> P&L recorded
            del self.api.pos["JUPUSDT"]; self.api.closed = [{"createdTime": str(L.trades[0]["created_ms"] + 5000), "closedPnl": "1.25", "avgExitPrice": "0.205"}, {"createdTime": str(L.trades[0]["created_ms"] + 9000), "closedPnl": "-0.05"}]
            S.run_manage(self.api, L, False); S.run_manage(self.api, L, False)
            self.assertEqual((L.trades[0]["status"], L.trades[0]["pnl"]), ("closed", "1.2")); self.assertFalse(S.Ledger.open_risk(L) > 0)
        self.assertFalse(any("NEAR" in json.dumps(w, default=str) for w in self.api.writes))
    def test_stop_set_after_fill_if_not_attached(self):
        S.time.sleep = lambda s: None
        self.api.sl_missing = True
        with mk_ledger(self.tmp) as L:
            pub, rc = S.run_execute(self.api, "daniel", JUP, L); self.assertEqual(pub["result"], "placed"); self.assertTrue(L.trades[0]["stop_set"])
        stops = [w[1] for w in self.api.writes if w[0] == "stop"]; self.assertEqual(len(stops), 1); self.assertEqual((stops[0]["stopLoss"], stops[0]["slOrderType"]), ("0.1942", "Market"))
    def test_whale_auto_market_execute(self):
        S.time.sleep = lambda s: None
        self.api.inst["XAGUSDT"] = raw_inst("XAGUSDT", "0.01", "0.001", "0.001", "5", "150"); self.api.last["XAGUSDT"] = D("42.85")
        with mk_ledger(self.tmp) as L:
            pub, rc = S.run_execute(self.api, "whale", "SHORT $XAG\n\nEntry: 43.22 - 42.89\nTP1: 42.68\nTP2: 42.46\nTP3: 42.25\nSL: 43.65", L)
            self.assertEqual((rc, pub["result"]), (0, "placed")); self.assertEqual(L.trades[0]["channel"], "whale")
        creates = [w[1] for w in self.api.writes if w[0] == "create"]
        self.assertEqual((creates[0]["orderType"], creates[0]["side"]), ("Market", "Sell")); self.assertTrue(creates[0]["orderLinkId"].startswith("tg-whale-"))
        self.assertEqual(len([x for x in creates if x.get("reduceOnly")]), 3)
    def test_immediate_fill_places_tps(self):
        self.api.fill_on_create = True
        S.time.sleep = lambda s: None
        with mk_ledger(self.tmp) as L:
            pub, rc = S.run_execute(self.api, "daniel", JUP, L); self.assertEqual(L.trades[0]["status"], "open"); self.assertTrue(L.trades[0]["tps_placed"])
        self.assertEqual(len([w for w in self.api.writes if w[0] == "create" and w[1].get("reduceOnly")]), 3)
    def test_skip_places_nothing(self):
        S.time.sleep = lambda s: None
        self.api.last["JUPUSDT"] = D("0.2031")
        with mk_ledger(self.tmp) as L:
            pub, rc = S.run_execute(self.api, "daniel", JUP, L); self.assertEqual((rc, pub["result"]), (0, "skipped"))
        self.assertEqual(self.api.writes, [])
    def seed_pending(self, api, L):
        S.run_execute(api, "daniel", JUP, L); t = L.trades[0]
        t["status"] = "pending_entry"; api.orders[t["link"]].update(orderStatus="New", cumExecQty="0"); del api.pos["JUPUSDT"]
        return t
    def test_manage_cancels(self):
        S.time.sleep = lambda s: None
        with mk_ledger(self.tmp) as L:
            t = self.seed_pending(self.api, L)
            t["created_ms"] -= 25 * 3600 * 1000                                                       # older than 24h
            S.run_manage(self.api, L, False); self.assertEqual(t["status"], "cancelled"); self.assertEqual(self.api.orders[t["link"]]["orderStatus"], "Cancelled")
        self.api2 = Mock()
        with mk_ledger(tempfile.mkdtemp()) as L:
            t = self.seed_pending(self.api2, L); self.api2.last["JUPUSDT"] = D("0.2035")   # crossed TP1 unfilled
            S.run_manage(self.api2, L, False); self.assertEqual(t["status"], "cancelled")
    def test_manage_dry_run_is_read_only(self):
        S.time.sleep = lambda s: None
        with mk_ledger(self.tmp) as L: S.run_execute(self.api, "daniel", JUP, L)
        with mk_ledger(self.tmp) as L:
            t = L.trades[0]; t.update(tps_placed=False, tp_orders=[]); L.save()
        before = open(os.path.join(self.tmp, "ledger.json")).read(); nw = len(self.api.writes)
        with mk_ledger(self.tmp) as L: n, acts = S.run_manage(self.api, L, True)
        self.assertEqual(len(self.api.writes), nw); self.assertEqual(before, open(os.path.join(self.tmp, "ledger.json")).read())
        self.assertTrue(any(a.startswith("WOULD place TP") for a in acts))
    def test_manage_ignores_foreign(self):
        with mk_ledger(self.tmp) as L: n, acts = S.run_manage(self.api, L, True)
        self.assertEqual((n, acts), (0, [])); self.assertEqual(self.api.writes, [])
        with mk_ledger(self.tmp) as L: out = S.run_status(self.api, L)
        self.assertEqual(out["ignored_positions"], ["NEARUSDT"]); self.assertEqual(out["tool_positions"], [])


class TestThousandsComma(unittest.TestCase):
    def test_whale_gold_with_thousands_commas(self):
        import signal_exec as SE
        txt = "SHORT $XAU\n\nEntry: 3,742.26 - 3,727.79\nTP1: 3,709.15\nTP2: 3,690.51\nTP3: 3,671.87\nSL: 3,783.71"
        s = SE.parse_signal("whale", txt)
        self.assertEqual((s["coin"], s["direction"]), ("XAU", "SHORT"))
        self.assertEqual(str(s["stop"]), "3783.71"); self.assertEqual([str(x) for x in s["tps"]], ["3709.15", "3690.51", "3671.87"])
        self.assertEqual(str(s["entry_low"]), "3727.79"); self.assertEqual(str(s["entry_high"]), "3742.26")
    def test_decimal_comma_still_works(self):
        import signal_exec as SE
        self.assertEqual(str(SE.to_num("2,522")), "2.522")
        self.assertEqual(SE.extract_nums("Цена входа: 2,522"), [SE.D("2.522")])

GRASS_HDR_LONG = "Монета: GRASS LONG Х25\n🔵Цена входа: 0.3071\n✅Тэйки: 0.3037 0.2987 0.2865\n🛑Стоп: 0.3242\nВходим на 40$\n🏦Банк: 428.06$"

class TestDannyChannel(unittest.TestCase):
    """DANNY LIVE | VIP марафон: same as daniel, but direction comes from the LEVELS (his LONG/SHORT header is often wrong)."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.api = Mock(); self.L = mk_ledger(self.tmp); self.L.load()
        self.api.inst["GRASSUSDT"] = raw_inst("GRASSUSDT", "0.0001", "1", "1", "5", "50"); self.api.last["GRASSUSDT"] = D("0.3071")
    def test_header_long_levels_short_is_short(self):
        for ch in ("danny", "daniel"):
            s = S.parse_signal(ch, GRASS_HDR_LONG)
            self.assertEqual((s["coin"], s["direction"], s["header_direction"], s["leverage"], s["margin_usd"], s["stop"]), ("GRASS", "SHORT", "LONG", 25, 40, D("0.3242")))
            self.assertTrue(any("header says LONG" in w for w in s["warnings"])); self.assertEqual(s["channel"], ch)
    def test_header_short_levels_long_is_long(self):
        t = "Монета: JUP SHORT Х10\nЦена входа: 0.2011\nТэйки: 0.2030 0.2050 0.2121\nСтоп: 0.1942\nВходим на 10$"
        self.assertEqual(S.parse_signal("danny", t)["direction"], "LONG")
    def test_header_matches_levels_no_warning(self):
        s = S.parse_signal("danny", JUP); self.assertEqual(s["direction"], "LONG"); self.assertFalse(any("header" in w for w in s["warnings"]))
    def test_inconsistent_levels_refused(self):
        for bad in (GRASS_HDR_LONG.replace("0.3242", "0.2500"),     # stop on the same side as the TPs
                    GRASS_HDR_LONG.replace("0.2987", "0.3500"),     # TPs on both sides of entry
                    GRASS_HDR_LONG.replace("0.3242", "0.3071")):    # stop == entry
            for ch in ("danny", "daniel"):
                with self.assertRaises(S.Refuse) as c: S.parse_signal(ch, bad)
                self.assertIn("inconsistent levels", str(c.exception))
    def test_prepost_and_chatter_are_not_signals(self):
        for t in ("Заполняю GRASS Short", "Заполняю WIF Long", "Всех приветствую, друзья!", "TP1 взяли 🔥", "GRASS Short\nвходим на 40$"):
            with self.assertRaises(S.Refuse): S.parse_signal("danny", t)
    def test_plan_short_with_long_header(self):
        p = S.build_plan(self.api, "danny", GRASS_HDR_LONG, self.L); c = p["_ctx"]
        self.assertEqual((c["side"], c["symbol"], c["lev"], c["stop"], p["action"]), ("Sell", "GRASSUSDT", 3, D("0.3242"), "place")); self.assertEqual(c["qty"], 694)   # 17 Dec: 10% of USDT equity 417 = 41.70 margin; 41.70*25/0.3071 (was 3256 = 40*25/0.3071)
        self.assertEqual(p["orders"]["entry"]["side"], "Sell"); self.assertEqual(p["orders"]["entry"]["orderType"], "Market")
        tp = p["orders"]["take_profits_after_fill"]; self.assertEqual([o["side"] for o in tp], ["Buy"] * 3); self.assertEqual(sum(int(o["qty"]) for o in tp), 694)
        self.assertFalse(p["refusals"])
    def test_skip_rules_apply_to_danny(self):
        self.api.last["GRASSUSDT"] = D("0.3030"); self.assertIn("TP1", S.build_plan(self.api, "danny", GRASS_HDR_LONG, self.L)["skip_reason"])
        self.api.last["GRASSUSDT"] = D("0.3260"); self.assertIn("stop", S.build_plan(self.api, "danny", GRASS_HDR_LONG, self.L)["skip_reason"])
    def test_execute_uses_danny_prefix_and_sells(self):
        S.time.sleep = lambda s: None
        with mk_ledger(self.tmp) as L:
            pub, rc = S.run_execute(self.api, "danny", GRASS_HDR_LONG, L); self.assertEqual((rc, pub["result"]), (0, "placed")); self.assertEqual(L.trades[0]["channel"], "danny")
            pub, rc = S.run_execute(self.api, "danny", GRASS_HDR_LONG, L); self.assertEqual(pub["result"], "refused_duplicate")
        e = [w[1] for w in self.api.writes if w[0] == "create"][0]
        self.assertTrue(e["orderLinkId"].startswith("tg-danny-")); self.assertEqual((e["side"], e["orderType"], e["stopLoss"], e["slOrderType"]), ("Sell", "Market", "0.3242", "Market"))
        tps = [w[1] for w in self.api.writes if w[0] == "create" and w[1].get("reduceOnly")]
        self.assertEqual([(t["side"], t["price"]) for t in tps], [("Buy", "0.3037"), ("Buy", "0.2987"), ("Buy", "0.2865")])
    def test_existing_position_refused_for_danny(self):
        self.api.pos["GRASSUSDT"] = {"symbol": "GRASSUSDT", "positionIdx": 0, "size": "3276", "avgPrice": "0.3051", "leverage": "25", "tradeMode": 0}
        p = S.build_plan(self.api, "danny", GRASS_HDR_LONG, self.L); self.assertTrue(any("already exists" in r for r in p["refusals"]))


GRASS_3051 = "Монета: GRASS SHORT Х25\nЦена входа: 0.3051\nТэйки: 0.3037 0.2987 0.2865\nСтоп: 0.3242\nВходим на 40$"

class TestAutoLeverage(unittest.TestCase):
    """Signals whose stop is too far for the posted leverage are taken at a LOWER leverage with the same notional (14 Dec 2026)."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.api = Mock(); self.L = mk_ledger(self.tmp); self.L.load()
        self.api.inst["GRASSUSDT"] = raw_inst("GRASSUSDT", "0.0001", "1", "1", "5", "50"); self.api.last["GRASSUSDT"] = D("0.3051")
    def safe(self, lev, px, stop):
        return S.stop_safe_at(lev, abs(px - stop) / px)   # 21 Dec: 60% of est. liq distance and >= 1.5% SL->liq gap
    def test_grass_lowers_leverage_keeps_notional(self):
        for ch in ("danny", "daniel"):
            p = S.build_plan(self.api, ch, GRASS_3051, self.L); c = p["_ctx"]; z = p["sizing"]
            exp_qty, exp_notional = (625, 190.69) if ch == "danny" else (625, 190.69)   # danny: 3% risk (21 Dec); daniel: $40*15x clamped to 3% risk (27 Dec)
            self.assertFalse(p["refusals"]); self.assertEqual(p["action"], "place")
            self.assertLess(c["lev"], 25); self.assertGreaterEqual(c["lev"], 1)
            self.assertTrue(self.safe(c["lev"], D("0.3051"), D("0.3242"))); self.assertTrue(ch == "danny" or not self.safe(c["lev"] + 1, D("0.3051"), D("0.3242")))   # daniel: highest safe L (danny leverage comes from 20% margin sizing)
            self.assertEqual(c["qty"], exp_qty)                                # floor(margin*25/0.3051): notional kept
            self.assertAlmostEqual(float(z["notional"]), exp_notional, delta=1)
            self.assertAlmostEqual(float(z["margin_needed"]), float(c["qty"]) * 0.3051 / c["lev"], delta=0.01)
            self.assertEqual(p["orders"]["set_leverage"]["buyLeverage"], str(c["lev"]))
            self.assertTrue(ch == "danny" or any("leverage lowered x15" in w for w in p["warnings"]))   # danny sized at x3 by 20% margin rule
            self.assertEqual(z.get("leverage_lowered_from", 15), 15)   # from the 15x cap (danny: not lowered)
    def test_grass_execute_sets_lowered_leverage_and_records_it(self):
        S.time.sleep = lambda s: None
        with mk_ledger(self.tmp) as L:
            pub, rc = S.run_execute(self.api, "danny", GRASS_3051, L); self.assertEqual((rc, pub["result"]), (0, "placed"))
            lev = L.trades[0]["leverage"]
        self.assertLess(lev, 25); self.assertIn(("lev", "GRASSUSDT", lev), self.api.writes)
        self.assertEqual([w[1]["qty"] for w in self.api.writes if w[0] == "create"][0], "625")   # 21 Dec: danny 3% risk-to-stop
    def test_tight_stop_keeps_posted_leverage(self):
        t = "Монета: JUP LONG Х25\nЦена входа: 0.2011\nТэйки: 0.2030 0.2050 0.2121\nСтоп: 0.1970\nВходим на 10$"   # stop ~1.7% away
        p = S.build_plan(self.api, "daniel", t, self.L)
        self.assertEqual(p["_ctx"]["lev"], 15); self.assertFalse(p["refusals"]); self.assertNotIn("leverage_lowered_from", p["sizing"])   # universal 15x cap
    def test_impossible_stop_refused(self):
        # stop ~85% away: even x1 (80% of ~99.5% = ~79.6%) cannot keep liquidation behind the stop
        t = "Монета: JUP LONG Х25\nЦена входа: 0.2011\nТэйки: 0.2030 0.2050 0.2121\nСтоп: 0.0300\nВходим на 10$"
        p = S.build_plan(self.api, "daniel", t, self.L)
        self.assertTrue(any("liquidation" in r for r in p["refusals"]))
    def test_margin_above_available_refused(self):
        self.api.bal["available"] = D("15")      # GRASS danny (3% risk sizing) needs ~ $21 margin at its leverage
        p = S.build_plan(self.api, "danny", GRASS_3051, self.L)
        self.assertTrue(any("exceeds available" in r for r in p["refusals"]))
    def test_whale_leverage_respects_safety(self):
        # tiny available balance forces a high whale leverage; it must be lowered so the stop is safe
        self.api.bal["available"] = D("8")
        p = S.build_plan(self.api, "whale", TestPlanExec.WH, self.L); c = p["_ctx"]
        self.assertTrue(self.safe(c["lev"], D("47300"), D("46800")))

class TestFeeBreakeven(unittest.TestCase):
    def setUp(self): self.tmp = tempfile.mkdtemp(); self.api = Mock(); S.time.sleep = lambda s: None; self.api.inst["GRASSUSDT"] = raw_inst("GRASSUSDT", "0.0001", "1", "1", "5", "50"); self.api.last["GRASSUSDT"] = D("0.3051")
    def _open(self, channel, text, upto_tp2=True):
        with mk_ledger(self.tmp) as L:
            pub, rc = S.run_execute(self.api, channel, text, L); assert (rc, pub["result"]) == (0, "placed"), pub
            t = L.trades[-1]
        self.api.orders[t["link"] + "-tp1"].update(orderStatus="Filled")
        # 30 Dec 2026 rule: all channels move to fee-inclusive BE after TP1; daniel tests fill only TP1
        if upto_tp2 and channel == "danny": self.api.orders[t["link"] + "-tp2"].update(orderStatus="Filled")
        return t
    def _stops(self): return [w[1]["stopLoss"] for w in self.api.writes if w[0] == "stop"]
    def test_long_calc_rounds_up(self):
        self.assertEqual(S.fee_breakeven(D("0.1129"), True, D("0.0001")), D("0.1132"))     # WIF: 1 tick buffer > 0.02%
        self.assertEqual(S.fee_breakeven(D("47300"), True, D("0.1")), D("47375.7"))       # BTC: 0.05% buffer (23 Dec) > 1 tick -> 47375.68, up to 47375.7
        self.assertEqual(S.fee_breakeven(D("0.2005"), True, D("0.0001")), D("0.2009"))
    def test_short_calc_rounds_down(self):
        self.assertEqual(S.fee_breakeven(D("0.30500107"), False, D("0.0001")), D("0.3045"))  # GRASS
        self.assertEqual(S.fee_breakeven(D("47300"), False, D("0.1")), D("47224.3"))      # 0.05% buffer (23 Dec): 47224.31.., down
    def test_manage_long_moves_to_fee_be(self):
        # 30 Dec 2026 rule: daniel moves to fee-inclusive BE after TP1, same as danny and whale
        t = self._open("daniel", JUP, upto_tp2=False); self.api.last["JUPUSDT"] = D("0.2030")
        self.api.orders[t["link"] + "-tp1"].update(orderStatus="New")
        with mk_ledger(self.tmp) as L:   # no target filled yet -> keep the original stop
            S.run_manage(self.api, L, False); self.assertEqual(self._stops(), []); self.assertFalse(L.trades[0].get("be_moved"))
        self.api.orders[t["link"] + "-tp1"].update(orderStatus="Filled")
        with mk_ledger(self.tmp) as L:
            n, acts = S.run_manage(self.api, L, False)
            self.assertEqual(self._stops(), ["0.2009"]); self.assertTrue(L.trades[0]["be_moved"]); self.assertEqual(L.trades[0]["be_price"], "0.2009")
        self.assertTrue(any("TP1 filled -> stop moved to fee-inclusive break-even 0.2009" in a for a in acts), acts)
    def test_manage_short_moves_to_fee_be(self):
        t = self._open("danny", GRASS_3051)
        avg = D(self.api.pos["GRASSUSDT"]["avgPrice"]); self.api.last["GRASSUSDT"] = D("0.3037")
        with mk_ledger(self.tmp) as L:
            S.run_manage(self.api, L, False); self.assertTrue(L.trades[0]["be_moved"])
        self.assertEqual(self._stops(), [S.fmt(S.fee_breakeven(avg, False, D("0.0001")))])   # 21 Dec: danny -> fee-inclusive BE after TP1
    def test_fallback_to_bare_entry_long(self):
        t = self._open("daniel", JUP); self.api.last["JUPUSDT"] = D("0.2007")   # between bare 0.2005 and fee BE 0.2009
        with mk_ledger(self.tmp) as L: n, acts = S.run_manage(self.api, L, False); self.assertTrue(L.trades[0]["be_moved"])
        self.assertEqual(self._stops(), ["0.2005"])   # 30 Dec: daniel falls back to bare entry after TP1 only when fee BE is invalid
        self.assertTrue(any("falling back to bare entry" in a for a in acts), acts)
    def test_fallback_to_bare_entry_short(self):
        t = self._open("danny", GRASS_3051)
        avg = D(self.api.pos["GRASSUSDT"]["avgPrice"]); self.api.last["GRASSUSDT"] = avg - D("0.0002")   # between fee BE and bare entry
        with mk_ledger(self.tmp) as L: n, acts = S.run_manage(self.api, L, False); self.assertTrue(L.trades[0]["be_moved"])
        self.assertEqual(self._stops(), [S.fmt(S.round_tick(avg, D("0.0001")))])   # 16 Dec: danny -> bare entry after TP2
    def test_keep_stop_when_even_bare_entry_invalid(self):
        t = self._open("daniel", JUP)   # last stays 0.2005 = entry
        with mk_ledger(self.tmp) as L:
            n, acts = S.run_manage(self.api, L, False); self.assertFalse(L.trades[0]["be_moved"])
        self.assertEqual(self._stops(), []); self.assertTrue(any("keeping current stop" in a for a in acts), acts)
        self.api.last["JUPUSDT"] = D("0.2030")   # price recovers -> next run applies the fee BE
        with mk_ledger(self.tmp) as L: S.run_manage(self.api, L, False); self.assertTrue(L.trades[0]["be_moved"])
        self.assertEqual(self._stops(), ["0.2009"])   # 30 Dec: daniel -> fee-inclusive BE after TP1
    def test_plan_text_describes_fee_be(self):
        with mk_ledger(self.tmp) as L: p = S.build_plan(self.api, "daniel", JUP, L)
        self.assertNotIn("after_TP2_fills", p["orders"])
        self.assertIn("fee-inclusive break-even", p["orders"]["after_TP1_fills"]["stopLoss"])   # 30 Dec: Daniel moves to fee BE after TP1

    def _daniel_short(self):
        self.api.last["JUPUSDT"] = D("0.20015")
        short = "Монета: JUP SHORT X25\nЦена входа: 0.2011\nТэйки: 0.1970 0.1950 0.1900\nСтоп: 0.2080\nВходим на 10$"
        t = self._open("daniel", short, upto_tp2=False)
        self.api.pos["JUPUSDT"]["avgPrice"] = "0.20015"
        return t
    def test_daniel_short_moves_to_fee_be_after_tp1(self):
        t = self._daniel_short(); self.api.last["JUPUSDT"] = D("0.1980")
        with mk_ledger(self.tmp) as L:
            S.run_manage(self.api, L, True)
            self.assertEqual(self._stops(), []); self.assertFalse(L.trades[0].get("be_moved"))
            S.run_manage(self.api, L, False); self.assertTrue(L.trades[0]["be_moved"])
            S.run_manage(self.api, L, False)
        # 0.20015 * (1 - 0.0011 - 0.0005) = 0.19982976 -> rounded down to 0.1998
        self.assertEqual(self._stops(), ["0.1998"]); self.assertNotEqual(self.api.orders[t["link"] + "-tp2"]["orderStatus"], "Filled")
    def test_daniel_short_fallback_to_bare_entry_after_tp1(self):
        self._daniel_short(); self.api.last["JUPUSDT"] = D("0.1999")   # between fee BE 0.1998 and bare entry
        with mk_ledger(self.tmp) as L:
            n, acts = S.run_manage(self.api, L, False); self.assertTrue(L.trades[0]["be_moved"])
        self.assertEqual(self._stops(), [S.fmt(S.round_tick(D("0.20015"), D("0.0001")))])
        self.assertTrue(any("falling back to bare entry" in a for a in acts), acts)
    def test_daniel_short_keeps_stop_when_even_bare_entry_invalid(self):
        self._daniel_short(); self.api.last["JUPUSDT"] = D("0.2010")
        with mk_ledger(self.tmp) as L:
            n, acts = S.run_manage(self.api, L, False); self.assertFalse(L.trades[0]["be_moved"])
            self.assertEqual(self._stops(), [])
            self.api.last["JUPUSDT"] = D("0.1980")
            S.run_manage(self.api, L, False); self.assertTrue(L.trades[0]["be_moved"])
        self.assertEqual(self._stops(), ["0.1998"])
    def test_other_channels_still_move_to_fee_be_after_tp1(self):
        for ch in ("danny", "whale"):
            with self.subTest(channel=ch):
                self.setUp()
                text = JUP if ch == "danny" else "LONG $JUP\nEntry: 0.2005\nTP1: 0.2030\nTP2: 0.2050\nTP3: 0.2121\nSL: 0.1942"
                self._open(ch, text, upto_tp2=False); self.api.last["JUPUSDT"] = D("0.2030")
                with mk_ledger(self.tmp) as L:
                    avg = D(self.api.pos["JUPUSDT"]["avgPrice"])
                    S.run_manage(self.api, L, False); self.assertTrue(L.trades[0]["be_moved"])
                self.assertEqual(self._stops(), [S.fmt(S.fee_breakeven(avg, True, D("0.0001")))])


class TestWhaleCap17Dec(unittest.TestCase):
    WH = TestPlanExec.WH if "TestPlanExec" in globals() else None
    def setUp(self):
        self.api = Mock(); self.tmp = tempfile.mkdtemp(); self.L = mk_ledger(self.tmp)
        self.api.inst["INJUSDT"] = raw_inst("INJUSDT", "0.001", "0.1", "0.1"); self.api.inst["SKHYNIXUSDT"] = raw_inst("SKHYNIXUSDT", "0.01", "0.001", "0.001")
        self.api.last["INJUSDT"] = D("4.80"); self.api.last["SKHYNIXUSDT"] = D("912")
    def add_inj_danny(self, be=False):
        self.L.trades.append({"id": "inj", "channel": "danny", "status": "open", "risk_usd": "90", "symbol": "INJUSDT", "side": "Buy", "stop": "4.484", "filled_qty": "314.4", "be_moved": be})
        self.api.pos["INJUSDT"] = {"symbol": "INJUSDT", "positionIdx": 0, "size": "314.4", "avgPrice": "4.770", "stopLoss": "4.484", "leverage": "25", "tradeMode": 0}
    def add_whale_sk(self, stop, size="0.487", filled="0.487"):
        self.L.trades.append({"id": "sk", "channel": "whale", "status": "open", "risk_usd": "11.7", "symbol": "SKHYNIXUSDT", "side": "Buy", "stop": "886.42", "filled_qty": filled, "be_moved": False})
        self.api.pos["SKHYNIXUSDT"] = {"symbol": "SKHYNIXUSDT", "positionIdx": 0, "size": size, "avgPrice": "910.17", "stopLoss": stop, "leverage": "7", "tradeMode": 0}
    def plan(self): return S.build_plan(self.api, "whale", TestPlanExec.WH, self.L)
    def test_danny_inj_does_not_block_whale(self):
        self.add_inj_danny()
        p = self.plan(); self.assertFalse([r for r in p["refusals"] if "6%" in r]); self.assertEqual(p["open_risk"]["current_usd"], "89.92")   # 21 Dec: 10% total cap counts Danny
        self.assertGreater(self.L.open_risk(), 0)  # still visible in the all-channel number
    def test_whale_at_breakeven_counts_zero(self):
        self.add_whale_sk("911.20")   # stop above avg 910.17 on a long = fee BE
        tot, det, src = S.whale_open_risk(self.api, self.L); self.assertEqual(tot, 0); self.assertIn("at/past entry", det[0]["how"])
        self.add_whale_sk("910.17"); self.L.trades.pop(0)
        self.assertEqual(S.whale_open_risk(self.api, self.L)[0], 0)   # exactly at entry -> 0
    def test_short_at_breakeven_zero(self):
        self.L.trades.append({"id": "sh", "channel": "whale", "status": "open", "risk_usd": "9", "symbol": "SKHYNIXUSDT", "side": "Sell", "stop": "930", "filled_qty": "0.5"})
        self.api.pos["SKHYNIXUSDT"] = {"symbol": "SKHYNIXUSDT", "positionIdx": 0, "size": "0.5", "avgPrice": "910", "stopLoss": "909", "tradeMode": 0}
        self.assertEqual(S.whale_open_risk(self.api, self.L)[0], 0)
        self.api.pos["SKHYNIXUSDT"]["stopLoss"] = "930"; self.assertEqual(S.whale_open_risk(self.api, self.L)[0], D("10"))
    def test_active_whale_stop_enforces_cap(self):
        self.add_whale_sk("886.42")
        tot = S.whale_open_risk(self.api, self.L)[0]; self.assertEqual(tot, D("0.487") * (D("910.17") - D("886.42")))   # 11.57
        p = self.plan(); self.assertFalse(p["refusals"])          # 11.57 + ~12.4 < 25.02
        self.add_inj_danny(); self.assertTrue(any("10% portfolio cap" in r for r in self.plan()["refusals"]))   # 21 Dec: Danny counts toward the 10% total cap
        self.L.trades.append({"id": "w2", "channel": "whale", "status": "open", "risk_usd": "5", "symbol": "XAUUSDT", "side": "Buy", "stop": "4000", "filled_qty": "0.005"})
        self.api.pos["XAUUSDT"] = {"symbol": "XAUUSDT", "positionIdx": 0, "size": "0.005", "avgPrice": "4100", "stopLoss": "4000", "tradeMode": 0}   # $0.50 live risk
        self.assertTrue(any("10% portfolio cap" in r for r in self.plan()["refusals"]))   # Danny INJ ($90 risk) still open -> 10% total cap refuses
        self.api.pos["XAUUSDT"]["size"] = "0.01"; self.L.trades[-1]["filled_qty"] = "0.01"   # $1 -> 25.07 > 25.02
        p6 = self.plan(); self.assertTrue(p6["refusals"] or "clamped_to_headroom_usd" in p6["sizing"])   # cap enforced by refusal or headroom clamp
    def test_partial_tp_reduces_risk_and_manual_add_ignored(self):
        self.add_whale_sk("886.42", size="0.341")   # after TP1 (30%) only 0.341 left
        self.assertEqual(S.whale_open_risk(self.api, self.L)[0], D("0.341") * D("23.75"))
        self.api.pos["SKHYNIXUSDT"]["size"] = "1.487"   # user added 1 manually on the same symbol
        self.assertEqual(S.whale_open_risk(self.api, self.L)[0], D("0.487") * D("23.75"))
    def test_fallback_to_ledger_when_positions_fail(self):
        self.add_whale_sk("911.20"); self.add_inj_danny()
        def boom(symbol=None): raise RuntimeError("timeout")
        self.api.positions = boom
        tot, det, src = S.whale_open_risk(self.api, self.L); self.assertEqual((tot, src), (D("11.7"), "ledger"))
    def test_no_position_counts_zero(self):
        self.add_whale_sk("886.42"); del self.api.pos["SKHYNIXUSDT"]
        self.assertEqual(S.whale_open_risk(self.api, self.L)[0], 0)

if __name__ == "__main__":
    unittest.main(verbosity=2)


JTO_DANNY = "Монета: JTO LONG Х25 \n\n🔵Цена входа: 0.1529\n\n✅Тэйки: 0.1545 0.1565 0.1626\n\n🛑Стоп: 0.1445\n\nВходим на 90$\n🏦Банк: 861.56$"

class TestDannyTenPct17Dec(unittest.TestCase):
    """17 Dec 2026 (Ilja): DANNY LIVE margin = 10% of Ilja's live USDT equity (posted $ ignored); daniel and whale unchanged.
    Updated 27 Dec 2026: since 21 Dec DANNY LIVE sizes at 3% USDT risk-to-stop (posted $ still ignored); Daniel mirrors posted
    margin x leverage capped at 15x and, since 27 Dec, clamped to 3% risk; Whale keeps 3% risk and its 6% Whale-only cap
    (reported in whale_open_risk; open_risk is the 10% all-channel cap since 21 Dec)."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.api = Mock(); self.L = mk_ledger(self.tmp); self.L.load()
        self.api.inst["JTOUSDT"] = raw_inst("JTOUSDT", "0.00001", "0.1", "0.1", "5", "50"); self.api.last["JTOUSDT"] = D("0.1536")
        self.api.inst["APTUSDT"] = raw_inst("APTUSDT", "0.0001", "0.01", "0.01", "5", "50"); self.api.last["APTUSDT"] = D("0.338")
        self.api.bal = {"equity": D("8170"), "usdt_equity": D("390.88"), "available": D("360")}
    def test_danny_uses_ten_pct_of_usdt_equity_regardless_of_posted_amount(self):
        margin = D("0.10") * D("390.88"); target = margin * 25
        for posted in ("90", "200", None):
            t = JTO_DANNY if posted == "90" else (JTO_DANNY.replace("Входим на 90$", "Входим на %s$" % posted) if posted else JTO_DANNY.replace("Входим на 90$\n", ""))
            p = S.build_plan(self.api, "danny", t, self.L); c = p["_ctx"]; z = p["sizing"]
            self.assertEqual(z["mode"], "risk-based"); self.assertEqual(z["risk_pct"], "3")   # 21 Dec: danny 3% risk-to-stop
            self.assertEqual(z["posted_margin_usd"], posted)
            self.assertLessEqual(D(z["risk_usd"]), D("390.88") * D("0.03") + D("0.01"))   # risk_usd shown rounded to cents
            self.assertEqual(c["qty"], S.build_plan(self.api, "danny", JTO_DANNY, self.L)["_ctx"]["qty"])   # posted $ ignored
            self.assertEqual(z["posted_leverage"], 25)
        self.assertIsNone(S.parse_signal("danny", JTO_DANNY.replace("Входим на 90$\n", "")).get("margin_usd"))
    def test_danny_keeps_safety_leverage_lowering(self):
        p = S.build_plan(self.api, "danny", JTO_DANNY, self.L); c = p["_ctx"]
        self.assertLess(c["lev"], 25); self.assertTrue(S.stop_safe_at(c["lev"], abs(D("0.1536") - D("0.1445")) / D("0.1536")))
        self.assertEqual(p["orders"]["entry"]["orderType"], "Market"); self.assertEqual(len(p["orders"]["take_profits_after_fill"]), 3)
    def test_danny_uses_usdt_equity_even_with_account_basis(self):
        p = S.build_plan(self.api, "danny", JTO_DANNY, self.L)   # default basis
        self.assertEqual(p["equity_basis"], "usdt")   # default basis is USDT equity
        self.assertEqual(p["sizing"]["target_risk_usd"], S.fmt((D("390.88") * D("0.03")).quantize(D("0.01"))))   # 3% of USDT equity, not account total
    def test_danny_print_shows_ten_pct(self):
        import io, contextlib
        p = S.build_plan(self.api, "danny", JTO_DANNY, self.L); buf = io.StringIO()
        with contextlib.redirect_stdout(buf): S.print_plan(p)
        self.assertIn("SIZING  risk-based:", buf.getvalue()); self.assertIn("USDT equity $390.88", buf.getvalue())   # 21 Dec: danny 3% risk
    def test_daniel_still_exact_posted_margin(self):
        apt = "Монета: APT LONG Х25 \n\n🔵Цена входа: 0.3370\n\n✅Тэйки: 0.3402 0.3436 0.3554\n\n🛑Стоп: 0.3254\n\nВходим на 12$\n🏦Банк: 136.5$"
        p = S.build_plan(self.api, "daniel", apt, self.L); c = p["_ctx"]; z = p["sizing"]
        self.assertEqual(z["mode"], "fixed margin"); self.assertEqual(z["margin_usd"], "12")
        n = c["qty"] * D("0.338"); self.assertLessEqual(n, D("180")); self.assertGreater(n + D("0.01") * D("0.338"), D("180"))   # $12 x 15 (universal 15x cap, 21 Dec); risk $7.25 < 3% cap
        self.assertLessEqual(D(z["risk_usd"]), D(z["risk_cap_usd"]))
        with self.assertRaises(S.Refuse): S.parse_signal("daniel", apt.replace("Входим на 12$\n", ""))   # daniel still requires the $ amount
    def test_whale_still_3pct_risk_and_6pct_cap(self):
        p = S.build_plan(self.api, "whale", TestPlanExec.WH, self.L)
        self.assertEqual(p["sizing"]["mode"], "risk-based"); self.assertEqual(p["sizing"]["risk_pct"], "3")
        self.assertLessEqual(p["_ctx"]["risk"], D("390.88") * D("0.03"))
        self.assertEqual(p["whale_open_risk"]["cap_usd"], S.fmt((D("390.88") * D("0.06")).quantize(D("0.01"))))   # 6% Whale-only cap
        self.assertEqual(p["whale_open_risk"]["scope"], "whale only (6% cap)")
        self.assertEqual(p["open_risk"]["cap_usd"], S.fmt((D("390.88") * D("0.10")).quantize(D("0.01"))))   # 21 Dec: 10% all-channel cap
