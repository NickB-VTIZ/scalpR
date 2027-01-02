"""Scanner: signaal, grootte, orders (nep-Deribit), foutpaden en backtest."""
import os
import random
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_app as T  # noqa: E402  (zet omgeving + sys.path)
import deribit  # noqa: E402
import scanner as S  # noqa: E402

NAME = "SOL_USDC-PERPETUAL"
SPEC = {"instrument_name": NAME, "state": "open", "instrument_type": "linear", "min_trade_amount": 0.1,
        "tick_size": 0.01, "tick_size_steps": [], "max_leverage": 50, "underlying_type": "crypto"}


def flat(n=60, px=100.0, t0=None):
    t0 = t0 or (int(time.time() // 300) * 300_000 - n * 300_000)
    return [{"t": t0 + i * 300_000, "o": px, "h": px + .2, "l": px - .2, "c": px, "v": 10.0} for i in range(n)]


def breakout(up=True, vol=30.0):
    cs = flat()
    d = 1 if up else -1
    cs[-1].update(c=100 + .5 * d, h=100.5 if up else 100.2, l=99.8 if up else 99.5, v=vol)
    return cs


class Api:
    """Nep-Deribit met posities, orders en fills."""
    def __init__(self, cs=None):
        self.cs, self.pos, self.fills, self.orders, self.calls = cs or breakout(), {}, [], [], []
        self.fail_stop = self.timeout = False
        self.depth, self.fill_ratio = 1e6, 1.0
        self.eq, self.px = 1000.0, None
    def last(self): return self.px or self.cs[-1]["c"]
    def linear_perps(self): return {NAME: SPEC}
    def summaries(self):
        p = self.last()
        return {NAME: {"bid_price": p - .01, "ask_price": p + .01, "volume_usd": 5e8}}
    def candles(self, n, res, a=None, b=None): return [dict(c) for c in self.cs if a is None or c["t"] >= a]
    def ticker(self, n): return {"best_bid_price": self.last() - .01, "best_ask_price": self.last() + .01}
    def order_book(self, n, depth=20):
        p, a = self.last(), self.depth
        return {"asks": [[p, a]] if a else [], "bids": [[p - .01, a]] if a else [], "mark_price": p}
    acc_lev, scope = 50, "trade:read_write wallet:none account:read"
    def margins(self, n, amt, px): return {"buy": amt * px / self.acc_lev, "sell": amt * px / self.acc_lev}
    def order_state(self, oid): return self.last_order
    def balances(self): return {"USDC": self.eq, "BTC": .002}
    def usdc_account(self): return self.eq, self.eq
    def usdc_positions(self): return {k: {"instrument_name": k, "size": v, "size_currency": v, "mark_price": self.last(), "floating_profit_loss": 1.0}
                                      for k, v in self.pos.items() if v}
    def fill(self, side, n, amt, px):
        self.pos[n] = round(self.pos.get(n, 0) + (amt if side == "buy" else -amt), 8)
        self.fills.append({"direction": side, "amount": amt, "price": px, "fee": amt * px * .00035})
    def market(self, side, n, amt, **k):
        self.calls.append(("market", side, amt)); want, amt = amt, S.quantize(amt * self.fill_ratio, .1, S.ROUND_FLOOR)
        if amt: self.fill(side, n, amt, self.last())
        if self.timeout: raise deribit.DeribitError("netwerkfout")
        self.last_order = {"order_id": "1", "filled_amount": amt, "average_price": self.last() if amt else 0,
                           "order_state": "filled" if amt == want else "cancelled"}
        return {"order": {**self.last_order, "order_state": "filled" if amt == want else "open"}}
    def stop_mark(self, side, n, amt, trig, **k):
        if self.fail_stop: raise deribit.DeribitError("stop geweigerd")
        self.orders.append(("sl", side, amt, trig))
    def limit(self, side, n, amt, px, **k): self.orders.append(("tp", side, amt, px))
    def close_limit(self, n, px):
        a = self.pos[n]; q = min(abs(a), self.depth)
        assert abs(px / self.last() - 1) < .031 and (px < self.last()) == (a > 0)
        if q: self.fill("sell" if a > 0 else "buy", n, q, self.last())
        if q < abs(a): self.orders.append(("close", "sell" if a > 0 else "buy", abs(a) - q, px))
    def cancel_limits(self, n): self.orders = [o for o in self.orders if o[0] == "sl"]
    def open_orders(self, n): return [{"order_type": "stop_market" if o[0] == "sl" else "limit"} for o in self.orders]
    def cancel_all(self, n): self.orders.clear()
    def user_trades(self, n, start): return list(self.fills)


class Eng:
    def __init__(self): self.st, self.state = {"running": True, "equity_usd": 1000.0}, {}


def real(sc): return {k: p for k, p in sc.positions.items() if p["real"]}


def make(mode="testnet", cs=None, **settings):
    a = Api(cs)
    sc = S.Scanner(Eng(), tempfile.mkdtemp(), mode, api=a, market=a)
    sc.update_settings({"mode": "handelen", **settings})
    return sc, a


def brute(cs, s, i):
    n = s["lookback"]; w = cs[i - n:i]
    hi, lo, avg = max(c["h"] for c in w), min(c["l"] for c in w), sum(c["v"] for c in w) / n
    side = "buy" if cs[i]["c"] > hi else "sell" if cs[i]["c"] < lo else None
    return side, hi, lo, cs[i]["v"] / avg >= s["vol_mult"]


def walk(n, seed, t0=1_700_000_000_000 // 300_000 * 300_000):
    r, p, out = random.Random(seed), 100.0, []
    for i in range(n):
        c = p * (1 + r.gauss(0, .002))
        out.append({"t": t0 + i * 300_000, "o": p, "h": max(p, c) * (1 + abs(r.gauss(0, .0005))),
                    "l": min(p, c) * (1 - abs(r.gauss(0, .0005))), "c": c, "v": r.lognormvariate(0, .8)})
        p = c
    return out


def test_signals_match_bruteforce_and_do_not_look_ahead():
    s, cs = S.clamp({}), walk(1500, 1)
    out = S.signals(cs, s)
    assert sum(1 for x in out if x) > 50
    for i in range(24, len(cs)):
        side, hi, lo, ok = brute(cs, s, i)
        assert (out[i]["side"] if out[i] else None) == side
        if side:
            assert (out[i]["hi"], out[i]["lo"], out[i]["ok"]) == (hi, lo, ok)
    assert S.signals(cs[:700], s) == out[:700]          # latere data verandert niets aan eerdere signalen


def test_leverage_capped_at_20_and_market_limit():
    s = S.clamp({"max_leverage": 99, "risk_pct": 10, "max_position_usd": 50000, "min_stop_pct": .1})
    assert s["max_leverage"] == 20
    assert S.notional(1000, .001, s, 50) <= 20_000
    assert S.notional(1000, .001, s, 10) <= 8_000        # Deribit laat hier maar 10x toe
    assert S.notional(1000, .001, s, 50, used=19_500) <= 500
    assert S.notional(1000, .04, S.clamp({}), 50) == pytest.approx(1000)     # 4% risico, 4% stop = 1x
    for stop in (.004, .01, .03):                        # liquidatie altijd voorbij de stop
        lev = S.notional(1000, stop, s, 25) / 1000
        assert 1 / lev - .5 / 25 > stop


def test_leverage_is_shared_over_slots():
    s = S.clamp({"risk_pct": 4, "max_position_usd": 50000, "min_stop_pct": .4})
    used = 0
    for _ in range(3):                                   # 3 krappe stops passen allemaal binnen 20x totaal
        usd = S.notional(200, .004, s, 50, used, 3)
        assert usd == pytest.approx(200 * 20 / 3); used += usd
    assert used <= 200 * 20 + 1e-6
    assert S.notional(200, .004, s, 50, 0, 1) == pytest.approx(2000)    # één plek: ongewijzigd 10x


def test_daily_loss_limit_is_off_by_default_and_migrated():
    sc, a = make()
    today = S.datetime.now(S.timezone.utc).date().isoformat()
    for k in ("real", "virt"):
        sc.day[k] = {"date": today, "start": 1000, "trades": 1, "pnl": -600}
    sc.scan()
    assert set(sc.positions) == {NAME, NAME + S.VIRT} and not sc.st["halted"]
    load = lambda: S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a).settings["daily_loss_pct"]
    sc._write(sc.settings_file, {"daily_loss_pct": 10}); assert load() == 0      # oude opgeslagen grens
    sc.update_settings({"daily_loss_pct": 15}); assert load() == 15               # zelf aangezet blijft staan


def test_quantize():
    assert S.quantize(1.2349, .001, S.ROUND_FLOOR) == 1.234
    assert S.quantize(0.00000123456, 1e-8) == 0.00000123
    assert S.quantize(0.3, .1, S.ROUND_FLOOR) == 0.3
    assert S.group_of("DOGE_USDC-PERPETUAL") == "meme" and S.group_of("NEW_USDC-PERPETUAL", {"underlying_type": "equity"}) == "overig"


@pytest.mark.parametrize("up", [True, False])
def test_real_trade_places_stop_and_target_then_books_exact_pnl(up):
    sc, a = make(cs=breakout(up), max_position_usd=50000)
    sc.scan()
    p = sc.positions[NAME]
    assert p["real"] and p["side"] == ("buy" if up else "sell") and p["lev"] <= 20
    kinds = {o[0]: o for o in a.orders}
    assert set(kinds) == {"sl", "tp"} and all(o[1] == ("sell" if up else "buy") and o[2] == p["amount"] for o in a.orders)
    assert (p["sl"] < p["entry"] < p["tp"]) if up else (p["tp"] < p["entry"] < p["sl"])
    assert abs(p["usd"] * abs(p["entry"] - p["sl"]) / p["entry"] - 40) < 1.5      # 4% van $1000
    a.px = p["tp"]; a.fill("sell" if up else "buy", NAME, p["amount"], p["tp"])   # Deribit voert target uit
    sc.monitor()
    t = sc.trades[-1]
    fees = sum(f["fee"] for f in a.fills)
    assert t["reason"] == "target" and t["pnl"] == pytest.approx(p["amount"] * abs(p["tp"] - p["entry"]) - fees, abs=.01)
    assert not real(sc) and not a.orders


@pytest.mark.parametrize("flaw", ["fail_stop", "timeout"])
def test_never_leaves_position_without_stop(flaw, monkeypatch):
    monkeypatch.setattr(S.time, "sleep", lambda s: None)
    sc, a = make()
    setattr(a, flaw, True)
    sc.scan()
    assert not a.usdc_positions() and not real(sc)
    assert any(e["kind"] == "FOUT" for e in sc.events)


def test_api_error_does_not_book_phantom_exit():
    sc, a = make()
    sc.scan()
    a.usdc_positions = lambda: (_ for _ in ()).throw(deribit.DeribitError("weg"))
    sc.tick(now=299.0)
    assert NAME in sc.positions and sc.st["error"]


def test_filters_and_pause():
    sc, a = make(cs=breakout(vol=15.0)); sc.scan(); assert not real(sc)           # te weinig volume
    sc, a = make(min_volume_musd=900); sc.scan(); assert not real(sc)
    sc, a = make(); sc.update_settings({"mode": "signaal"}); sc.scan(); assert sc.positions; assert not real(sc)
    sc, a = make(); a.eq = 0.0; sc.scan(); assert not real(sc) and not a.calls
    sc, a = make(); a.cs = a.cs[:-1]; sc.scan(); assert not real(sc)              # geen verse candle
    sc, a = make(daily_loss_pct=10); sc.day["real"] = {"date": S.datetime.now(S.timezone.utc).date().isoformat(), "start": 1000, "trades": 1, "pnl": -150}
    sc.scan(); assert not real(sc) and sc.st["halted"]


def test_virtual_mode_never_sends_orders_and_survives_restart():
    sc, a = make(); sc.update_settings({"mode": "signaal"}); sc.scan()
    p = sc.positions[NAME + S.VIRT]
    assert not p["real"] and not a.calls
    again = S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a)
    assert again.positions[NAME + S.VIRT]["entry"] == p["entry"] and again.settings["mode"] == "signaal"
    nxt = p["t"] // 300_000 * 300_000 + 300_000
    a.cs = a.cs + [{"t": nxt, "o": 100, "h": 100.1, "l": p["sl"] - 1, "c": 99, "v": 5}]
    again.monitor()
    assert again.trades[-1]["reason"] == "stop" and again.bank < again.bank_start and not a.calls


def test_empty_book_is_skipped_without_order():
    sc, a = make(); a.depth = 0; sc.scan()
    assert not a.calls and not real(sc) and sc.events[-2]["kind"] == "OVERSLAAN" and "leeg" in sc.events[-2]["text"]


def test_thin_book_shrinks_position():
    sc, a = make(); a.depth = 3.0; sc.scan()
    assert sc.positions[NAME]["amount"] == 3.0


@pytest.mark.parametrize("ratio", [0, .5])
def test_unfilled_and_partial_orders(ratio):
    sc, a = make(); a.fill_ratio = ratio; sc.scan()
    if ratio:
        amt = sc.positions[NAME]["amount"]
        assert amt < a.calls[0][2] and len(a.orders) == 2 and all(o[2] == amt == a.pos[NAME] for o in a.orders)
    else:
        assert not real(sc) and not a.orders and not a.usdc_positions() and sc.events[-2]["kind"] == "OVERSLAAN"


def test_does_not_touch_manually_opened_position():
    sc, a = make(); a.pos[NAME] = 3.0
    sc.scan()
    assert not real(sc) and not a.calls and a.pos[NAME] == 3.0


def test_virtual_runs_alongside_when_testnet_book_is_empty():
    sc, a = make(); a.depth = 0; sc.scan()
    assert list(sc.positions) == [NAME + S.VIRT] and not a.calls            # echt overgeslagen, virtueel genomen
    sc, a = make(); sc.scan()
    assert set(sc.positions) == {NAME, NAME + S.VIRT} and len(a.calls) == 1  # beide naast elkaar
    sc.close(NAME + S.VIRT)
    assert list(sc.positions) == [NAME] and a.usdc_positions()               # virtueel sluiten raakt echt niet
    sc.scan(); sc.panic()
    assert not real(sc) and not a.usdc_positions()


def test_virtual_trades_while_bot_is_paused_and_after_restart():
    sc, a = make(); sc.update_settings({"mode": "signaal"}); sc.engine.st["running"] = False
    now = time.time() // 300 * 300 + 10
    sc.tick(now=now)
    assert list(sc.positions) == [NAME + S.VIRT] and not a.calls and sc.st["error"] is None
    old = sc.radar[0]["price"]; a.px = 101.0; sc.tick(now=now + 5)
    assert sc.radar[0]["price"] != old and sc.radar[0]["pos"] > 100            # radar leeft tussen de scans
    again = S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a)
    assert again.positions and again.settings["mode"] == "signaal"


