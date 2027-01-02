"""Rooktest zonder netwerk: Deribit wordt vervangen door synthetische candles."""
import math
import os
import random
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.update(DATA_DIR=tempfile.mkdtemp(), UI_PASSWORD="testwachtwoord123",
                  MODE="dry", SCANNER_LOOP="false", AUTO_RESUME="false")

import deribit  # noqa: E402

random.seed(3)
C, p, t = [], 90000.0, int(time.time() * 1000) - 400 * 300000
for i in range(400):
    o = p
    c = o * (1 + 0.0004 * math.sin(i / 60) + random.gauss(0, 0.0018))
    C.append({"t": t, "o": o, "h": max(o, c) * 1.0008, "l": min(o, c) * 0.9992, "c": c, "v": 1})
    p, t = c, t + 300000
deribit.Deribit.candles = lambda self, *a, **k: C

import backtest  # noqa: E402
import server  # noqa: E402
from strategy import Params  # noqa: E402


def test_backtest_runs():
    r = backtest.run(C, Params())
    assert set(r) >= {"trades", "netto_%", "max_drawdown_%"}


def test_engine_paper_steps():
    for n in range(260, 400):
        deribit.Deribit.candles = lambda self, *a, n=n, **k: C[:n]
        server.engine.step(force=True)
    assert server.engine.st["equity_usd"] is not None


def test_api_auth_csrf_and_limits():
    cl = server.app.test_client()
    assert cl.get("/api/status").status_code == 401
    cl.post("/login", data={"pw": "testwachtwoord123"})
    csrf = cl.get("/api/status").get_json()["csrf"]
    assert cl.post("/api/start").status_code == 403
    r = cl.post("/api/settings", json={"risk": {"risk_pct": 50}}, headers={"X-CSRF": csrf}).get_json()
    assert r["risk"]["risk_pct"] <= 10
    assert cl.post("/api/panic", headers={"X-CSRF": csrf}).get_json()["ok"]


def test_auth_json_overrides_env():
    import auth
    auth.set_password("Ab$cd!ef#12xyz")
    try:
        cl = server.app.test_client()
        r = cl.post("/login", data={"pw": "testwachtwoord123"})
        assert "e=fout" in r.headers["Location"]
        r = cl.post("/login", data={"pw": "Ab$cd!ef#12xyz"})
        assert r.headers["Location"] == "/"
    finally:
        os.remove(auth.AUTH_FILE)


def test_cookie_secure_auto():
    cl = server.app.test_client()
    r = cl.post("/login", data={"pw": "testwachtwoord123"})
    assert "Secure" not in r.headers["Set-Cookie"]          # http://NAS-IP
    r = cl.post("/login", data={"pw": "testwachtwoord123"},
                headers={"X-Forwarded-Proto": "https"})      # via cloudflared
    assert "Secure" in r.headers["Set-Cookie"]


def test_no_cache_headers():
    r = server.app.test_client().get("/")
    assert "no-store" in r.headers["Cache-Control"]


def test_all_strategies_backtest():
    import strategies
    for name in strategies.STRATEGIES:
        r = backtest.run(C, strategies.make_params(name, {}), strategy=name)
        assert r["trades"] >= 0


def login():
    cl = server.app.test_client()
    cl.post("/login", data={"pw": "testwachtwoord123"})
    return cl, cl.get("/api/status").get_json()["csrf"]


def run_steps(a=260, b=400):
    for n in range(a, b):
        deribit.Deribit.candles = lambda self, *a, n=n, **k: C[:n]
        server.engine.step(force=True)


def test_modes_and_reset_pnl():
    cl, csrf = login()
    j = cl.get("/api/status").get_json()
    assert {s["id"] for s in j["strategies"]} >= {"trend_pullback", "vwap_reversion", "bb_squeeze", "mrc", "rsi2", "bb_fade", "ny_orb"}
    r = cl.post("/api/settings", json={"modes": {"bb_squeeze": "handelen", "ny_orb": "uit", "x": "handelen"},
                                       "params": {"bb_squeeze": {"tp_r": 3}}}, headers={"X-CSRF": csrf}).get_json()
    assert r["modes"]["bb_squeeze"] == "handelen" and r["modes"]["ny_orb"] == "uit" and "x" not in r["modes"]
    assert r["params"]["bb_squeeze"]["tp_r"] == 3
    run_steps(300, 400)
    server.engine.paper_eq = 10_123.0
    assert cl.post("/api/reset-pnl", json={}, headers={"X-CSRF": csrf}).get_json()["ok"]
    st = cl.get("/api/status").get_json()["status"]
    assert st["pnl_total_usd"] == 0 and st["equity_usd"] == 10_000.0 and st["pnl_since"]
    assert server.engine.virtual == {}


