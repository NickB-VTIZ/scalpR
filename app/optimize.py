"""Strategie-zoeker: test per strategie een raster van parameters op echte Deribit-data,
met walk-forward om overfitting te beperken.

- Optimaliseren op de eerste 70% van de periode (train), beoordelen op de laatste 30% (test,
  data die de zoeker niet gezien heeft bij het kiezen).
- Signalen worden één keer over de volledige reeks berekend; elk signaal gebruikt enkel
  verleden data, dus er lekt geen toekomst in.
- Winrate alleen zegt weinig: met een kleine target en een ruime stop haal je makkelijk 70%,
  maar één verlies kan dan meerdere winsten wegvegen. Daarom wordt gerangschikt op het
  netto-resultaat en de profit factor op de testperiode, met de winrate als filter.
"""
import itertools
import time
from dataclasses import fields

import backtest
from strategies import STRATEGIES, make_params

GRIDS = {
    "trend_pullback": {"rsi_long": [35, 40, 45], "sl_atr": [1.5, 2.5], "tp_atr": [0.8, 1.5, 2.5]},
    "vwap_reversion": {"dev_atr": [1.5, 2.0, 2.5], "sl_atr": [1.2, 2.0], "max_tp_atr": [1.0, 2.0]},
    "bb_squeeze": {"squeeze_pct": [15, 25], "tp_r": [0.7, 1.0, 2.0], "max_sl_atr": [1.5, 2.5]},
    "mrc": {"outer_mult": [2.0, 2.415], "max_tp_atr": [1.0, 2.5], "sl_atr": [0.5, 1.5]},
    "rsi2": {"rsi_low": [5, 10, 15], "tp_atr": [0.5, 0.8, 1.2], "sl_atr": [1.5, 2.5, 3.5], "trend_len": [100, 200]},
    "bb_fade": {"bb_std": [2.0, 2.5, 3.0], "tp_atr": [0.6, 1.0, 1.5], "sl_atr": [1.5, 2.5]},
    "ny_orb": {"or_minutes": [15, 30], "tp_r": [0.7, 1.0, 2.0]},
}
LINKED = {"rsi_long": ("rsi_short", lambda v: 100 - v), "rsi_low": ("rsi_high", lambda v: 100 - v)}


def combos(sid, extended=True):
    grid = dict(GRIDS.get(sid, {}))
    if extended:   # ook de tijdstop variëren: half, standaard, dubbel
        d = next(f.default for f in fields(STRATEGIES[sid]["params"]) if f.name == "max_bars")
        grid["max_bars"] = sorted({max(3, d // 2), d, d * 2})
    keys = list(grid)
    for vals in itertools.product(*[grid[k] for k in keys]):
        d = dict(zip(keys, vals))
        for k, (other, f) in LINKED.items():
            if k in d and other in {x.name for x in fields(STRATEGIES[sid]["params"])}:
                d[other] = f(d[k])
        yield d


def count(extended=True):
    return sum(len(list(combos(s, extended))) for s in GRIDS)


def score(r, objective):
    """Hoe hoger hoe beter. Profit factor: de zwakste van train en test (consistentie), max. 20."""
    a, b = r["train"], r["test"]
    pf = lambda x: min(x["pf"] if x["pf"] is not None else 0, 20)
    if objective == "netto":
        return (b["netto"], pf(b))
    if objective == "winrate":
        return (b["winrate"], pf(b))
    return (min(pf(a), pf(b)), b["netto"])


def _stats(sim):
    s = backtest.summarize(sim)
    t = sim["trades"]
    exp = sum(x["pnl_pct"] for x in t) / len(t) if t else 0.0
    return {"trades": s["trades"], "winrate": s["winrate_%"], "pf": s["profit_factor"],
            "netto": s["netto_%"], "maxdd": s["max_drawdown_%"], "gem_trade_pct": round(exp, 3)}


def run(candles_by_tf, base_params, risk=0.5, max_lev=5.0, taker=0.05, maker=0.0, slip=0.01,
        min_winrate=60.0, min_trades=20, split=0.7, strategies=None, progress=None,
        objective="pf", extended=True):
    """candles_by_tf: {"5": [...], "15": [...]}; base_params: huidige instellingen per strategie."""
    todo = []
    for tf, candles in candles_by_tf.items():
        for sid in (strategies or GRIDS):
            if sid == "ny_orb" and backtest.RESOLUTIONS[tf] > 30:
                continue
            for c in combos(sid, extended):
                todo.append((tf, sid, c))
    results, t0 = [], time.time()
    kw = dict(taker=taker, maker=maker, slip=slip, risk=risk, max_lev=max_lev)
    for n, (tf, sid, combo) in enumerate(todo, 1):
        candles = candles_by_tf[tf]
        cut = int(len(candles) * split)
        p = make_params(sid, {**base_params.get(sid, {}), **combo})
        sig = backtest.precompute(candles, [(sid, p)])[sid]
        mb = {sid: p.max_bars}
        tr = backtest.simulate(candles[:cut], [sid], {sid: sig[:cut]}, mb, **kw)
        te = backtest.simulate(candles[cut:], [sid], {sid: sig[cut:]}, mb, **kw)
        a, b = _stats(tr), _stats(te)
        ok = (b["trades"] >= max(5, min_trades * (1 - split) / split) and a["trades"] >= min_trades
              and b["winrate"] >= min_winrate and (b["pf"] or 0) > 1 and (a["pf"] or 0) > 1)
        results.append({"tf": tf, "strategie": sid, "label": STRATEGIES[sid]["label"], "params": combo,
                        "volledige_params": {**base_params.get(sid, {}), **combo},
                        "train": a, "test": b, "voldoet": ok})
        if progress and (n % 5 == 0 or n == len(todo)):
            eta = (time.time() - t0) / n * (len(todo) - n)
            progress(f"{n}/{len(todo)} combinaties getest · nog ±{int(eta)} s")
    for r in results:
        r["score"] = score(r, objective)
    results.sort(key=lambda r: (r["voldoet"], r["score"]), reverse=True)
    best = {}
    for r in results:
        best.setdefault((r["tf"], r["strategie"]), r)
    advice = {}
    for r in results:                       # beste timeframe + parameters per strategie (enkel 'voldoet')
        if r["voldoet"]:
            advice.setdefault(r["strategie"], r)
    return {"getest": len(results), "voldoen": sum(r["voldoet"] for r in results),
            "top": results[:40],
            "beste_per_strategie": sorted(best.values(), key=lambda r: (r["voldoet"], r["score"]), reverse=True),
            "aanbevolen": list(advice.values()),
            "criteria": {"min_winrate": min_winrate, "min_trades": min_trades, "split": split, "doel": objective}}