def test_virtual_mirrors_every_real_trade():
    sc, a = make(virt_positions=1); sc.scan()
    assert sc.bank_start == 300 and sc.positions[NAME + S.VIRT]["mirror"]
    # virtueel vol + wachttijd: de echte trade loopt toch mee
    sc, a = make(virt_positions=1)
    sc.positions["X_USDC-PERPETUAL" + S.VIRT] = {"real": False, "side": "buy", "usd": 6000, "pnl": 0}
    sc.cool[NAME + S.VIRT] = time.time() + 999
    sc.scan()
    assert NAME in sc.positions and sc.positions[NAME + S.VIRT]["mirror"] and sc.positions[NAME + S.VIRT]["lev"] <= 20
    del sc.positions["X_USDC-PERPETUAL" + S.VIRT]
    sc.close(NAME)                                                     # zelf sluiten sluit beide
    assert not sc.positions and sorted(t["real"] for t in sc.trades) == [False, True]
    assert sc.view()["virt_mirror"]["n"] == 1


def test_update_resets_virtual_once_with_backup():
    sc, a = make()
    old = {"bank": 145.0, "bank_start": 197.0, "curve": [[1, 145]], "day": {"virt": {"date": "x"}},
           "trades": [{"id": NAME, "real": False, "pnl": -1, "exit_t": 1}, {"id": NAME, "real": True, "pnl": 2, "exit_t": 1}],
           "positions": {NAME: {"real": True, "pnl": 0}, NAME + S.VIRT: {"real": False, "pnl": 0}}}
    sc._write(sc.state_file, old)
    new = S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a)
    assert new.bank == new.bank_start == 300 and list(new.positions) == [NAME] and [t["real"] for t in new.trades] == [True]
    assert S.Scanner._load(os.path.join(sc.dir, "scanner_state_voor_4.2.json"), {})["bank"] == 145.0
    new.bank = 280.0; new.save()
    assert S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a).bank == 280.0        # geen tweede reset