def test_old_settings_formats_migrate():
    import json
    import engine
    json.dump({"risk": {"risk_pct": 1}, "strategy": {"tp_atr": 3.3}}, open(engine.SETTINGS_FILE, "w"))
    server.engine.load_settings()
    assert server.engine.settings["params"]["trend_pullback"]["tp_atr"] == 3.3
    assert server.engine.settings["modes"]["trend_pullback"] == "handelen"
    json.dump({"active": "ny_orb", "params": {}}, open(engine.SETTINGS_FILE, "w"))
    server.engine.load_settings()
    m = server.engine.settings["modes"]
    assert m["ny_orb"] == "handelen" and m["trend_pullback"] == "signaal"


def test_virtual_per_strategy_and_signals():
    import engine
    server.engine.reset_pnl()
    server.engine.save_settings({"modes": {k: "signaal" for k in engine.strategies.STRATEGIES} | {"trend_pullback": "handelen"}})
    run_steps()
    stats = {x["id"]: x for x in engine.strategy_stats(server.engine.state["baseline_usd"])}
    sigs = engine.read_signals()
    assert sigs, "er moeten signalen gelogd zijn"
    assert any(x["actie"].startswith("enkel signaal") for x in sigs)
    assert stats["trend_pullback"]["echt"]["trades"] >= 1
    virt_trades = sum((x["virtueel"] or {}).get("trades", 0) for x in stats.values())
    assert virt_trades >= 2
    # echte trades kwamen enkel van de strategie op 'handelen'
    assert {r["strategie"] for r in engine.read_trades() if r["actie"] == "entry"} == {"trend_pullback"}


def test_tick_and_forming():
    server.engine.st["running"] = True
    deribit.Deribit.candles = lambda self, *a, **k: C
    server.engine.tick()
    assert server.engine.st["last_tick"]
    server.engine.st["running"] = False


def test_live_exit_detection_and_btc_pnl(monkeypatch):
    """Testnet-flow met nep-API: entry, positie verdwijnt (SL/TP op Deribit), exit + PnL in journaal."""
    import engine
    import strategies

    class FakeApi:
        def __init__(self):
            self.size, self.eq_btc = 0, 1.0
        def candles(self, *a, **k): return C
        def equity_btc(self): return self.eq_btc
        def position(self, inst): return self.size, (C[-1]["c"] if self.size else 0)
        def open_orders(self, inst): return []
        def cancel_all(self, inst): pass
        def market(self, side, inst, amount, **k): self.size = amount if side == "buy" else -amount
        def stop_market(self, *a, **k): pass
        def limit(self, *a, **k): pass

    monkeypatch.setattr(engine, "MODE", "testnet")
    e = server.engine
    api = FakeApi()
    monkeypatch.setattr(e, "api", api)
    monkeypatch.setattr(e, "market", api)
    e.state, e.virtual, e.paper = {}, {}, None
    e.day_start_u = None
    e.save_settings({"modes": {k: "uit" for k in strategies.STRATEGIES} | {"trend_pullback": "handelen"}})
    e.refresh_market(); e.refresh_account()
    monkeypatch.setitem(strategies.STRATEGIES["trend_pullback"], "signal",
                        lambda c, i, n, p: {"side": "buy", "sl": c[-1]["c"] * 0.99, "tp": c[-1]["c"] * 1.02})
    e.st["trades_today"] = 0; e.st["halted_today"] = False
    realized_before = e.st.get("pnl_realized_total", 0)
    e.step(force=True)
    assert e.state["open_trade"] and api.size > 0
    api.size, api.eq_btc = 0, 1.002     # Deribit sluit via TP: +0.002 BTC
    e.refresh_account()
    assert e.state["open_trade"] is None
    last = engine.read_trades(1)[0]
    assert last["actie"] == "exit" and last["reden"] == "TP"
    assert abs(float(last["pnl_usd"]) - 0.002 * C[-1]["c"]) < 1
    before = e.st["pnl_total_usd"]
    assert abs(before - realized_before - float(last["pnl_usd"])) < 0.01   # echte PnL = gerealiseerde trades
    e.st["price"] *= 1.10                # koers stijgt zonder positie -> echte PnL blijft gelijk
    e.refresh_account()
    assert abs(e.st["pnl_total_usd"] - before) < 0.01


