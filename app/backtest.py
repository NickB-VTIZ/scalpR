"""Backtest van strategy.py op Deribit 5m-data, inclusief fees en slippage.

Gebruik:
  python backtest.py --days 90                 # haalt data op van Deribit (publiek, geen sleutels)
  python backtest.py --csv candles.csv         # of eigen CSV met kolommen t,o,h,l,c,v
  python backtest.py --days 90 --taker 0.05 --maker 0.0

Conservatief: als stop en target in dezelfde candle geraakt worden, telt de stop.
PnL is lineair benaderd in USD (BTC-PERPETUAL is invers; verschil is klein per trade).
"""
import argparse
import csv
import time

from deribit import Deribit
from strategies import DEFAULT, STRATEGIES, make_params
from strategy import Params


def fetch(days, instrument="BTC-PERPETUAL"):
    api = Deribit(testnet=False)
    end = int(time.time() * 1000)
    start = end - days * 86400 * 1000
    out, chunk = [], 2 * 86400 * 1000
    t = start
    while t < end:
        out += api.candles(instrument, "5", t, min(t + chunk, end))
        t += chunk
        time.sleep(0.2)
    seen, uniq = set(), []
    for c in out:
        if c["t"] not in seen:
            seen.add(c["t"]); uniq.append(c)
    return sorted(uniq, key=lambda c: c["t"])[:-1]  # laatste (open) candle weg


def load_csv(path):
    with open(path) as f:
        return [{k: float(v) for k, v in row.items()} for row in csv.DictReader(f)]


def run(candles, p, taker=0.05, maker=0.0, slip=0.01, risk=0.5,
        start_equity=10_000.0, tp_is_maker=True, strategy=DEFAULT):
    st = STRATEGIES[strategy]
    ind = st["prepare"](candles, p)
    eq, peak, maxdd, fees_total = start_equity, start_equity, 0.0, 0.0
    trades, pos, i = [], None, 0
    while i < len(candles) - 1:
        if pos is None:
            s = st["signal"](candles, ind, i, p)
            if s:
                o = candles[i + 1]["o"]
                entry = o * (1 + slip / 100) if s["side"] == "buy" else o * (1 - slip / 100)
                stop_pct = abs(entry - s["sl"]) / entry
                if stop_pct <= 0:
                    i += 1; continue
                size = min(eq * risk / 100 / stop_pct, eq * 5)  # max 5x hefboom
                fee = size * taker / 100
                pos = {**s, "entry": entry, "size": size, "bar": i + 1, "fee": fee}
            i += 1
            continue
        c = candles[i]
        long = pos["side"] == "buy"
        hit_sl = c["l"] <= pos["sl"] if long else c["h"] >= pos["sl"]
        hit_tp = c["h"] >= pos["tp"] if long else c["l"] <= pos["tp"]
        timed = i - pos["bar"] >= p.max_bars
        exitp, why, xfee = None, None, taker
        if hit_sl:
            exitp = pos["sl"] * (1 - slip / 100 if long else 1 + slip / 100); why = "SL"
        elif hit_tp:
            exitp = pos["tp"]; why = "TP"; xfee = maker if tp_is_maker else taker
        elif timed:
            exitp = c["c"]; why = "TIME"
        if exitp:
            ret = (exitp - pos["entry"]) / pos["entry"] * (1 if long else -1)
            fee = pos["fee"] + pos["size"] * xfee / 100
            pnl = pos["size"] * ret - fee
            eq += pnl; fees_total += fee
            peak = max(peak, eq); maxdd = max(maxdd, (peak - eq) / peak * 100)
            trades.append({"pnl": pnl, "why": why, "side": pos["side"]})
            pos = None
        i += 1
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    gross_l = -sum(losses)
    return {
        "trades": len(trades),
        "winrate_%": round(len(wins) / len(trades) * 100, 1) if trades else 0,
        "profit_factor": round(sum(wins) / gross_l, 2) if gross_l else float("inf"),
        "netto_%": round((eq / start_equity - 1) * 100, 2),
        "max_drawdown_%": round(maxdd, 2),
        "fees_%_van_start": round(fees_total / start_equity * 100, 2),
        "exits": {k: sum(1 for t in trades if t["why"] == k) for k in ("TP", "SL", "TIME")},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--csv")
    ap.add_argument("--taker", type=float, default=0.05, help="taker fee in %%")
    ap.add_argument("--maker", type=float, default=0.0, help="maker fee in %%")
    ap.add_argument("--slip", type=float, default=0.01, help="slippage in %%")
    ap.add_argument("--risk", type=float, default=0.5, help="risico per trade in %% van equity")
    a = ap.parse_args()

    candles = load_csv(a.csv) if a.csv else fetch(a.days)
    print(f"{len(candles)} candles geladen")
    half = len(candles) // 2
    for name in STRATEGIES:
        p = make_params(name, {})
        print(f"== {name}")
        # Eerste helft vs tweede helft: als het resultaat sterk verschilt, is de strategie niet robuust.
        for label, data in (("Volledig", candles), ("1e helft", candles[:half]), ("2e helft", candles[half:])):
            print(label.ljust(9), run(data, p, a.taker, a.maker, a.slip, a.risk, strategy=name))


if __name__ == "__main__":
    main()