def test_trading_account_error_does_not_stop_virtual_scan():
    sc, a = make()
    a.usdc_account = lambda: (_ for _ in ()).throw(deribit.DeribitError("geen rechten"))
    sc.tick(now=time.time() // 300 * 300 + 10)
    assert NAME + S.VIRT in sc.positions and not a.calls and "geen rechten" in sc.st["error"]


def test_old_state_is_migrated():
    sc, a = make(); sc._write(sc.state_file, {"virt_v": 2, "positions": {NAME: {"real": False}}})
    assert list(S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a).positions) == [NAME + S.VIRT]


def test_close_on_empty_book_keeps_stop_and_keeps_trying(monkeypatch):
    monkeypatch.setattr(S.time, "sleep", lambda s: None)
    sc, a = make(); sc.scan(); amt = sc.positions[NAME]["amount"]
    a.depth = 0
    assert sc.close(NAME) == "bezig" and sc.positions[NAME]["closing"] == "handmatig"
    assert [o[0] for o in a.orders] == ["sl", "close"]                  # stop blijft, één sluitorder ligt klaar
    a.depth = 10.0; sc.monitor()                                        # deel vult
    assert a.pos[NAME] == pytest.approx(amt - 10) and NAME in sc.positions
    a.depth = 1e6; sc.monitor(); sc.monitor()
    assert NAME not in sc.positions and not a.orders and sc.trades[-1]["reason"] == "handmatig"
    assert sc.trades[-1]["pnl"] == pytest.approx(-sum(f["fee"] for f in a.fills), abs=.02)