def test_chart_payload():
    cl, _ = login()
    deribit.Deribit.candles = lambda self, *a, **k: C
    server.engine.tick()
    d = cl.get("/api/chart").get_json()
    assert len(d["candles"]) == len(C) and set(d["overlays"]) == {"trend_pullback", "vwap_reversion", "bb_squeeze", "mrc", "rsi2", "bb_fade", "ny_orb"}
    assert all(m["time"] <= d["candles"][-1]["time"] for m in d["markers"])
    assert cl.get("/static/vendor/lightweight-charts.standalone.production.js").status_code == 200


def _wait(cl, path, key="running", n=200):
    for _ in range(n):
        j = cl.get(path).get_json()
        if not j.get(key) and not j.get("job", {}).get("running"):
            return j
        threading.Event().wait(0.05)   # time.sleep wordt in sommige tests weggepatcht
    raise AssertionError("timeout")


def test_backtest_timeframes_modes_and_trades(monkeypatch):
    import backtest as bt
    cl, csrf = login()
    deribit.Deribit.candles = lambda self, *a, **k: C
    monkeypatch.setattr(bt.time, "sleep", lambda s: None)
    for tf, mode in (("15", "apart"), ("60", "samen")):
        r = cl.post("/api/backtest", json={"tf": tf, "days": 3, "mode": mode,
                                           "strategies": ["trend_pullback", "bb_squeeze"]}, headers={"X-CSRF": csrf})
        assert r.status_code == 200, r.get_json()
        res = _wait(cl, "/api/backtest")
        assert res["error"] is None, res["error"]
        out = res["result"]
        assert out["tf"] == tf and out["mode"] == mode
        assert len(out["rijen"]) == (2 if mode == "apart" else 1)
        assert sum(x["volledig"]["trades"] for x in out["rijen"]) == len(out["trades"])
    assert cl.post("/api/backtest", json={"tf": "7"}, headers={"X-CSRF": csrf}).status_code == 400


def test_crypto_ed_import_override_analyse_backtest(monkeypatch):
    import backtest as bt
    from datetime import datetime as dt, timezone as tz
    cl, csrf = login()
    deribit.Deribit.candles = lambda self, *a, **k: C
    monkeypatch.setattr(bt.time, "sleep", lambda s: None)
    lines = []
    for k, i in enumerate(range(150, 390, 30)):
        d = dt.fromtimestamp(C[i]["t"] / 1000 + 60, tz=tz.utc).strftime("%Y-%m-%d %H:%M")
        side = "long" if k % 2 else "short"
        lines.append(f"{d} $BTC {side} op {C[i]['c']:.0f}, SL {C[i]['c'] * (0.99 if k % 2 else 1.01):.0f}")
    lines.append(f"{dt.now(tz.utc):%Y-%m-%d %H:%M} gm allemaal, koffie")
    r = cl.post("/api/tweets/import", json={"text": "\n".join(lines)}, headers={"X-CSRF": csrf}).get_json()
    assert r["nieuw"] == len(lines)
    d = cl.get("/api/tweets?days=3650").get_json()
    usable = [c for c in d["calls"] if c["gebruik"]]
    assert len(usable) == 8
    cl.post("/api/tweets/override", json={"id": usable[0]["id"], "value": "skip"}, headers={"X-CSRF": csrf})
    d = cl.get("/api/tweets?days=3650").get_json()
    assert len([c for c in d["calls"] if c["gebruik"]]) == 7
    cl.post("/api/tweets/analyse", json={"days": 3650}, headers={"X-CSRF": csrf})
    d = _wait(cl, "/api/tweets?days=3650", key="_")
    assert d["analyse"] and d["analyse"]["longs"] + d["analyse"]["shorts"] == 7
    r = cl.post("/api/backtest", json={"tf": "5", "days": 3, "mode": "apart", "strategies": [], "crypto_ed": True},
                headers={"X-CSRF": csrf})
    res = _wait(cl, "/api/backtest")
    assert res["error"] is None, res["error"]
    assert res["result"]["rijen"][0]["id"] == "crypto_ed" and res["result"]["crypto_ed_calls"] == 7
    assert res["result"]["rijen"][0]["volledig"]["trades"] >= 1


