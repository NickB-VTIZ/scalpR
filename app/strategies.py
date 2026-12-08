"""Register van 5m-strategieën. Elke strategie levert per GESLOTEN candle None of
{"side": "buy"|"sell", "sl": prijs, "tp": prijs}.

Nieuwe strategie toevoegen: maak een Params-dataclass (met max_bars + min_atr_pct),
een prepare()- en signal()-functie en zet ze in STRATEGIES.
"""
import math
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from strategy import Params as TrendParams
from strategy import atr, ema, indicators as trend_indicators, rsi, signal_at as trend_signal


def P(default, label):
    return field(default=default, metadata={"label": label})


# ---------------- hulpfuncties ----------------
def sma(values, n):
    out, s = [], 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        out.append(s / min(i + 1, n))
    return out


def stdev(values, n, means):
    out = []
    for i in range(len(values)):
        w = values[max(0, i - n + 1): i + 1]
        m = means[i]
        out.append((sum((x - m) ** 2 for x in w) / len(w)) ** 0.5)
    return out


def session_vwap(candles):
    """VWAP die elke dag om 00:00 UTC herstart."""
    out, day, pv, vol = [], None, 0.0, 0.0
    for c in candles:
        d = c["t"] // 86_400_000
        if d != day:
            day, pv, vol = d, 0.0, 0.0
        tp = (c["h"] + c["l"] + c["c"]) / 3
        v = c["v"] or 1e-9
        pv += tp * v
        vol += v
        out.append(pv / vol)
    return out


# ---------------- 1. trend-pullback (bestaande) ----------------
def tp_prepare(candles, p):
    return trend_indicators(candles, p)


def tp_signal(candles, ind, i, p):
    s = trend_signal(candles, ind, i, p)
    return s and {"side": s["side"], "sl": s["sl"], "tp": s["tp"]}


# ---------------- 2. VWAP mean-reversion ----------------
@dataclass
class VwapParams:
    dev_atr: float = P(2.0, "Min. afwijking van VWAP (× ATR)")
    max_dev_atr: float = P(4.0, "Max. afwijking (verder = trend, overslaan)")
    max_tp_atr: float = P(2.0, "Target max. (× ATR, richting VWAP)")
    rsi_len: int = P(14, "RSI-lengte")
    rsi_low: float = P(30.0, "RSI oversold")
    rsi_high: float = P(70.0, "RSI overbought")
    atr_len: int = P(14, "ATR-lengte")
    sl_atr: float = P(1.2, "Stop voorbij instap (× ATR)")
    min_tp_atr: float = P(1.0, "Min. afstand tot VWAP (× ATR)")
    slope_len: int = P(12, "Trendhelling over (candles)")
    max_slope_atr: float = P(1.5, "Max. trendhelling EMA50 (× ATR)")
    min_atr_pct: float = P(0.08, "Min. ATR (% prijs)")
    max_bars: int = P(12, "Tijdstop (candles)")


def vwap_prepare(candles, p):
    closes = [c["c"] for c in candles]
    return {"vwap": session_vwap(candles), "rsi": rsi(closes, p.rsi_len),
            "atr": atr(candles, p.atr_len), "e50": ema(closes, 50)}


def vwap_signal(candles, ind, i, p):
    if i < 60:
        return None
    c, a, vw = candles[i]["c"], ind["atr"][i], ind["vwap"][i]
    if a / c * 100 < p.min_atr_pct:
        return None
    # alleen in zijwaartse markt: EMA50 mag niet te steil lopen
    if abs(ind["e50"][i] - ind["e50"][i - p.slope_len]) / a > p.max_slope_atr:
        return None
    dev = (c - vw) / a
    if abs(dev) > p.max_dev_atr:
        return None
    r0, r1 = ind["rsi"][i - 1], ind["rsi"][i]
    if dev <= -p.dev_atr and r1 < p.rsi_low + 5 and r0 < p.rsi_low and r1 > r0 and vw - c >= p.min_tp_atr * a:
        return {"side": "buy", "sl": c - p.sl_atr * a, "tp": min(vw, c + p.max_tp_atr * a)}
    if dev >= p.dev_atr and r1 > p.rsi_high - 5 and r0 > p.rsi_high and r1 < r0 and c - vw >= p.min_tp_atr * a:
        return {"side": "sell", "sl": c + p.sl_atr * a, "tp": max(vw, c - p.max_tp_atr * a)}
    return None