def test_force_close_and_release(monkeypatch):
    monkeypatch.setattr(S.time, "sleep", lambda s: None)
    sc, a = make(); sc.scan(); long = sc.positions[NAME]["side"] == "buy"; assert long
    base = a.order_book
    def far(n, depth=20): return {**base(n), "bids": [[a.last() * .92, 1e6]], "asks": [[a.last() * 1.1, 1e6]]}
    a.order_book = far; sent = []
    a.close_limit = lambda n, px: sent.append(px) or a.orders.append(("close", "sell", 1, px))
    assert sc.close(NAME) == "bezig"
    p = sc.positions[NAME]
    assert p["exit"]["pct"] == 8.0 and p["exit"]["part"] == 100 and "8%" in p["note"] and min(sent) > a.last() * .969
    sc.close(NAME, force=True)
    assert sent[-1] == pytest.approx(a.last() * .92, rel=1e-3)
    sc.release(NAME)
    assert NAME not in sc.positions and sc.trades[-1]["reason"] == "losgelaten" and a.usdc_positions()
    assert {o[0] for o in a.orders} == {"sl", "tp"}                     # op Deribit beschermd achtergelaten
    sc.cool.clear(); a.order_book = base; sc.scan()
    assert NAME not in sc.positions                                     # geen nieuwe trade bovenop de losgelaten positie
    live, _ = make(mode="live"); live.scan()
    with pytest.raises(RuntimeError):
        live.release(NAME)