def test_tweet_parser():
    import tweets
    p = tweets.parse({"text": "$BTC long gepakt op 68.400, SL 67.200, TP 71k"})
    assert (p["side"], p["entry"], p["sl"], p["tp"]) == ("buy", 68400, 67200, 71000)
    p = tweets.parse({"text": "Bitcoin bearish, short vanaf 69,5k stop 70.3k target 66000"})
    assert (p["side"], p["entry"], p["sl"], p["tp"]) == ("sell", 69500, 70300, 66000)
    assert tweets.parse({"text": "$ETH long op 2450"})["zekerheid"] == 0


def test_mrc_signals_sane():
    import strategies
    p = strategies.make_params("mrc", {})
    ind = strategies.mrc_prepare(C, p)
    for i in range(len(C)):
        s = strategies.mrc_signal(C, ind, i, p)
        if s:
            c = C[i]["c"]
            assert (s["sl"] < c < s["tp"]) if s["side"] == "buy" else (s["tp"] < c < s["sl"])
    assert ind["lo2"][-1] < ind["lo1"][-1] < ind["mean"][-1] < ind["up1"][-1] < ind["up2"][-1]


def test_icons_and_manifest():
    cl = server.app.test_client()
    for f in ("icon.svg", "icon-192.png", "apple-touch-icon.png", "manifest.webmanifest"):
        assert cl.get(f"/static/{f}").status_code == 200


def test_virtual_safety_close_beyond_sl():
    e = server.engine
    deribit.Deribit.candles = lambda self, *a, **k: C
    px = C[-1]["c"]
    # virtuele long met stop BOVEN de huidige prijs (bv. gemist door herstart) -> moet sluiten
    e.virtual["ny_orb"] = {"side": "buy", "entry": px * 1.01, "sl": px * 1.005, "tp": px * 1.03, "size": 3000,
                           "entry_time": time.time(), "entry_candle": C[-1]["t"] + 10**9}
    e.tick()
    assert "ny_orb" not in e.virtual


def test_manual_take_offer(monkeypatch):
    import strategies
    e = server.engine
    deribit.Deribit.candles = lambda self, *a, **k: C
    e.reset_pnl()
    e.offers = {}
    e.save_settings({"modes": {k: "uit" for k in strategies.STRATEGIES} | {"mrc": "signaal"}})
    monkeypatch.setitem(strategies.STRATEGIES["mrc"], "signal",
                        lambda c, i, n, p: {"side": "buy", "sl": c[-1]["c"] * 0.99, "tp": c[-1]["c"] * 1.02})
    e.st["trades_today"] = 0; e.st["halted_today"] = False
    e.step(force=True)
    assert not e.paper, "signaal-modus mag niet zelf handelen"
    cl, csrf = login()
    offers = cl.get("/api/status").get_json()["status"]["offers"]
    assert len(offers) == 1 and offers[0]["probleem"] is None
    oid = offers[0]["id"]
    r = cl.post("/api/offers/take", json={"id": oid}, headers={"X-CSRF": csrf})
    assert r.status_code == 200, r.get_json()
    assert e.paper and e.state["open_trade"]["label"].endswith("(handmatig)")
    assert oid in cl.get("/api/status").get_json()["status"]["taken_offers"]
    # tweede keer kan niet meer
    assert cl.post("/api/offers/take", json={"id": oid}, headers={"X-CSRF": csrf}).status_code == 400
    # nieuw signaal terwijl positie open: geen aanbod
    e.step(force=True)
    assert all(o["probleem"] for o in e.offers_view()) or not e.offers
    e.flatten("test")


