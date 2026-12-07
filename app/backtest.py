"""Backtest op Deribit BTC-PERPETUAL, elke timeframe, inclusief fees en slippage.

- Per strategie apart, of alle gekozen strategieën SAMEN zoals de live-engine:
  maximaal één positie tegelijk, het eerste signaal (in prioriteitsvolgorde) wint.
- Externe signalen (bv. tweets van Crypto Ed) kunnen als extra bron meedoen.
- Geeft een volledige tradelijst terug.

Conservatief: als stop en target in dezelfde candle geraakt worden, telt de stop.
PnL is lineair benaderd in USD (BTC-PERPETUAL is invers; verschil is klein per trade).

CLI:  python backtest.py --days 90 --tf 15
"""
import argparse
import json
import math
import os
import time
from datetime import datetime, timezone

from deribit import Deribit
from strategies import DEFAULT, STRATEGIES, make_params

# Deribit-resoluties -> minuten
RESOLUTIONS = {"1": 1, "3": 3, "5": 5, "10": 10, "15": 15, "30": 30, "60": 60, "120": 120,
               "180": 180, "360": 360, "720": 720, "1D": 1440}
MAX_DAYS = {"1": 60, "3": 180}  # rest: 730
CHUNK_CANDLES = 1000


def max_days(res):
    return MAX_DAYS.get(res, 730)


def fetch(days, resolution="5", instrument="BTC-PERPETUAL", cache_dir=None, progress=None, api=None):
    """Haalt candles op (publieke API). Met cache_dir worden ze op schijf bewaard en wordt
    enkel het ontbrekende stuk opgehaald."""
    tf = RESOLUTIONS[resolution] * 60_000
    api = api or Deribit(testnet=False)
    end = int(time.time() * 1000) // tf * tf          # start van de lopende (open) candle
    start = end - days * 86_400_000
    cache, path = {}, None
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        path = os.path.join(cache_dir, f"{instrument}_{resolution}.json")
        try:
            cache = {c["t"]: c for c in json.load(open(path))}
        except Exception:
            cache = {}
    have = sorted(t for t in cache if start <= t < end)
    ranges = []
    if not have:
        ranges.append((start, end))
    else:
        if have[0] > start:
            ranges.append((start, have[0]))
        if have[-1] + tf < end:
            ranges.append((have[-1] + tf, end))
    total = sum(math.ceil((b - a) / (tf * CHUNK_CANDLES)) for a, b in ranges) or 1
    done = 0
    for a, b in ranges:
        t = a
        while t < b:
            t2 = min(t + tf * CHUNK_CANDLES, b)
            for c in api.candles(instrument, resolution, t, t2):
                if c["t"] < end:                         # open candle niet bewaren
                    cache[c["t"]] = c
            t = t2
            done += 1
            if progress:
                progress(f"candles ophalen {done}/{total}")
            time.sleep(0.1)
    if path:
        json.dump(sorted(cache.values(), key=lambda c: c["t"]), open(path, "w"))
    return sorted((c for t, c in cache.items() if start <= t < end), key=lambda c: c["t"])


def precompute(candles, sources):
    """sources: lijst van (id, params) -> {id: [signaal of None per candle]}"""
    out = {}
    for sid, p in sources:
        st = STRATEGIES[sid]
        ind = st["prepare"](candles, p)
        out[sid] = [st["signal"](candles, ind, i, p) for i in range(len(candles))]
    return out


def external_signals(candles, calls, tf_minutes, sl_pct=2.0, tp_pct=4.0, max_hours=48):
    """Zet externe calls [{t, side, sl?, tp?}] om naar signalen op de candle vóór de call.
    Instap op de open van de eerste candle die na de call start."""
    sig = [None] * len(candles)
    if not candles:
        return sig
    times = [c["t"] for c in candles]
    import bisect
    max_bars = max(1, math.ceil(max_hours * 60 / tf_minutes))
    for call in calls:
        j = bisect.bisect_left(times, call["t"])    # eerste candle die start op/na de call
        i = j - 1
        if i < 0 or j >= len(candles):
            continue
        px = candles[j]["o"]
        long = call["side"] == "buy"
        sl, tp = call.get("sl"), call.get("tp")
        if not sl or (sl >= px if long else sl <= px) or abs(sl - px) / px > 0.25:
            sl = px * (1 - sl_pct / 100) if long else px * (1 + sl_pct / 100)
        if not tp or (tp <= px if long else tp >= px) or abs(tp - px) / px > 0.5:
            tp = px * (1 + tp_pct / 100) if long else px * (1 - tp_pct / 100)
        if sig[i] is None:
            sig[i] = {"side": call["side"], "sl": sl, "tp": tp, "max_bars": max_bars,
                      "ref": call.get("id")}
    return sig