def test_close_untracked_deribit_position_even_with_empty_book(monkeypatch):
    sc, a = make(); a.pos[NAME] = 3.0; sc.monitor()                     # zelf geopend of losgelaten
    assert sc.view()["deribit"][0]["base"] == "SOL" and not real(sc)
    a.depth = 0; prices = []
    place = a.close_limit
    monkeypatch.setattr(a, "close_limit", lambda n, px: prices.append(px / a.last()))
    assert sc.close_any(NAME, force=True) == "bezig"
    for _ in range(130):
        sc.monitor()
    assert prices[0] == pytest.approx(.97, abs=.001) and prices[14] == pytest.approx(.96, abs=.001)
    assert min(prices) == pytest.approx(.90, abs=.001) and "geen kopers" in sc.deribit[0]["note"]
    again = S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a); assert NAME in again.orphans   # overleeft een herstart
    monkeypatch.setattr(a, "close_limit", place); a.depth = 1e6
    sc.monitor(); sc.monitor()
    assert not a.usdc_positions() and not sc.orphans and not sc.deribit and not a.orders
    with pytest.raises(RuntimeError):
        sc.close_any(NAME)


def test_entry_needs_exit_liquidity():
    sc, a = make(); base = a.order_book
    a.order_book = lambda n, depth=20: {**base(n), "bids": [[a.last() - .01, 2.0]]}
    sc.scan()
    assert sc.positions[NAME]["amount"] == 2.0