def test_timeframe_per_strategy(monkeypatch):
    import engine
    import strategies
    e = server.engine
    deribit.Deribit.candles = lambda self, *a, **k: C
    r = e.save_settings({"tf": {"mrc": "60", "bb_squeeze": "7"}})
    assert r["tf"]["mrc"] == "60" and r["tf"]["bb_squeeze"] == "5"   # ongeldige tf -> 5m
    e.save_settings({"modes": {k: "uit" for k in strategies.STRATEGIES} | {"mrc": "signaal", "trend_pullback": "signaal"},
                     "tf": {"trend_pullback": "5"}})
    seen = []
    for sid in ("mrc", "trend_pullback"):
        monkeypatch.setitem(strategies.STRATEGIES[sid], "signal", lambda c, i, n, p, sid=sid: seen.append(sid))
    e.last_eval = {}
    # 12:05 UTC: 5m-candle sloot, 1u-candle niet
    monkeypatch.setattr(engine.time, "time", lambda: 1_800_000_000 - 1_800_000_000 % 3600 + 300 + 5)
    e._step()
    assert seen == ["trend_pullback"]


def test_testnet_orders_use_percent_distance(monkeypatch):
    import engine
    import strategies

    class FakeApi:
        size, avg = 0, 0
        def candles(self, *a, **k): return C
        def equity_btc(self): return 1.0
        def position(self, inst): return self.size, self.avg
        def open_orders(self, inst): return []
        def cancel_all(self, inst): pass
        def market(self, side, inst, amount, **k): self.size, self.avg = amount, 50_000.0   # testnet-koers wijkt af
        def stop_market(self, side, inst, amount, trigger): self.sl = trigger
        def limit(self, side, inst, amount, price, **k): self.tp = price

    monkeypatch.setattr(engine, "MODE", "testnet")
    e = server.engine
    api = FakeApi()
    monkeypatch.setattr(e, "api", api)
    e.state, e.virtual, e.paper = {}, {}, None
    e.refresh_market(); e.refresh_account()
    px = e.st["price"]
    e.st["trades_today"] = 0; e.st["halted_today"] = False
    assert e._enter_real("mrc", {"side": "buy", "sl": px * 0.99, "tp": px * 1.02}, px, 10_000, C[-1]["t"]) is None
    assert abs(api.sl - 49_500) < 1 and abs(api.tp - 51_000) < 1     # -1% / +2% t.o.v. testnet-fill
    ot = e.state["open_trade"]
    assert abs(ot["ref_sl"] - px * 0.99) < 1 and ot["tf_min"] == e.tf_min("mrc")
    e.state["open_trade"] = None


def test_chart_timeframe():
    cl, _ = login()
    deribit.Deribit.candles = lambda self, *a, **k: C
    server.engine.tick()
    assert cl.get("/api/chart?tf=60").get_json()["tf"] == "60"
    assert cl.get("/api/chart?tf=bogus").get_json()["tf"] == "5"


def test_liquidation_guard_and_high_limits(monkeypatch):
    import engine
    e = server.engine
    monkeypatch.setattr(engine, "HARD_MAX_LEV", 100.0)
    monkeypatch.setattr(engine, "HARD_MAX_RISK", 10.0)
    monkeypatch.setattr(engine, "HARD_MAX_POS", 1e9)
    r = e.save_settings({"risk": {"max_leverage": 80, "risk_pct": 10, "max_position_usd": 1e8}})["risk"]
    assert r["max_leverage"] == 50 and r["risk_pct"] == 10          # Deribit-maximum 50x
    e.paper, e.state["open_trade"] = None, None
    px = C[-1]["c"]
    # stop op 5%: 10% risico zou 2x hefboom vragen -> mag; stop 0.2% met 50x -> liquidatie vóór stop -> verkleinen
    assert e._enter_real("mrc", {"side": "buy", "sl": px * 0.998, "tp": px * 1.01}, px, 10_000, C[-1]["t"]) is None
    lev = abs(e.paper["size"]) / 10_000
    liq = 1 / lev - engine.MAINT_MARGIN
    assert liq > 0.002, "liquidatie moet voorbij de stop liggen"
    e.flatten("test")
    e.save_settings({"risk": {"max_leverage": 3, "risk_pct": 0.5, "max_position_usd": 2000}})