# ---------------- 3. Bollinger-squeeze breakout ----------------
@dataclass
class SqueezeParams:
    bb_len: int = P(20, "Bollinger-lengte")
    bb_std: float = P(2.0, "Bollinger-standaardafwijking")
    lookback: int = P(120, "Squeeze-venster (candles)")
    squeeze_pct: float = P(20.0, "Squeeze = bandbreedte in laagste %")
    vol_mult: float = P(1.5, "Volume ≥ × gemiddelde")
    atr_len: int = P(14, "ATR-lengte")
    max_sl_atr: float = P(2.0, "Max. stopafstand (× ATR)")
    tp_r: float = P(2.0, "Target (× risico)")
    min_atr_pct: float = P(0.06, "Min. ATR (% prijs)")
    max_bars: int = P(18, "Tijdstop (candles)")


def sq_prepare(candles, p):
    closes = [c["c"] for c in candles]
    mid = sma(closes, p.bb_len)
    sd = stdev(closes, p.bb_len, mid)
    up = [m + p.bb_std * s for m, s in zip(mid, sd)]
    lo = [m - p.bb_std * s for m, s in zip(mid, sd)]
    bw = [(u - l) / m if m else 0 for u, l, m in zip(up, lo, mid)]
    vols = [c["v"] for c in candles]
    return {"mid": mid, "up": up, "lo": lo, "bw": bw, "vavg": sma(vols, 20),
            "atr": atr(candles, p.atr_len)}


def sq_signal(candles, ind, i, p):
    if i < p.lookback + p.bb_len:
        return None
    c, a = candles[i]["c"], ind["atr"][i]
    if a / c * 100 < p.min_atr_pct:
        return None
    window = sorted(ind["bw"][i - p.lookback: i])
    thresh = window[int(len(window) * p.squeeze_pct / 100)]
    if ind["bw"][i - 1] > thresh:          # vorige candle moet in squeeze zitten
        return None
    if candles[i]["v"] < p.vol_mult * ind["vavg"][i - 1]:
        return None
    mid = ind["mid"][i]
    if c > ind["up"][i]:
        sl = max(mid, c - p.max_sl_atr * a)
        return {"side": "buy", "sl": sl, "tp": c + p.tp_r * (c - sl)}
    if c < ind["lo"][i]:
        sl = min(mid, c + p.max_sl_atr * a)
        return {"side": "sell", "sl": sl, "tp": c - p.tp_r * (sl - c)}
    return None


# ---------------- 4. New York opening-range breakout ----------------
NY = ZoneInfo("America/New_York")


@dataclass
class OrbParams:
    or_minutes: int = P(30, "Opening range (minuten na 9:30 NY)")
    trade_hours: float = P(3.0, "Breakouts toegestaan tot (uur na open)")
    min_range_atr: float = P(1.0, "Min. range-breedte (× ATR)")
    max_range_atr: float = P(5.0, "Max. range-breedte (× ATR)")
    tp_r: float = P(2.0, "Target (× risico)")
    atr_len: int = P(14, "ATR-lengte")
    min_atr_pct: float = P(0.05, "Min. ATR (% prijs)")
    max_bars: int = P(36, "Tijdstop (candles)")


def _ny(t_ms):
    return datetime.fromtimestamp(t_ms / 1000, tz=timezone.utc).astimezone(NY)


def orb_prepare(candles, p):
    """Per candle: (range_high, range_low) van de NY-opening van die dag, of None."""
    ranges, cur_day, hi, lo, rng = [], None, None, None, None
    for c in candles:
        d = _ny(c["t"])
        mins = (d.hour * 60 + d.minute) - (9 * 60 + 30)
        if d.date() != cur_day:
            cur_day, hi, lo, rng = d.date(), None, None, None
        if d.weekday() < 5 and 0 <= mins < p.or_minutes:
            hi = c["h"] if hi is None else max(hi, c["h"])
            lo = c["l"] if lo is None else min(lo, c["l"])
        elif hi is not None and mins >= p.or_minutes and rng is None:
            rng = (hi, lo)
        ranges.append((rng, mins))
    return {"rng": ranges, "atr": atr(candles, p.atr_len)}