def test_missing_stop_is_restored_or_position_closed():
    sc, a = make(); sc.scan(); p = sc.positions[NAME]
    a.orders.clear(); sc.monitor()                                      # toestand na de oude sluitknop
    assert {o[0]: o[3] for o in a.orders} == {"sl": p["sl"], "tp": p["tp"]}
    a.orders.clear(); p["checked"] = 0; a.px = p["sl"] - .2; sc.monitor(); sc.monitor()
    assert NAME not in sc.positions and sc.trades[-1]["reason"] == "stop"


def test_position_gone_without_fills_does_not_hang():
    sc, a = make(); sc.scan(); p = sc.positions[NAME]
    a.pos.clear(); a.fills.clear(); sc.monitor()
    assert NAME in sc.positions
    p["gone"] -= 200; sc.monitor()
    assert NAME not in sc.positions and "geschat" in sc.trades[-1]["reason"]


def test_trades_older_than_24h_use_historical(monkeypatch):
    api, seen = deribit.Deribit("a", "b"), []
    monkeypatch.setattr(api, "_call", lambda m, q, private: seen.append(q["historical"]) or {"trades": [{"trade_id": "1"}]})
    assert len(api.user_trades(NAME, time.time() * 1000 - 3e8)) == 1 and seen == ["false", "true"]


def test_account_leverage_lower_than_market():
    sc, a = make(mode="live", max_position_usd=50000, max_positions=1); a.acc_lev = 5; sc.scan()
    assert sc.positions[NAME]["lev"] <= 4.01                            # 80% van wat Deribit dit account geeft
    sc, a = make(mode="live"); a.margins = lambda *x: 1 / 0; sc.scan()
    assert NAME in sc.positions                                          # marge niet opvraagbaar: Deribit beslist zelf


def test_live_capital_and_virtual_off():
    sc, a = make(mode="live", virtual=False, real_start=300, max_position_usd=50000); a.eq = 5000.0; sc.scan()
    p = sc.positions[NAME]
    assert list(sc.positions) == [NAME] and p["eq"] == 300 and p["usd"] <= 300 * 20
    sc.trades.append({"real": True, "pnl": -100}); assert sc.capital(5000) == 200 and sc.capital(150) == 150


def test_live_needs_tight_exit_book():
    sc, a = make(mode="live"); base = a.order_book
    a.order_book = lambda n, depth=20: {**base(n), "bids": [[a.last() - .01, 1.0], [a.last() * .995, 1e6]]}
    sc.scan()
    assert sc.positions[NAME]["amount"] == 1.0                           # enkel wat vlak bij de prijs weer weg kan


def test_preflight():
    sc, a = make(mode="live", real_start=300)
    lv = lambda: {c["level"] for c in sc.preflight()}
    assert "fout" not in lv() and not a.calls and not a.orders
    a.scope = "trade:read_write wallet:read_write"; assert "fout" in lv()
    a.scope = "trade:read"; assert "fout" in lv()
    a.scope = ""; assert "fout" not in lv()
    a.eq = 0.0; assert "fout" in lv()
    a.usdc_account = lambda: 1 / 0; assert [c["level"] for c in sc.preflight()] == ["fout"]


def test_live_has_its_own_data_and_first_start_is_manual(monkeypatch, tmp_path):
    import json
    import engine as E
    d = str(tmp_path)
    json.dump({"modes": {"trend_pullback": "handelen", "rsi2": "uit"}, "risk": {"risk_pct": 3}}, open(d + "/settings.json", "w"))
    json.dump({"mode": "handelen", "max_positions": 4, "v": 2}, open(d + "/scanner_settings.json", "w"))
    json.dump({"open_trade": {"x": 1}}, open(d + "/state.json", "w"))
    assert E.state_dir(d, "testnet") == d
    live = E.state_dir(d, "live")
    btc, sca = json.load(open(live + "/settings.json")), json.load(open(live + "/scanner_settings.json"))
    assert "handelen" not in btc["modes"].values() and btc["modes"]["rsi2"] == "uit" and btc["risk"]["risk_pct"] == 3
    assert sca["autostart"] is False and sca["mode"] == "signaal" and sca["max_positions"] == 4 and sca["virtual"] is False and sca["real_start"] == 400
    assert not os.path.exists(live + "/state.json")
    json.dump({"mode": "handelen"}, open(live + "/scanner_settings.json", "w")); E.state_dir(d, "live")
    assert json.load(open(live + "/scanner_settings.json"))["mode"] == "handelen"            # daarna niet meer overschrijven

    srv = T.server; cl, csrf = T.login(); h = {"X-CSRF": csrf}; srv.set_halt(False)
    monkeypatch.setattr(srv, "MODE", "live"); monkeypatch.setattr(srv, "LIVE_FILE", d + "/gestart")
    monkeypatch.setattr(srv.engine, "start", lambda: None)
    srv.scanner.update_settings({"autostart": True})
    assert srv.autostart() is False and srv.scanner.settings["mode"] == "signaal"
    monkeypatch.setattr(srv.scanner, "preflight", lambda: [{"level": "fout", "text": "geen USDC"}])
    r = cl.post("/api/scanner/settings", json={"mode": "handelen"}, headers=h)
    assert r.status_code == 409 and "geen USDC" in r.get_json()["error"] and srv.scanner.settings["mode"] == "signaal"
    monkeypatch.setattr(srv.scanner, "preflight", lambda: [{"level": "ok", "text": ""}])
    assert cl.post("/api/scanner/settings", json={"mode": "handelen"}, headers=h).status_code == 200
    assert srv.autostart() is True
    srv.scanner.update_settings({"autostart": False})                       # uitgezet: ook na een geslaagde start niet vanzelf
    assert srv.autostart() is False and srv.scanner.settings["mode"] == "signaal"
    srv.scanner.update_settings({"autostart": True})
    srv.scanner.update_settings({"mode": "signaal"})