def test_virtual_uses_real_equity_and_drops_stale():
    e = server.engine
    deribit.Deribit.candles = lambda self, *a, **k: C
    e.tick()
    px = e.st["price"]
    e.st["equity_usd"] = 25_000.0
    e.virtual = {}
    e._open_virtual("mrc", {"side": "buy", "sl": px * 0.99, "tp": px * 1.02}, px, C[-1]["t"])
    real, _ = e.position_usd(25_000.0, 0.01)
    assert abs(e.virtual["mrc"]["size"] - real) < 1 and e.virtual["mrc"]["eq"] == 25_000.0
    # positie op oude testnet-koers (47k terwijl markt ~90k) wordt opgeruimd
    e.virtual["vwap_reversion"] = {"side": "buy", "entry": 47_167.0, "sl": 46_000.0, "tp": 48_500.0, "size": 3000,
                                   "entry_time": time.time(), "entry_candle": C[-1]["t"], "tf_min": 5}
    e.tick()
    assert "vwap_reversion" not in e.virtual and "mrc" in e.virtual
    e.virtual = {}


def test_old_virtual_rescaled_to_equity():
    e = server.engine
    deribit.Deribit.candles = lambda self, *a, **k: C
    e.tick()
    px = e.st["price"]
    e.st["equity_usd"] = 40_000.0
    e.virtual = {"mrc": {"side": "buy", "entry": px, "sl": px * 0.99, "tp": px * 1.02, "size": 5000,
                         "entry_time": time.time(), "entry_candle": C[-1]["t"], "tf_min": 5}}
    e._update_virtuals(C, False)
    assert e.virtual["mrc"]["eq"] == 40_000.0 and abs(e.virtual["mrc"]["size"] - e.position_usd(40_000.0, 0.01)[0]) < 1
    e.virtual = {}


def test_default_risk_4_and_migration():
    import json
    import engine
    assert engine.DEFAULT_RISK["risk_pct"] == 4 and engine.HARD_MAX_RISK >= 4
    json.dump({"risk": {"risk_pct": 0.5}}, open(engine.SETTINGS_FILE, "w"))   # oude instelling
    server.engine.load_settings()
    assert server.engine.settings["risk"]["risk_pct"] == 4
    server.engine.save_settings({"risk": {"risk_pct": 3}})
    server.engine.load_settings()
    assert server.engine.settings["risk"]["risk_pct"] == 3            # daarna blijft je eigen keuze staan
    server.engine.save_settings({"risk": {"risk_pct": 0.5}})


def test_real_pnl_from_trades_and_virtual_separate():
    e = server.engine
    deribit.Deribit.candles = lambda self, *a, **k: C
    e.virtual, e.paper = {}, None
    e.state["open_trade"] = None
    e.reset_pnl()
    e.tick()
    assert e.st["pnl_total_usd"] == 0 and e.st["virt_pnl_total"] == 0
    px = e.st["price"]
    e._open_virtual("mrc", {"side": "buy", "sl": px * 0.99, "tp": px * 1.02}, px, C[-1]["t"])
    e._close_virtual("mrc", px * 1.01, "TP")
    e.tick()
    assert e.st["pnl_total_usd"] == 0, "virtuele trades tellen niet mee in de echte PnL"
    assert e.st["virt_pnl_total"] > 0 and e.st["virt_closed"] == 1
    assert e._enter_real("mrc", {"side": "buy", "sl": px * 0.99, "tp": px * 1.02}, px, 10_000, C[-1]["t"]) is None
    e._close_paper(px * 1.005, "TP")
    e.tick()
    assert e.st["pnl_total_usd"] > 0 and e.st["real_closed_total"] == 1
    assert e.st["pnl_today_usd"] == e.st["pnl_total_usd"]


