"""Gegevens voor de interactieve grafiek: candles, indicatoren per strategie en markers
(signalen, virtuele exits, echte trades). Tijden in seconden (UTC), candle-start."""
import csv
import os
from datetime import datetime

import strategies
import tweets
from strategies import bbf_prepare, mrc_prepare, rsi2_prepare, orb_prepare, session_vwap, sq_prepare
from strategy import ema

COLORS = {"trend_pullback": "#58a6ff", "vwap_reversion": "#e3b341",
          "bb_squeeze": "#a371f7", "ny_orb": "#39c5cf", "mrc": "#ff9f43", "rsi2": "#7ee787", "bb_fade": "#f778ba", "crypto_ed": "#ff7bd5", "echt": "#ffffff"}
SHORT = {"trend_pullback": "TR", "vwap_reversion": "VW", "bb_squeeze": "BB", "ny_orb": "ORB", "mrc": "MRC", "rsi2": "R2", "bb_fade": "BF", "crypto_ed": "ED"}


def _line(candles, values):
    return [{"time": c["t"] // 1000, "value": round(v, 2)} for c, v in zip(candles, values) if v is not None]


def _ts(iso):
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except Exception:
        return None


def _rows(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def build(candles, settings, data_dir, tf_sec=300):
    if not candles:
        return {}
    t0, t1 = candles[0]["t"] // 1000, candles[-1]["t"] // 1000
    closes = [c["c"] for c in candles]
    overlays = {}

    # trend-pullback: EMA's
    tp = strategies.make_params("trend_pullback", settings["params"]["trend_pullback"])
    overlays["trend_pullback"] = [
        {"name": f"EMA{tp.ema_fast}", "color": "#58a6ff", "data": _line(candles, ema(closes, tp.ema_fast))},
        {"name": f"EMA{tp.ema_slow}", "color": "#d29922", "data": _line(candles, ema(closes, tp.ema_slow))},
        {"name": f"EMA{tp.ema_trend}", "color": "#a371f7", "data": _line(candles, ema(closes, tp.ema_trend))},
    ]
    # VWAP
    overlays["vwap_reversion"] = [{"name": "VWAP (dag)", "color": "#e3b341",
                                   "data": _line(candles, session_vwap(candles))}]
    # Bollinger
    sq = sq_prepare(candles, strategies.make_params("bb_squeeze", settings["params"]["bb_squeeze"]))
    overlays["bb_squeeze"] = [
        {"name": "BB boven", "color": "rgba(163,113,247,.8)", "data": _line(candles, sq["up"])},
        {"name": "BB midden", "color": "rgba(163,113,247,.4)", "data": _line(candles, sq["mid"]), "dashed": True},
        {"name": "BB onder", "color": "rgba(163,113,247,.8)", "data": _line(candles, sq["lo"])},
    ]
    # Mean Reversion Channel
    mr = mrc_prepare(candles, strategies.make_params("mrc", settings["params"]["mrc"]))
    overlays["mrc"] = [
        {"name": "MRC gemiddelde", "color": "#ff9f43", "data": _line(candles, mr["mean"])},
        {"name": "MRC binnen boven", "color": "rgba(255,159,67,.45)", "data": _line(candles, mr["up1"]), "dashed": True},
        {"name": "MRC binnen onder", "color": "rgba(255,159,67,.45)", "data": _line(candles, mr["lo1"]), "dashed": True},
        {"name": "MRC buiten boven", "color": "rgba(248,81,73,.8)", "data": _line(candles, mr["up2"])},
        {"name": "MRC buiten onder", "color": "rgba(63,185,80,.8)", "data": _line(candles, mr["lo2"])},
    ]
    # RSI(2): trendfilter-EMA
    r2 = rsi2_prepare(candles, strategies.make_params("rsi2", settings["params"]["rsi2"]))
    overlays["rsi2"] = [{"name": "RSI2 trendfilter", "color": "#7ee787", "data": _line(candles, r2["et"])}]
    # Bollinger-fade: banden
    bf = bbf_prepare(candles, strategies.make_params("bb_fade", settings["params"]["bb_fade"]))
    overlays["bb_fade"] = [
        {"name": "BF boven", "color": "rgba(247,120,186,.8)", "data": _line(candles, bf["up"])},
        {"name": "BF midden", "color": "rgba(247,120,186,.4)", "data": _line(candles, bf["mid"]), "dashed": True},
        {"name": "BF onder", "color": "rgba(247,120,186,.8)", "data": _line(candles, bf["lo"])},
    ]
    # NY opening range (met onderbrekingen tussen dagen)
    op = strategies.make_params("ny_orb", settings["params"]["ny_orb"])
    orb = orb_prepare(candles, op)
    hi, lo = [], []
    for c, (rng, mins) in zip(candles, orb["rng"]):
        t = c["t"] // 1000
        if rng and mins <= op.trade_hours * 60:
            hi.append({"time": t, "value": rng[0]})
            lo.append({"time": t, "value": rng[1]})
        else:
            hi.append({"time": t})
            lo.append({"time": t})
    overlays["ny_orb"] = [{"name": "ORB hoog", "color": "#39c5cf", "data": hi},
                          {"name": "ORB laag", "color": "#39c5cf", "data": lo}]

    # markers
    markers = []

    def add(sid, ts, **m):
        if ts is None:
            return
        t = ts // tf_sec * tf_sec
        if t0 <= t <= t1:
            markers.append({"strategy": sid, "time": t, **m})

    for r in _rows(os.path.join(data_dir, "signals.csv")):
        ts = _ts(r["tijd"])
        sid = r["strategie"]
        buy = r["side"] == "buy"
        add(sid, ts and ts - 60, position="belowBar" if buy else "aboveBar",
            shape="arrowUp" if buy else "arrowDown", color=COLORS.get(sid, "#888"),
            text=f"{SHORT.get(sid, sid)} {'BUY' if buy else 'SELL'}",
            info=f"{strategies.STRATEGIES.get(sid, {}).get('label', sid)}: {r['side'].upper()} @ {r['prijs']} – {r['actie']}")
    for r in _rows(os.path.join(data_dir, "virtual.csv")):
        if r["actie"] != "exit":
            continue
        sid, pnl = r["strategie"], float(r["pnl_usd"] or 0)
        add(sid, _ts(r["tijd"]), position="inBar", shape="circle", color=COLORS.get(sid, "#888"),
            text=f"{SHORT.get(sid, sid)} {r['reden']} {'+' if pnl >= 0 else ''}{pnl:.0f}",
            info=f"virtueel {strategies.STRATEGIES.get(sid, {}).get('label', sid)} gesloten ({r['reden']}): ${pnl:.2f}")
    for r in _rows(os.path.join(data_dir, "trades.csv")):
        buy = r["side"] == "buy"
        if r["actie"] == "entry":
            add("echt", _ts(r["tijd"]), position="belowBar" if buy else "aboveBar",
                shape="square", color=COLORS["echt"], text=f"ECHT {'LONG' if buy else 'SHORT'}",
                info=f"Echte entry {r['side'].upper()} {r['amount_usd']} USD @ {r['prijs']} ({r['reden']})")
        elif r["actie"] == "exit":
            pnl = float(r["pnl_usd"] or 0)
            add("echt", _ts(r["tijd"]), position="aboveBar" if buy else "belowBar", shape="square",
                color="#3fb950" if pnl >= 0 else "#f85149",
                text=f"ECHT {r['reden']} {'+' if pnl >= 0 else ''}{pnl:.0f}",
                info=f"Echte exit ({r['reden']}): ${pnl:.2f}")
    try:
        for c in tweets.calls(days=40):
            if not c["gebruik"]:
                continue
            buy = c["side"] == "buy"
            lv = " · ".join(f"{k.upper()} {c[k]:,.0f}" for k in ("entry", "sl", "tp") if c.get(k))
            add("crypto_ed", c["t"] // 1000, position="belowBar" if buy else "aboveBar",
                shape="arrowUp" if buy else "arrowDown", color=COLORS["crypto_ed"],
                text=f"ED {'LONG' if buy else 'SHORT'}",
                info=f"Crypto Ed: {'LONG' if buy else 'SHORT'}{' · ' + lv if lv else ''} – “{c['text'][:120]}”")
    except Exception:
        pass
    markers.sort(key=lambda m: m["time"])

    return {
        "candles": [{"time": c["t"] // 1000, "open": c["o"], "high": c["h"], "low": c["l"], "close": c["c"]}
                    for c in candles],
        "volume": [{"time": c["t"] // 1000, "value": c["v"],
                    "color": "rgba(63,185,80,.22)" if c["c"] >= c["o"] else "rgba(248,81,73,.22)"} for c in candles],
        "overlays": overlays,
        "markers": markers,
        "colors": COLORS,
        "labels": {**{k: v["label"] for k, v in strategies.STRATEGIES.items()}, "crypto_ed": "Crypto Ed (X)"},
    }