def orb_signal(candles, ind, i, p):
    rng, mins = ind["rng"][i]
    prev_rng, _ = ind["rng"][i - 1] if i else (None, 0)
    if not rng or mins > p.trade_hours * 60:
        return None
    hi, lo = rng
    c, a = candles[i]["c"], ind["atr"][i]
    if a / c * 100 < p.min_atr_pct or not (p.min_range_atr * a <= hi - lo <= p.max_range_atr * a):
        return None
    # eerste close buiten de range (vorige close nog binnen) -> één breakout per richting
    pc = candles[i - 1]["c"]
    mid = (hi + lo) / 2
    if c > hi and pc <= hi:
        return {"side": "buy", "sl": mid, "tp": c + p.tp_r * (c - mid)}
    if c < lo and pc >= lo:
        return {"side": "sell", "sl": mid, "tp": c - p.tp_r * (mid - c)}
    return None


# ---------------- 5. Mean Reversion Channel (MRC) ----------------
def supersmoother(values, n):
    """Ehlers 2-pole SuperSmoother."""
    a1 = math.exp(-1.414 * math.pi / n)
    c2 = 2 * a1 * math.cos(1.414 * math.pi / n)
    c3 = -a1 * a1
    c1 = 1 - c2 - c3
    out = []
    for i, x in enumerate(values):
        if i < 2:
            out.append(x)
        else:
            out.append(c1 * (x + values[i - 1]) / 2 + c2 * out[i - 1] + c3 * out[i - 2])
    return out


@dataclass
class MrcParams:
    length: int = P(200, "Lengte gemiddelde (SuperSmoother)")
    inner_mult: float = P(1.0, "Binnenkanaal ×")
    outer_mult: float = P(2.415, "Buitenkanaal ×")
    atr_len: int = P(14, "ATR-lengte")
    sl_atr: float = P(0.5, "Stop voorbij de extreme candle (× ATR)")
    target: int = P(1, "Target: 1 = gemiddelde, 2 = binnenkanaal")
    max_tp_atr: float = P(2.5, "Target max. (× ATR)")
    min_tp_atr: float = P(1.0, "Min. afstand tot target (× ATR)")
    min_atr_pct: float = P(0.06, "Min. ATR (% prijs)")
    max_bars: int = P(36, "Tijdstop (candles)")


def mrc_prepare(candles, p):
    src = [(c["h"] + c["l"] + c["c"]) / 3 for c in candles]
    tr = [candles[0]["h"] - candles[0]["l"]] + [
        max(c["h"] - c["l"], abs(c["h"] - candles[i - 1]["c"]), abs(c["l"] - candles[i - 1]["c"]))
        for i, c in enumerate(candles) if i > 0]
    mean = supersmoother(src, p.length)
    rng = supersmoother(tr, p.length)
    k = math.pi
    return {"mean": mean,
            "up1": [m + r * k * p.inner_mult for m, r in zip(mean, rng)],
            "lo1": [m - r * k * p.inner_mult for m, r in zip(mean, rng)],
            "up2": [m + r * k * p.outer_mult for m, r in zip(mean, rng)],
            "lo2": [m - r * k * p.outer_mult for m, r in zip(mean, rng)],
            "atr": atr(candles, p.atr_len)}