def test_optimizer_endpoint_and_apply(monkeypatch):
    import backtest as bt
    import optimize
    cl, csrf = login()
    deribit.Deribit.candles = lambda self, *a, **k: C
    monkeypatch.setattr(bt.time, "sleep", lambda s: None)
    monkeypatch.setattr(optimize, "GRIDS", {"rsi2": {"rsi_low": [10], "tp_atr": [0.5, 1.0]}, "bb_fade": {"bb_std": [2.0]}})
    r = cl.post("/api/optimize", json={"tfs": ["5"], "days": 14, "min_trades": 1}, headers={"X-CSRF": csrf})
    assert r.status_code == 200, r.get_json()
    o = _wait(cl, "/api/optimize")
    assert o["error"] is None, o["error"]
    res = o["result"]
    assert res["getest"] == 3 and len(res["beste_per_strategie"]) == 2
    x = res["top"][0]
    s = cl.post("/api/optimize/apply", json={"strategie": x["strategie"], "tf": "15", "params": x["volledige_params"],
                                             "mode": "signaal"}, headers={"X-CSRF": csrf}).get_json()
    assert s["tf"][x["strategie"]] == "15" and s["modes"][x["strategie"]] == "signaal"
    for k, v in x["params"].items():
        assert s["params"][x["strategie"]][k] == v


def test_reset_settings_and_apply_all(monkeypatch):
    import backtest as bt
    import optimize
    import strategies
    cl, csrf = login()
    e = server.engine
    e.save_settings({"params": {"rsi2": {"tp_atr": 9.9}}, "tf": {"rsi2": "60"}, "modes": {"rsi2": "signaal"},
                     "risk": {"risk_pct": 1.5}})
    s = cl.post("/api/settings/reset", json={"scope": "strategies"}, headers={"X-CSRF": csrf}).get_json()
    assert s["params"]["rsi2"]["tp_atr"] == strategies.Rsi2Params().tp_atr and s["tf"]["rsi2"] == "5"
    assert s["modes"]["rsi2"] == "signaal" and s["risk"]["risk_pct"] == 1.5      # modi + risico blijven
    assert set(s["params"]) == set(strategies.STRATEGIES)
    s = cl.post("/api/settings/reset", json={"scope": "risk"}, headers={"X-CSRF": csrf}).get_json()
    assert s["risk"]["risk_pct"] == 4
    # optimizer op profit factor + alles toepassen
    deribit.Deribit.candles = lambda self, *a, **k: C
    monkeypatch.setattr(bt.time, "sleep", lambda s: None)
    monkeypatch.setattr(optimize, "GRIDS", {"rsi2": {"rsi_low": [10, 15], "tp_atr": [0.5, 1.0]}})
    cl.post("/api/optimize", json={"tfs": ["5"], "days": 14, "min_trades": 1, "min_winrate": 0, "doel": "pf"},
            headers={"X-CSRF": csrf})
    res = _wait(cl, "/api/optimize")["result"]
    assert res["criteria"]["doel"] == "pf" and res["getest"] == 4
    if res["aanbevolen"]:
        j = cl.post("/api/optimize/apply_all", json={}, headers={"X-CSRF": csrf}).get_json()
        best = res["aanbevolen"][0]
        assert j["settings"]["params"]["rsi2"]["tp_atr"] == best["params"]["tp_atr"]
    e.reset_settings("all")


def test_no_time_stop_and_manual_close():
    import dataclasses
    import strategies
    for k, v in strategies.STRATEGIES.items():
        assert "max_bars" not in {f.name for f in dataclasses.fields(v["params"])}, k
    e = server.engine
    deribit.Deribit.candles = lambda self, *a, **k: C
    e.virtual, e.paper = {}, None
    e.state["open_trade"] = None
    px = C[-1]["c"]
    e.tick()
    # virtuele positie die al 'dagen' openstaat blijft open zolang SL/TP niet geraakt is
    e.virtual["mrc"] = {"side": "buy", "entry": px, "sl": px * 0.5, "tp": px * 2, "size": 1000,
                        "entry_time": time.time() - 30 * 86400, "entry_candle": C[-1]["t"], "tf_min": 5, "eq": 10_000}
    e.st["running"] = True
    e.tick()
    assert "mrc" in e.virtual
    e.virtual = {}
    # echte (papieren) positie blijft open, en kan handmatig gesloten worden
    assert e._enter_real("mrc", {"side": "buy", "sl": px * 0.5, "tp": px * 2}, px, 10_000, C[-1]["t"]) is None
    e.state["open_trade"]["entry_time"] -= 30 * 86400
    e.tick()
    assert e.paper
    cl, csrf = login()
    assert cl.post("/api/close-position", headers={"X-CSRF": csrf}).status_code == 200
    assert not e.paper and e.state["open_trade"] is None
    assert cl.post("/api/close-position", headers={"X-CSRF": csrf}).status_code == 400
    e.st["running"] = False