def simulate(candles, order, signals, max_bars, taker=0.05, maker=0.0, slip=0.01, risk=0.5,
             max_lev=5.0, start_equity=10_000.0, tp_is_maker=True):
    """order: bronnen in prioriteitsvolgorde; signals: {bron: [signaal/None]};
    max_bars: {bron: int}. Eén positie tegelijk."""
    eq, peak, maxdd, fees_total = start_equity, start_equity, 0.0, 0.0
    trades, pos, i = [], None, 0
    skipped = {s: 0 for s in order}   # signalen die wegvielen omdat er al een positie open stond
    n = len(candles)
    while i < n - 1:
        if pos is None:
            for src in order:
                s = signals[src][i]
                if not s:
                    continue
                o = candles[i + 1]["o"]
                long = s["side"] == "buy"
                entry = o * (1 + slip / 100) if long else o * (1 - slip / 100)
                if (s["sl"] >= entry or s["tp"] <= entry) if long else (s["sl"] <= entry or s["tp"] >= entry):
                    continue  # open gapte al voorbij SL/TP
                stop_pct = abs(entry - s["sl"]) / entry
                size = min(eq * risk / 100 / stop_pct, eq * max_lev)
                pos = {**s, "src": src, "entry": entry, "size": size, "bar": i + 1,
                       "fee": size * taker / 100, "eq_before": eq,
                       "mb": s.get("max_bars") or max_bars[src]}
                break
            if pos is None:
                i += 1
                continue
            for src in order:  # andere bronnen die op dezelfde candle een signaal gaven
                if src != pos["src"] and signals[src][i]:
                    skipped[src] += 1
            i += 1
            continue
        for src in order:
            if signals[src][i] and i > pos["bar"] - 1:
                skipped[src] += 1
        c = candles[i]
        long = pos["side"] == "buy"
        hit_sl = c["l"] <= pos["sl"] if long else c["h"] >= pos["sl"]
        hit_tp = c["h"] >= pos["tp"] if long else c["l"] <= pos["tp"]
        timed = i - pos["bar"] >= pos["mb"]
        exitp, why, xfee = None, None, taker
        if hit_sl:
            exitp = pos["sl"] * (1 - slip / 100 if long else 1 + slip / 100); why = "SL"
        elif hit_tp:
            exitp = pos["tp"]; why = "TP"; xfee = maker if tp_is_maker else taker
        elif timed or i == n - 2:
            exitp = c["c"]; why = "TIME" if timed else "EINDE"
        if exitp:
            ret = (exitp - pos["entry"]) / pos["entry"] * (1 if long else -1)
            fee = pos["fee"] + pos["size"] * xfee / 100
            pnl = pos["size"] * ret - fee
            eq += pnl; fees_total += fee
            peak = max(peak, eq); maxdd = max(maxdd, (peak - eq) / peak * 100)
            trades.append({
                "bron": pos["src"], "side": pos["side"],
                "entry_time": candles[pos["bar"]]["t"], "exit_time": c["t"],
                "entry": round(pos["entry"], 1), "exit": round(exitp, 1),
                "sl": round(pos["sl"], 1), "tp": round(pos["tp"], 1), "reden": why,
                "size": round(pos["size"]), "fee": round(fee, 2), "pnl": round(pnl, 2),
                "pnl_pct": round(pnl / pos["eq_before"] * 100, 3), "bars": i - pos["bar"] + 1,
                "ref": pos.get("ref"),
            })
            pos = None
        i += 1
    return {"trades": trades, "eq": eq, "maxdd": maxdd, "fees": fees_total,
            "start_equity": start_equity, "skipped": skipped}


def summarize(sim, days=None):
    trades, start = sim["trades"], sim["start_equity"]
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    gross_l = -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
    per_month = {}
    for t in trades:
        m = datetime.fromtimestamp(t["entry_time"] / 1000, tz=timezone.utc).strftime("%Y-%m")
        per_month[m] = per_month.get(m, 0) + 1
    out = {
        "trades": len(trades),
        "winrate_%": round(len(wins) / len(trades) * 100, 1) if trades else 0,
        "profit_factor": round(sum(wins) / gross_l, 2) if gross_l else (None if not wins else 99.0),
        "netto_%": round((sim["eq"] / start - 1) * 100, 2),
        "max_drawdown_%": round(sim["maxdd"], 2),
        "fees_%_van_start": round(sim["fees"] / start * 100, 2),
        "exits": {k: sum(1 for t in trades if t["reden"] == k) for k in ("TP", "SL", "TIME", "EINDE")},
        "per_maand": dict(sorted(per_month.items())),
        "gem_duur_candles": round(sum(t["bars"] for t in trades) / len(trades), 1) if trades else 0,
    }
    if days:
        out["trades_per_week"] = round(len(trades) / days * 7, 1)
    return out


