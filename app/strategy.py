"""Strategie: trend-pullback op 5m (EMA-trendfilter + RSI-herstel + ATR-stops).

Waarom deze en geen pure 'scalp' (EMA-cross, RSI 30/70):
- Op 5m BTC zijn naïeve mean-reversion/cross-systemen na fees bijna altijd negatief.
- Handelen mét de hogere trend en enkel bij een terugval verhoogt de kans per trade.
- Een volatiliteitsfilter slaat rustige periodes over, waar het koersdoel te klein
  is t.o.v. fees + slippage.
Alles is instelbaar; test eerst met backtest.py voor je iets live zet.
"""
from dataclasses import dataclass


@dataclass
class Params:
    ema_fast: int = 21
    ema_slow: int = 50
    ema_trend: int = 200
    rsi_len: int = 14
    rsi_long: float = 40.0      # long: RSI kruist terug boven dit niveau
    rsi_short: float = 60.0     # short: RSI kruist terug onder dit niveau
    atr_len: int = 14
    sl_atr: float = 1.5         # stop = 1.5 x ATR
    tp_atr: float = 2.5         # target = 2.5 x ATR
    min_atr_pct: float = 0.10   # sla over als ATR < 0.10% van de prijs
    max_bars: int = 18          # tijdstop: 18 x 5m = 1,5 uur


def ema(values, n):
    k = 2 / (n + 1)
    out, e = [], None
    for v in values:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(closes, n):
    out = [50.0] * len(closes)
    gain = loss = 0.0
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        g, l = max(d, 0), max(-d, 0)
        if i <= n:
            gain += g / n
            loss += l / n
        else:
            gain = (gain * (n - 1) + g) / n
            loss = (loss * (n - 1) + l) / n
        if i >= n:
            out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def atr(candles, n):
    out, a = [], None
    for i, c in enumerate(candles):
        tr = c["h"] - c["l"] if i == 0 else max(
            c["h"] - c["l"], abs(c["h"] - candles[i - 1]["c"]),
            abs(c["l"] - candles[i - 1]["c"]))
        a = tr if a is None else (a * (n - 1) + tr) / n
        out.append(a)
    return out


def indicators(candles, p: Params):
    closes = [c["c"] for c in candles]
    return {
        "ef": ema(closes, p.ema_fast), "es": ema(closes, p.ema_slow),
        "et": ema(closes, p.ema_trend), "rsi": rsi(closes, p.rsi_len),
        "atr": atr(candles, p.atr_len),
    }


def signal_at(candles, ind, i, p: Params):
    """Signaal op GESLOTEN candle i. Geeft None of dict(side, sl, tp, atr)."""
    if i < p.ema_trend + 5:
        return None
    c = candles[i]["c"]
    a = ind["atr"][i]
    if a / c * 100 < p.min_atr_pct:
        return None
    r0, r1 = ind["rsi"][i - 1], ind["rsi"][i]
    up = c > ind["et"][i] and ind["ef"][i] > ind["es"][i] > ind["et"][i]
    dn = c < ind["et"][i] and ind["ef"][i] < ind["es"][i] < ind["et"][i]
    if up and r0 < p.rsi_long <= r1:
        return {"side": "buy", "sl": c - p.sl_atr * a, "tp": c + p.tp_atr * a, "atr": a}
    if dn and r0 > p.rsi_short >= r1:
        return {"side": "sell", "sl": c + p.sl_atr * a, "tp": c - p.tp_atr * a, "atr": a}
    return None