def test_frontend_js_parses():
    """Vangt syntaxfouten in de inline JavaScript (zou de hele UI leeg laten)."""
    import re
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        return
    html = open(os.path.join(os.path.dirname(__file__), "..", "app", "static", "index.html")).read() + open(os.path.join(os.path.dirname(__file__), "..", "app", "static", "scanner.html")).read()
    for js in re.findall(r"<script>([\s\S]*?)</script>", html):
        r = subprocess.run([node, "-e", "new Function(require('fs').readFileSync(0,'utf8'))"], input=js,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-500:]


def test_position_detail_matches_deribit(monkeypatch):
    import engine

    class FakeApi:
        last_position = {"size": 270, "average_price": 47658.0, "mark_price": 47584.3, "size_currency": 0.0057,
                         "floating_profit_loss": -0.0000088, "initial_margin": 0.000114,
                         "estimated_liquidation_price": 32000.0, "leverage": 50}
        def equity_btc(self): return 0.0019
        def position(self, inst): return 270, 47658.0

    monkeypatch.setattr(engine, "MODE", "testnet")
    e = server.engine
    monkeypatch.setattr(e, "api", FakeApi())
    e.state["open_trade"] = {"strategy": "rsi2", "label": "RSI(2) dip-koper (handmatig)", "side": "buy", "amount": 270,
                             "entry_time": time.time(), "entry": 47658.0, "u_before": 0.0019, "tf_min": 5}
    e.st["price"] = 47600.0
    e.refresh_account()
    pd = e.st["position_detail"]
    assert pd["strategy"] == "rsi2" and pd["mark"] == 47584.3 and pd["liq"] == 32000.0
    assert abs(pd["pnl_usd"] - (-0.0000088 * 47584.3)) < 0.01          # zoals Deribit: −$0,42
    assert abs(pd["roe_pct"] - (-0.0000088 / 0.000114 * 100)) < 0.01   # −7,7% ROE
    e.state["open_trade"] = None


def test_equity_btc_in_status():
    e = server.engine
    deribit.Deribit.candles = lambda self, *a, **k: C
    e.tick()
    assert abs(e.st["equity_btc"] - e.st["equity_usd"] / e.st["price"]) < 1e-5


def test_deribit_retries_settlement(monkeypatch):
    import deribit as d

    class Resp:
        def __init__(self, data): self._d = data
        def json(self): return self._d

    calls = []

    class Sess:
        def get(self, url, **k):
            calls.append(url)
            if len(calls) < 3:
                return Resp({"error": {"code": 10041, "message": "settlement_in_progress"}})
            return Resp({"result": {"ok": True}})

    monkeypatch.setattr(d.time, "sleep", lambda s: None)
    api = d.Deribit(testnet=True)
    api.session = Sess()
    assert api._call("public/test") == {"ok": True} and len(calls) == 3
    # andere fouten worden niet herhaald
    calls.clear()
    api.session = type("S", (), {"get": lambda self, url, **k: (calls.append(1), Resp({"error": {"code": 10009, "message": "not_enough_funds"}}))[1]})()
    try:
        api._call("private/buy")
        assert False
    except d.DeribitError as e:
        assert "not_enough_funds" in str(e) and len(calls) == 1


def test_no_password_blocks_login_and_spoofed_ip_is_limited(monkeypatch):
    import auth
    cl = server.app.test_client()
    monkeypatch.setattr(auth, "source", lambda: None)
    assert cl.post("/login", data={"pw": ""}).location.endswith("e=geen") and cl.get("/api/status").status_code == 401
    monkeypatch.undo()
    server.fails.clear()
    seen = [cl.post("/login", data={"pw": "x"}, headers={"CF-Connecting-IP": f"9.9.9.{i}"}).location for i in range(22)]
    assert seen[0].endswith("e=fout") and seen[-1].endswith("e=geblokkeerd")       # wisselende header helpt niet
    server.fails.clear()
    monkeypatch.delenv("SECRET_KEY", raising=False)
    assert auth.session_key() == auth.session_key() and oct(os.stat(auth.SECRET_FILE).st_mode)[-3:] == "600"