def by_source(sim):
    res = {}
    for t in sim["trades"]:
        d = res.setdefault(t["bron"], {"trades": 0, "wins": 0, "pnl": 0.0})
        d["trades"] += 1
        d["wins"] += t["pnl"] > 0
        d["pnl"] += t["pnl"]
    return {k: {"trades": v["trades"], "winrate_%": round(v["wins"] / v["trades"] * 100, 1),
                "pnl_usd": round(v["pnl"], 2), "bijdrage_%": round(v["pnl"] / sim["start_equity"] * 100, 2),
                "gemist": sim["skipped"].get(k, 0)}
            for k, v in res.items()}


def run(candles, p, taker=0.05, maker=0.0, slip=0.01, risk=0.5, start_equity=10_000.0,
        tp_is_maker=True, strategy=DEFAULT):
    """Eén strategie (compatibel met eerdere versies)."""
    sig = precompute(candles, [(strategy, p)])
    sim = simulate(candles, [strategy], sig, {strategy: p.max_bars}, taker, maker, slip, risk,
                   5.0, start_equity, tp_is_maker)
    s = summarize(sim)
    return {k: s[k] for k in ("trades", "winrate_%", "profit_factor", "netto_%", "max_drawdown_%",
                              "fees_%_van_start")} | {"exits": {k: s["exits"][k] for k in ("TP", "SL", "TIME")}}


def full_run(candles, sources, mode="apart", external=None, taker=0.05, maker=0.0, slip=0.01,
             risk=0.5, max_lev=5.0, days=None):
    """sources: [(id, params)] in prioriteitsvolgorde. external: {"id","label","signals"} of None.
    mode: "apart" (elke bron afzonderlijk) of "samen" (één positie tegelijk, eerste signaal wint)."""
    sig = precompute(candles, sources)
    mb = {sid: p.max_bars for sid, p in sources}
    order = [sid for sid, _ in sources]
    if external:
        sig[external["id"]] = external["signals"]
        mb[external["id"]] = 1
        order.append(external["id"])
    half = len(candles) // 2
    kw = dict(taker=taker, maker=maker, slip=slip, risk=risk, max_lev=max_lev)
    result = {"mode": mode, "candles": len(candles),
              "van": candles[0]["t"] if candles else None, "tot": candles[-1]["t"] if candles else None,
              "rijen": [], "trades": []}

    def one(label, rid, srcs):
        sim = simulate(candles, srcs, sig, mb, **kw)
        s1 = simulate(candles[:half], srcs, {k: v[:half] for k, v in sig.items()}, mb, **kw)
        s2 = simulate(candles[half:], srcs, {k: v[half:] for k, v in sig.items()}, mb, **kw)
        s0 = simulate(candles, srcs, sig, mb, **{**kw, "taker": 0, "maker": 0, "slip": 0})
        row = {"id": rid, "label": label, "volledig": summarize(sim, days),
               "eerste_helft": summarize(s1), "tweede_helft": summarize(s2),
               "zonder_fees": summarize(s0)}
        if len(srcs) > 1:
            row["per_bron"] = by_source(sim)
        result["rijen"].append(row)
        for t in sim["trades"]:
            result["trades"].append({**t, "run": rid})

    labels = {sid: STRATEGIES[sid]["label"] for sid in STRATEGIES}
    if external:
        labels[external["id"]] = external["label"]
    if mode == "samen":
        one("Alle gekozen bronnen samen", "samen", order)
    else:
        for src in order:
            one(labels[src], src, [src])
    result["labels"] = labels
    result["trades"].sort(key=lambda t: t["entry_time"])
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--tf", default="5", choices=list(RESOLUTIONS))
    ap.add_argument("--samen", action="store_true")
    ap.add_argument("--taker", type=float, default=0.05)
    ap.add_argument("--maker", type=float, default=0.0)
    ap.add_argument("--risk", type=float, default=0.5)
    a = ap.parse_args()
    candles = fetch(min(a.days, max_days(a.tf)), a.tf, progress=print)
    print(f"{len(candles)} candles ({a.tf})")
    res = full_run(candles, [(k, make_params(k, {})) for k in STRATEGIES], "samen" if a.samen else "apart",
                   taker=a.taker, maker=a.maker, risk=a.risk, days=a.days)
    for r in res["rijen"]:
        print(r["label"], r["volledig"])


if __name__ == "__main__":
    main()