def mrc_signal(candles, ind, i, p):
    """Long: vorige candle sloot onder het buitenkanaal, deze sluit er weer boven (terugkeer).
    Short: omgekeerd. Target richting gemiddelde, stop voorbij de extreme candle."""
    if i < max(p.length // 2, 30):
        return None
    c, pc, a = candles[i]["c"], candles[i - 1]["c"], ind["atr"][i]
    if a / c * 100 < p.min_atr_pct:
        return None
    tgt_long = ind["mean"][i] if p.target == 1 else ind["lo1"][i]
    tgt_short = ind["mean"][i] if p.target == 1 else ind["up1"][i]
    if pc < ind["lo2"][i - 1] and c > ind["lo2"][i]:
        low = min(x["l"] for x in candles[i - 2:i + 1])
        tp = min(tgt_long, c + p.max_tp_atr * a)
        if tp - c < p.min_tp_atr * a:
            return None
        return {"side": "buy", "sl": min(low - p.sl_atr * a, c - 0.5 * a), "tp": tp}
    if pc > ind["up2"][i - 1] and c < ind["up2"][i]:
        high = max(x["h"] for x in candles[i - 2:i + 1])
        tp = max(tgt_short, c - p.max_tp_atr * a)
        if c - tp < p.min_tp_atr * a:
            return None
        return {"side": "sell", "sl": max(high + p.sl_atr * a, c + 0.5 * a), "tp": tp}
    return None


# ---------------- 6. RSI(2) mean reversion met trendfilter (Connors-stijl) ----------------
@dataclass
class Rsi2Params:
    trend_len: int = P(200, "Trendfilter EMA-lengte")
    rsi_len: int = P(2, "RSI-lengte")
    rsi_low: float = P(10.0, "Long als RSI onder")
    rsi_high: float = P(90.0, "Short als RSI boven")
    atr_len: int = P(14, "ATR-lengte")
    tp_atr: float = P(0.8, "Target (× ATR) – klein = hogere winrate")
    sl_atr: float = P(2.0, "Stop (× ATR) – ruim = hogere winrate")
    min_atr_pct: float = P(0.05, "Min. ATR (% prijs)")
    max_bars: int = P(12, "Tijdstop (candles)")


def rsi2_prepare(candles, p):
    closes = [c["c"] for c in candles]
    return {"et": ema(closes, p.trend_len), "rsi": rsi(closes, p.rsi_len), "atr": atr(candles, p.atr_len)}


def rsi2_signal(candles, ind, i, p):
    """Koop een korte dip in een stijgende markt (en omgekeerd). Kleine target, ruime stop."""
    if i < p.trend_len:
        return None
    c, a = candles[i]["c"], ind["atr"][i]
    if a / c * 100 < p.min_atr_pct:
        return None
    r = ind["rsi"][i]
    if c > ind["et"][i] and r < p.rsi_low:
        return {"side": "buy", "sl": c - p.sl_atr * a, "tp": c + p.tp_atr * a}
    if c < ind["et"][i] and r > p.rsi_high:
        return {"side": "sell", "sl": c + p.sl_atr * a, "tp": c - p.tp_atr * a}
    return None


# ---------------- 7. Bollinger-fade (terug naar binnen de banden) ----------------
@dataclass
class BbFadeParams:
    bb_len: int = P(20, "Bollinger-lengte")
    bb_std: float = P(2.5, "Bollinger-standaardafwijking")
    trend_len: int = P(50, "Trendhelling EMA-lengte")
    slope_len: int = P(12, "Trendhelling over (candles)")
    max_slope_atr: float = P(2.0, "Max. trendhelling (× ATR)")
    atr_len: int = P(14, "ATR-lengte")
    tp_atr: float = P(1.0, "Target max. (× ATR, richting middenband)")
    sl_atr: float = P(2.0, "Stop (× ATR)")
    min_atr_pct: float = P(0.05, "Min. ATR (% prijs)")
    max_bars: int = P(12, "Tijdstop (candles)")


def bbf_prepare(candles, p):
    closes = [c["c"] for c in candles]
    mid = sma(closes, p.bb_len)
    sd = stdev(closes, p.bb_len, mid)
    return {"mid": mid, "up": [m + p.bb_std * x for m, x in zip(mid, sd)],
            "lo": [m - p.bb_std * x for m, x in zip(mid, sd)],
            "et": ema(closes, p.trend_len), "atr": atr(candles, p.atr_len)}


def bbf_signal(candles, ind, i, p):
    """Vorige candle sloot buiten de band, deze sluit er weer binnen; enkel in een vlakke markt."""
    if i < max(p.bb_len, p.trend_len) + p.slope_len:
        return None
    c, pc, a = candles[i]["c"], candles[i - 1]["c"], ind["atr"][i]
    if a / c * 100 < p.min_atr_pct:
        return None
    if abs(ind["et"][i] - ind["et"][i - p.slope_len]) / a > p.max_slope_atr:
        return None
    mid = ind["mid"][i]
    if pc < ind["lo"][i - 1] and c > ind["lo"][i] and mid > c:
        return {"side": "buy", "sl": c - p.sl_atr * a, "tp": min(mid, c + p.tp_atr * a)}
    if pc > ind["up"][i - 1] and c < ind["up"][i] and mid < c:
        return {"side": "sell", "sl": c + p.sl_atr * a, "tp": max(mid, c - p.tp_atr * a)}
    return None


# ---------------- register ----------------
TREND_LABELS = {
    "ema_fast": "EMA snel", "ema_slow": "EMA traag", "ema_trend": "EMA trend", "rsi_len": "RSI-lengte",
    "rsi_long": "RSI long-drempel", "rsi_short": "RSI short-drempel", "atr_len": "ATR-lengte",
    "sl_atr": "Stop (× ATR)", "tp_atr": "Target (× ATR)", "min_atr_pct": "Min. ATR (% prijs)",
    "max_bars": "Tijdstop (candles)",
}

STRATEGIES = {
    "trend_pullback": {
        "label": "Trend-pullback",
        "description": "Met de trend mee (EMA 21/50/200) na een terugval; RSI-herstel als trigger, stop/target op ATR.",
        "params": TrendParams, "prepare": tp_prepare, "signal": tp_signal, "labels": TREND_LABELS,
    },
    "vwap_reversion": {
        "label": "VWAP-reversion",
        "description": "Terug naar de dag-VWAP na een overdreven uitschieter (RSI-extreem), enkel in een zijwaartse markt.",
        "params": VwapParams, "prepare": vwap_prepare, "signal": vwap_signal,
    },
    "bb_squeeze": {
        "label": "Bollinger-squeeze breakout",
        "description": "Na een periode van lage volatiliteit (smalle banden) een uitbraak met verhoogd volume volgen.",
        "params": SqueezeParams, "prepare": sq_prepare, "signal": sq_signal,
    },
    "mrc": {
        "label": "Mean Reversion Channel",
        "description": "Kanaal rond een SuperSmoother-gemiddelde (binnen- en buitenkanaal, cf. MRC op TradingView). "
                       "Instap wanneer de koers terug binnen het buitenkanaal sluit; target richting het gemiddelde.",
        "params": MrcParams, "prepare": mrc_prepare, "signal": mrc_signal,
    },
    "rsi2": {
        "label": "RSI(2) dip-koper",
        "description": "Connors-stijl: koop een korte, scherpe dip (RSI(2) < 10) in een stijgende markt (boven EMA200), "
                       "short het omgekeerde. Kleine target en ruimere stop: hoge winrate, maar een verlies weegt zwaarder.",
        "params": Rsi2Params, "prepare": rsi2_prepare, "signal": rsi2_signal,
    },
    "bb_fade": {
        "label": "Bollinger-fade",
        "description": "Koers sloot buiten de Bollinger-band (2,5σ) en sluit er weer binnen, in een vlakke markt: "
                       "terug richting middenband. Kleine target, ruimere stop.",
        "params": BbFadeParams, "prepare": bbf_prepare, "signal": bbf_signal,
    },
    "ny_orb": {
        "label": "NY opening-range breakout",
        "description": "Range van de eerste 30 min na de opening van Wall Street (9:30 NY); uitbraak volgen, stop in het midden.",
        "params": OrbParams, "prepare": orb_prepare, "signal": orb_signal,
    },
}
DEFAULT = "trend_pullback"


def default_params():
    return {k: asdict(v["params"]()) for k, v in STRATEGIES.items()}


def make_params(name, values):
    cls = STRATEGIES[name]["params"]
    out = {}
    for f in fields(cls):
        if f.name in values:
            t = f.type if isinstance(f.type, type) else {"int": int, "float": float}[f.type]
            out[f.name] = t(values[f.name])
    return cls(**out)


def describe():
    """Voor de UI: strategieën met labels en standaardwaarden."""
    res = []
    for k, v in STRATEGIES.items():
        labels = v.get("labels", {})
        ps = [{"key": f.name, "label": f.metadata.get("label") or labels.get(f.name, f.name)}
              for f in fields(v["params"])]
        res.append({"id": k, "label": v["label"], "description": v["description"], "params": ps})
    return res