def test_upgrade_hides_virtual_and_stops_autostart():
    sc, a = make(); sc._write(sc.settings_file, {"v": 2, "mode": "handelen", "max_positions": 1, "virtual": True})
    new = S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a)
    assert new.settings["virtual"] is False and new.settings["autostart"] is False
    new.update_settings({"virtual": True})
    assert S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a).settings["virtual"] is True   # eenmalig


def test_position_is_verified_on_exchange():
    sc, a = make(mode="live"); sc.scan(); sc.monitor(); sc.positions[NAME]["checked"] = 0; sc.monitor()
    kinds = [e["kind"] for e in sc.events]
    assert kinds.count("GECONTROLEERD") == 1 and "ALARM" not in kinds and sc.positions[NAME]["ok"]
    sc, a = make(mode="live"); sc.scan(); a.pos[NAME] *= 2; sc.monitor()
    assert "ALARM" in [e["kind"] for e in sc.events]


def test_live_capital_becomes_400_once():
    sc, a = make(mode="live"); sc._write(sc.settings_file, {"v": 3, "real_start": 300, "mode": "handelen"})
    new = S.Scanner(Eng(), sc.dir, "live", api=a, market=a); assert new.settings["real_start"] == 400
    new.update_settings({"real_start": 300})
    assert S.Scanner(Eng(), sc.dir, "live", api=a, market=a).settings["real_start"] == 300


def test_three_losses_flag_ignore_and_keep():
    sc, a = make()
    def trade(pnl, real=False, reason="stop"):
        sc.positions[S.key_of(NAME, real)] = p = {"real": real, "side": "buy", "t": 1, "entry": 100, "usd": 100, "lev": 1, "eq": 1000}
        sc._finish(NAME, p, 99, reason, pnl); sc.cool.clear()
        time.sleep(.002)
    flag = lambda: sc.market_stats()[0]["flag"]
    trade(-1); trade(-1); trade(-5, reason="handmatig"); trade(-1, real=True)
    assert not flag()                                            # zelf gesloten telt niet; portfolio's apart
    trade(-1)
    assert flag() and [e["kind"] for e in sc.events].count("VLAG") == 1
    sc.choose_markets([NAME], "keep"); time.sleep(.002); assert not flag()
    trade(-1); trade(-1); assert not flag()
    trade(-1); assert flag()
    sc.choose_markets([NAME, "ONZIN"], "ignore")
    assert sc.ignored == {NAME} and not flag()
    sc.scan(); assert not sc.positions and not a.calls           # geen trades meer, ook niet virtueel
    again = S.Scanner(Eng(), sc.dir, "testnet", api=a, market=a)
    assert again.ignored == {NAME}
    sc.choose_markets([NAME], "restore"); sc.scan(); assert len(sc.positions) == 2
    with pytest.raises(ValueError):
        sc.choose_markets([NAME], "x")


def test_panic_closes_and_manual_close():
    sc, a = make(); sc.scan(); sc.panic()
    assert not a.usdc_positions() and not real(sc) and sc.trades[-1]["reason"] == "noodstop"


