"""Rooktest zonder netwerk: Deribit wordt vervangen door synthetische candles."""
import math
import os
import random
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.update(DATA_DIR=tempfile.mkdtemp(), UI_PASSWORD="testwachtwoord123",
                  MODE="dry")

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
        server.engine.step()
    assert server.engine.st["equity_usd"] is not None


def test_api_auth_csrf_and_limits():
    cl = server.app.test_client()
    assert cl.get("/api/status").status_code == 401
    cl.post("/login", data={"pw": "testwachtwoord123"})
    csrf = cl.get("/api/status").get_json()["csrf"]
    assert cl.post("/api/start").status_code == 403
    r = cl.post("/api/settings", json={"risk": {"risk_pct": 50}}, headers={"X-CSRF": csrf}).get_json()
    assert r["risk"]["risk_pct"] <= 2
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


def test_switch_strategy_and_reset_pnl():
    cl = server.app.test_client()
    cl.post("/login", data={"pw": "testwachtwoord123"})
    j = cl.get("/api/status").get_json()
    csrf = j["csrf"]
    assert {s["id"] for s in j["strategies"]} >= {"trend_pullback", "vwap_reversion", "bb_squeeze", "ny_orb"}
    r = cl.post("/api/settings", json={"active": "bb_squeeze", "params": {"bb_squeeze": {"tp_r": 3}}},
                headers={"X-CSRF": csrf}).get_json()
    assert r["active"] == "bb_squeeze" and r["params"]["bb_squeeze"]["tp_r"] == 3
    for n in range(300, 400):
        deribit.Deribit.candles = lambda self, *a, n=n, **k: C[:n]
        server.engine.step()
    server.engine.paper_eq = 10_123.0
    assert cl.post("/api/reset-pnl", json={}, headers={"X-CSRF": csrf}).get_json()["ok"]
    st = cl.get("/api/status").get_json()["status"]
    assert st["pnl_total_usd"] == 0 and st["equity_usd"] == 10_000.0 and st["pnl_since"]
    assert not os.path.exists(os.path.join(os.environ["DATA_DIR"], "trades.csv"))


def test_old_settings_format_migrates():
    import json
    import engine
    json.dump({"risk": {"risk_pct": 1}, "strategy": {"tp_atr": 3.3}}, open(engine.SETTINGS_FILE, "w"))
    server.engine.load_settings()
    assert server.engine.settings["params"]["trend_pullback"]["tp_atr"] == 3.3
    assert server.engine.settings["active"] == "trend_pullback"