def test_orders_are_not_retried_after_network_error(monkeypatch):
    import requests
    n = []
    api = deribit.Deribit("a", "b"); api._token, api._token_exp = "x", time.time() + 999
    api.session = type("X", (), {"get": lambda self, *a, **k: (n.append(1), (_ for _ in ()).throw(requests.Timeout()))[1]})()
    monkeypatch.setattr(deribit.time, "sleep", lambda s: None)
    with pytest.raises(deribit.DeribitError):
        api.market("buy", NAME, 1)
    assert len(n) == 1


def test_reauthenticates_once_when_key_was_changed():
    def client(valid):
        api, calls = deribit.Deribit("a", "b"), []
        class R:
            def __init__(self, d): self.d = d
            def json(self): return self.d
        bad = {"error": {"code": 13004, "message": "invalid_credentials"}}
        def get(url, params=None, headers=None, timeout=None):
            m = url.split("/v2/")[1] if "/v2/" in url else url; calls.append(m)
            if m.endswith("auth"):
                return R({"result": {"access_token": f"t{len(calls)}", "expires_in": 9999, "scope": "x"}} if valid != "none" else bad)
            ok = headers["Authorization"] != "Bearer oud" and valid == "yes"
            return R({"result": {"equity": 300, "available_funds": 300}} if ok else bad)
        api.session = type("X", (), {"get": staticmethod(get)})()
        api._token, api._token_exp = "oud", time.time() + 9999
        return api, calls
    api, calls = client("yes")
    assert api.usdc_account() == (300, 300) and len(calls) == 3
    api, calls = client("rights")                                # nieuw token, nog steeds geweigerd: niet blijven proberen
    with pytest.raises(deribit.DeribitError, match="rechten"):
        api.usdc_account()
    assert len(calls) == 3
    with pytest.raises(deribit.DeribitError, match="weigert je API-sleutel"):
        client("none")[0].usdc_account()


def test_portfolio_backtest_rules():
    data = {f"M{k}": walk(4000, k) for k in range(6)}
    levs = {k: 25 for k in data}
    s = S.clamp({"max_positions": 2})
    r = S.simulate(data, levs, s)
    assert len(r["trades"]) > 30
    for t in r["trades"]:
        assert t["lev"] <= 20 and sum(1 for u in r["trades"] if u["t"] <= t["t"] <= u["exit_t"]) <= 3
    assert r["eq"] == pytest.approx(r["start"] + sum(t["pnl"] for t in r["trades"]), rel=1e-6)
    free = S.simulate(data, levs, s, fee=0, slip=0)
    assert free["costs"] == 0 and r["costs"] > 0


def test_autostart_after_restart_but_not_after_panic(monkeypatch):
    srv, n = T.server, []
    monkeypatch.setattr(srv.engine, "start", lambda: n.append("start"))
    monkeypatch.setattr(srv.engine, "panic", lambda: None)
    cl, csrf = T.login()
    h = {"X-CSRF": csrf}; srv.set_halt(False)      # andere test gebruikt de noodstop
    cl.post("/api/scanner/settings", json={"mode": "signaal"}, headers=h)          # pauze
    assert srv.autostart() and n == ["start"] and srv.scanner.settings["mode"] == "handelen"
    assert cl.post("/api/panic", json={}, headers=h).status_code == 200
    assert not srv.autostart() and n == ["start"] and srv.scanner.settings["mode"] == "signaal"
    assert cl.get("/api/scanner").get_json()["halted"]
    cl.post("/api/scanner/settings", json={"mode": "handelen"}, headers=h)         # zelf opnieuw gestart
    assert srv.autostart()
    srv.scanner.update_settings({"mode": "signaal"})


def test_scanner_page_and_api():
    cl, csrf = T.login()
    assert b"Uitbraakveld" in cl.get("/").data and b"scalpR" in cl.get("/btc").data and cl.get("/scanner").status_code == 302
    d = cl.get("/api/scanner").get_json()
    assert d["settings"]["mode"] == "signaal" and d["settings"]["max_leverage"] == 20
    r = cl.post("/api/scanner/settings", json={"max_leverage": 40, "groups": {"overig": False}}, headers={"X-CSRF": csrf}).get_json()
    assert r["max_leverage"] == 20 and r["groups"]["overig"] is False
    assert cl.post("/api/scanner/settings", json={}).status_code == 403
    assert T.server.app.test_client().get("/api/scanner").status_code == 401
