"""Markt-scanner: 2-uurs-uitbraak met volumebevestiging op alle USDC-perpetuals van Deribit.

Signaal (op een GESLOTEN 5m-candle):
  long  = slot boven het hoogste punt van de vorige 24 candles (2 uur)
  short = slot onder het laagste punt
  en volume van die candle >= 2x het gemiddelde van de vorige 24 candles.
Uitstap: stop en target (reduce-only orders op Deribit), of handmatig. Geen tijdstop.

Los van de BTC-strategieën: andere contracten (USDC i.p.v. BTC-marge), eigen posities, eigen limieten.
Twee gescheiden portfolio's: het virtuele loopt ALTIJD (op mainnet-koersen), het echte enkel in de modus
"handelen". De NOODSTOP sluit alle echte posities.
"""
import json
import logging
import math
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

import backtest
import notify
from deribit import Deribit, DeribitError

log = logging.getLogger("scanner")

MODES = ("signaal", "handelen")     # signaal = enkel virtueel
GROUPS = {"crypto": "Crypto", "meme": "Memecoins", "overig": "Aandelen, goud, olie"}
MEMES = {"1000BONK", "1000MOG", "1000PEPE", "1000SHIB", "BOME", "CASHCAT", "DOGE", "FARTCOIN", "PENGU",
         "PNUT", "PUMP", "TRUMP", "WIF"}
# Terugval als Deribit geen underlying_type meegeeft
NON_CRYPTO = {"AAPL", "AMD", "AMZN", "ANTH", "ARM", "AVGO", "BE", "BRENTOIL", "CBRS", "CRCL", "CRWV", "DELL", "DRAM",
              "EURC", "EWY", "GOLD", "GOOGL", "HOOD", "INTC", "KORU", "LITE", "META", "MRVL", "MSFT", "MSTR",
              "MU", "NBIS", "NVDA", "OPENAI", "ORCL", "PAXG", "PLTR", "QQQ", "SILVER", "SKHY", "SNDK", "SNXX",
              "SOXL", "SOXS", "SPCX", "SPY", "TSLA", "TSM", "WTIOIL"}
FEE = 0.0005          # voorzichtig: Deribit rekent standaard 0,035 % taker
TAKER = 0.00035
LOSS_FLAG = 3          # zoveel verliezen op rij: vraag of de markt genegeerd moet worden
CANDLE = 300_000
CLOSE_STEPS = (0.003, 0.006, 0.01, 0.02, 0.03)   # hoe ver van de markprijs een sluitorder mag gaan, per poging
LEV_CAP = min(float(os.getenv("SCANNER_MAX_LEVERAGE", "20")), 50.0)
POS_CAP = float(os.getenv("SCANNER_MAX_POSITION_USD", "50000"))
RISK_CAP = max(float(os.getenv("HARD_MAX_RISK_PCT", "10")), 4.0)

DEFAULTS = {"mode": "signaal", "risk_pct": 4.0, "max_leverage": 20.0, "max_position_usd": 5000.0,
            "max_positions": 1, "virt_positions": 3, "virt_start": 300.0, "virtual": True, "autostart": True, "real_start": 0.0, "max_trades_day": 20, "daily_loss_pct": 0.0,
            "lookback": 24, "vol_mult": 2.0, "sl_atr": 1.5, "min_stop_pct": 0.4, "tp_r": 2.0,
            "min_volume_musd": 1.0, "max_spread_pct": 0.10, "cooldown_min": 30,
            "groups": {"crypto": True, "meme": True, "overig": True}}
LIMITS = {"risk_pct": (0.1, RISK_CAP), "max_leverage": (1, LEV_CAP), "max_position_usd": (10, POS_CAP),
          "max_positions": (1, 5), "virt_positions": (1, 10), "virt_start": (50, 1_000_000), "real_start": (0, 1_000_000), "max_trades_day": (0, 200), "daily_loss_pct": (0, 50),
          "lookback": (6, 96), "vol_mult": (1, 10), "sl_atr": (0.5, 6), "min_stop_pct": (0.1, 5),
          "tp_r": (0.3, 10), "min_volume_musd": (0, 1000), "max_spread_pct": (0.01, 1), "cooldown_min": (0, 1440)}
INTS = {"max_positions", "virt_positions", "max_trades_day", "lookback", "cooldown_min"}


def clamp(new, base=None):
    s = {**DEFAULTS, **(base or {})}
    s["groups"] = {**DEFAULTS["groups"], **s.get("groups", {})}
    for k, (lo, hi) in LIMITS.items():
        try:
            v = float(new.get(k, s[k]))
        except (TypeError, ValueError):
            v = float(s[k])
        if not math.isfinite(v):
            v = float(DEFAULTS[k])
        v = min(max(v, lo), hi)
        s[k] = int(v) if k in INTS else v
    if new.get("mode") in MODES:
        s["mode"] = new["mode"]
    if s["mode"] not in MODES:                              # oude stand "uit"
        s["mode"] = "signaal"
    for k in ("virtual", "autostart"):
        s[k] = bool(new.get(k, s[k]))
    for g in GROUPS:
        if g in (new.get("groups") or {}):
            s["groups"][g] = bool(new["groups"][g])
    return {k: s[k] for k in DEFAULTS}


def base_of(name):
    return name.split("_")[0]


def group_of(name, spec=None):
    b, kind = base_of(name), (spec or {}).get("underlying_type")
    if b in MEMES:
        return "meme"
    if b in NON_CRYPTO or (kind and kind != "crypto"):
        return "overig"
    return "crypto"


def quantize(x, step, mode=ROUND_HALF_UP):
    d = Decimal(str(step))
    return float((Decimal(repr(x)) / d).to_integral_value(rounding=mode) * d)


def tick_for(spec, price):
    t = spec.get("tick_size") or 0.0001
    for st in spec.get("tick_size_steps") or []:
        if price >= st["above_price"]:
            t = max(t, st["tick_size"])
    return t


# ---------------- signaal (live en backtest gebruiken exact dezelfde functie) ----------------
def signals(candles, s):
    """Lijst met per candle None of {side, sl, tp, vol, hi, lo}. Enkel verleden data."""
    n, out = s["lookback"], [None] * len(candles)
    his, los = deque(), deque()          # monotone deques: hoogste/laagste van de vorige n candles
    volsum, atr = 0.0, None
    for i, c in enumerate(candles):
        prev = candles[i - 1]["c"] if i else c["o"]
        tr = max(c["h"], prev) - min(c["l"], prev)
        atr = tr if atr is None else atr + (tr - atr) / 14
        if i >= max(n, 20):
            hi, lo, avg = candles[his[0]]["h"], candles[los[0]]["l"], volsum / n
            ratio = c["v"] / avg if avg > 0 else 0.0
            side = "buy" if c["c"] > hi else "sell" if c["c"] < lo else None
            if side:
                dist = max(s["sl_atr"] * atr, c["c"] * s["min_stop_pct"] / 100)
                d = 1 if side == "buy" else -1
                out[i] = {"side": side, "sl": c["c"] - d * dist, "tp": c["c"] + d * dist * s["tp_r"],
                          "vol": round(ratio, 2), "ok": ratio >= s["vol_mult"], "hi": hi, "lo": lo}
        while his and candles[his[-1]]["h"] <= c["h"]:
            his.pop()
        while los and candles[los[-1]]["l"] >= c["l"]:
            los.pop()
        his.append(i); los.append(i); volsum += c["v"]
        if i >= n:
            volsum -= candles[i - n]["v"]
        while his[0] <= i - n:
            his.popleft()
        while los[0] <= i - n:
            los.popleft()
    return out


def over_limit(day, s):
    """Dagelijkse verliesgrens bereikt? 0 = geen grens."""
    return s["daily_loss_pct"] > 0 and day["pnl"] <= -day["start"] * s["daily_loss_pct"] / 100


def notional(eq, stop_pct, s, market_lev, used=0.0, slots=1):
    """Positiegrootte in USD. Begrensd door risico, hefboom, marktlimiet, max. positie en liquidatie."""
    maint = 0.5 / market_lev                               # voorzichtige schatting onderhoudsmarge
    caps = [eq * s["risk_pct"] / 100 / stop_pct,           # verlies bij de stop = risico %
            eq * s["max_leverage"] - used,                 # totale hefboom over alle posities
            eq * s["max_leverage"] / slots,                # eerlijk deel per plek, zodat de eerste niet alles opgebruikt
            eq * market_lev * 0.8,                         # limiet van deze markt, met marge over
            s["max_position_usd"],
            eq / (stop_pct * 1.25 + maint)]                # liquidatie moet voorbij de stop liggen
    return max(0.0, min(caps))


VIRT = "|v"      # virtuele posities krijgen een eigen sleutel, zodat ze naast een echte positie in dezelfde markt kunnen


def key_of(name, real):
    return name if real else name + VIRT


class Skip(Exception):
    """Bewust geen trade (geen fout)."""


class Scanner:
    def __init__(self, engine, data_dir, mode, api=None, market=None):
        self.engine, self.dir, self.mode = engine, data_dir, mode
        self.settings_file = os.path.join(data_dir, "scanner_settings.json")
        self.state_file = os.path.join(data_dir, "scanner_state.json")
        self.api = api or Deribit(os.getenv("DERIBIT_CLIENT_ID"), os.getenv("DERIBIT_CLIENT_SECRET"),
                                  testnet=(mode != "live"))
        self._market, self._local = market, threading.local()   # marktdata altijd van mainnet
        self.lock = threading.RLock()                           # orders en posities
        self.pool = ThreadPoolExecutor(4)
        saved = self._load(self.settings_file, {})
        if saved and saved.get("v", 1) < 3:                 # v5.3.0: virtueel verborgen, niets start nog vanzelf
            saved.update(virtual=False, autostart=False)
        if mode == "live" and saved.get("v", 1) < 4 and saved.get("real_start") == 300:
            saved["real_start"] = 400                       # v5.3.2: er staat $400 op de rekening
        if saved.get("v", 1) < 2:                           # v4.0.3: dagelijkse verliesgrens staat uit tenzij je ze zelf aanzet
            saved["daily_loss_pct"] = 0
        self.settings = clamp(saved)
        st = self._load(self.state_file, {})
        self.positions = {key_of(k.removesuffix(VIRT), p["real"]): p for k, p in st.get("positions", {}).items()}
        self.bank = st.get("bank")                 # virtuele rekening
        self.bank_start = st.get("bank_start")
        self.curve = st.get("curve", [])
        self.trades = st.get("trades", [])
        self.events = deque(st.get("events", []), maxlen=200)
        self.hist = deque(st.get("hist", []), maxlen=288)       # signalen per 5 minuten
        self.day = st.get("day", {})
        self.cool = st.get("cool", {})
        self.orphans = st.get("orphans", {})                    # niet door de scanner gevolgde posities die je wilt sluiten
        self.deribit = []                                       # alle andere open posities op Deribit
        self.ignored = set(st.get("ignored", []))               # door jou uitgesloten markten
        self.kept = st.get("kept", {})                          # markt -> tijdstip van "houden": oudere verliezen tellen niet meer
        if st and st.get("virt_v", 1) < 2:                      # v4.2.0: virtueel opnieuw, vanaf nu samen met testnet
            self._write(os.path.join(data_dir, "scanner_state_voor_4.2.json"), st)
            self.reset_bank()
        self.specs, self.trade_specs, self.specs_t = {}, {}, 0
        self.candles, self.summ, self.radar = {}, {}, []
        self.st = {"last_scan": None, "scan_s": None, "error": None, "markets": 0, "eligible": 0,
                   "equity": None, "free": None, "halted": False}
        self.last_boundary = 0

    # ---------- opslag ----------
    @staticmethod
    def _load(path, default):
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            return default

    def _write(self, path, obj):
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(obj, f)
        os.replace(tmp, path)

    def save(self):
        self._write(self.state_file, {
            "positions": self.positions, "bank": self.bank, "bank_start": self.bank_start,
            "curve": self.curve[-1000:], "virt_v": 2, "trades": self.trades[-500:], "events": list(self.events),
            "hist": list(self.hist), "day": self.day, "cool": self.cool,
            "ignored": sorted(self.ignored), "kept": self.kept, "orphans": self.orphans})

    def update_settings(self, new):
        with self.lock:
            self.settings = clamp(new, self.settings)
            self._write(self.settings_file, {**self.settings, "v": 4})
            log.info(f"Scanner-instellingen: {self.settings}")
        return self.settings

    def reset_settings(self):
        with self.lock:
            self.settings = clamp({"mode": self.settings["mode"]})
            self._write(self.settings_file, {**self.settings, "v": 4})
        return self.settings

    def reset_bank(self):
        """Virtuele rekening opnieuw beginnen. Echte posities en echte trades blijven staan."""
        with self.lock:
            self.positions = {k: p for k, p in self.positions.items() if p["real"]}
            self.trades = [t for t in self.trades if t["real"]]
            self.bank = self.bank_start = None
            self.curve = []
            self.day.pop("virt", None)
            self.cool = {k: v for k, v in self.cool.items() if not k.endswith(VIRT)}
            self.equity(False)
            self.save()

    # ---------- hulp ----------
    def real_mode(self):
        return self.mode in ("testnet", "live") and self.settings["mode"] == "handelen"

    def event(self, kind, text, pnl=None):
        self.events.append({"t": int(time.time() * 1000), "kind": kind, "text": text, "pnl": pnl})
        log.info(f"{kind} {text}")

    def _md(self):
        if self._market:
            return self._market
        if not hasattr(self._local, "api"):
            self._local.api = Deribit(testnet=False)
        return self._local.api

    def equity(self, real):
        if real:
            eq, free = self.api.usdc_account()
            self.st.update(equity=eq, free=free)
            return self.capital(eq)
        if self.bank is None:
            self.bank = self.bank_start = self.settings["virt_start"]
            self.curve = [[int(time.time() * 1000), round(self.bank, 2)]]
        return self.bank

    def capital(self, eq):
        """Bedrag waarop de scanner zijn posities berekent: je startkapitaal plus eigen resultaat, nooit meer dan er staat."""
        start = self.settings["real_start"]
        return max(0.0, min(eq, start + sum(t["pnl"] for t in self.trades if t["real"]))) if start else eq

    def _roll_day(self, real, eq):
        today, key = datetime.now(timezone.utc).date().isoformat(), "real" if real else "virt"
        d = self.day.get(key)
        if not d or d["date"] != today:
            d = self.day[key] = {"date": today, "start": eq, "trades": 0, "pnl": 0.0}
        return d

    def refresh_specs(self):
        if time.time() - self.specs_t < 3600 and self.specs:
            return
        self.specs = self._md().linear_perps()
        self.trade_specs = self.api.linear_perps() if self.mode == "testnet" else self.specs
        self.specs_t = time.time()

    def eligible(self):
        """Markten die open zijn, in een gekozen groep zitten, genoeg volume en een krappe spread hebben."""
        out, s = [], self.settings
        for name, x in self.summ.items():
            sp, b, a = self.specs.get(name), x.get("bid_price"), x.get("ask_price")
            if not sp or not b or not a or sp.get("state", "open") != "open":
                continue
            vol = x.get("volume_usd") or x.get("volume_notional") or 0
            spread = (a - b) / ((a + b) / 2) * 100
            if s["groups"][group_of(name, sp)] and vol >= s["min_volume_musd"] * 1e6 and spread <= s["max_spread_pct"]:
                out.append((vol, name))
        return [n for _, n in sorted(out, reverse=True)]

    def _fetch(self, name):
        end = int(time.time() * 1000)
        n = self.settings["lookback"] + 90
        return name, self._md().candles(name, "5", end - n * CANDLE, end)

    # ---------- scan ----------
    def scan(self):
        t0 = time.time()
        self.refresh_specs()
        self.summ = self._md().summaries()
        names = self.eligible()
        cut = int(t0 // 300 * 300_000)                       # candles die vóór deze grens startten, zijn gesloten
        found, radar, failed = [], [], 0
        futs = [self.pool.submit(self._fetch, n) for n in names]
        for f in futs:
            try:
                name, cs = f.result()
            except Exception as e:
                failed += 1
                log.warning(f"candles ophalen mislukt: {e}")
                continue
            closed = [c for c in cs if c["t"] < cut]
            if len(closed) < self.settings["lookback"] + 2:
                continue
            self.candles[name] = cs
            sig, n = signals(closed, self.settings)[-1], self.settings["lookback"]
            win, px = closed[-n:], closed[-1]["c"]
            hi, lo = max(c["h"] for c in win), min(c["l"] for c in win)
            hour = closed[-13]["c"] if len(closed) > 13 else closed[0]["c"]
            avg = sum(c["v"] for c in closed[-n - 1:-1]) / n
            x = self.summ[name]
            radar.append({"id": name, "base": base_of(name), "group": group_of(name, self.specs[name]),
                          "price": px, "hour": round((px / hour - 1) * 100, 2),
                          "pos": round((px - lo) / (hi - lo) * 100, 1) if hi > lo else 50.0,
                          "vol": round(closed[-1]["v"] / avg, 2) if avg > 0 else 0,
                          "musd": round((x.get("volume_usd") or x.get("volume_notional") or 0) / 1e6, 2),
                          "lev": self.specs[name].get("max_leverage") or 10,
                          "signal": sig["side"] if sig else None, "ok": bool(sig and sig["ok"]),
                          "hi": hi, "lo": lo, "h0": hour})
            fresh = closed[-1]["t"] == cut - CANDLE          # geen trade in de laatste candle = geen signaal
            if sig and fresh:
                found.append((name, sig))
        with self.lock:
            self.radar = radar
        self.hist.append({"t": cut, "all": len(found), "ok": sum(1 for _, s in found if s["ok"])})
        self.st.update(last_scan=int(time.time() * 1000), scan_s=round(time.time() - t0, 1),
                       markets=len(self.specs), eligible=len(names), failed=failed)
        good = sorted((x for x in found if x[1]["ok"] and x[0] not in self.ignored), key=lambda x: -x[1]["vol"])
        state = "HANDELT" if self.real_mode() else "PAUZE"
        log.info(f"SCAN {state} ({self.mode}): {len(names)} markten, {len(found)} uitbraken, {len(good)} met genoeg volume, "
                 f"{sum(p['real'] for p in self.positions.values())} open, {failed} mislukt, {time.time() - t0:.0f} s")
        for name, sig in good:
            self.event("UITBRAAK", f"{base_of(name)} sloot {'boven 2u-hoog' if sig['side'] == 'buy' else 'onder 2u-laag'}"
                                   f", volume {sig['vol']:.1f}x")
        fail = None
        for name, sig in good:
            opened = False
            if self.real_mode():
                had = name in self.positions
                try:
                    self.try_enter(name, sig, True)
                except Exception as e:                      # fout op de handelsrekening: virtueel gaat gewoon door
                    fail = e
                opened = not had and name in self.positions
            if not self.settings["virtual"]:
                continue
            self.try_enter(name, sig, False, mirror=opened) # virtueel op mainnet-koersen; elke echte trade loopt mee
        with self.lock:
            self.save()
        if fail:
            raise fail
        return good

    def try_enter(self, name, sig, real, mirror=False):
        """mirror=True: deze markt werd net echt geopend, dus virtueel ook, los van plekken, wachttijd en dagmaximum."""
        with self.lock:
            s, key, main = self.settings, key_of(name, real), real == self.real_mode()
            if (real and not main) or name in self.ignored:
                return
            if key in self.positions:
                if mirror and self.positions[key]["side"] == sig["side"]:
                    self.positions[key]["mirror"] = True
                elif mirror:
                    self.event("OVERSLAAN", f"{base_of(name)}: virtueel staat nog in de andere richting open")
                return
            mine = [p for p in self.positions.values() if p["real"] == real]
            slots = s["max_positions" if real else "virt_positions"]
            if len(mine) >= slots and not mirror:
                return
            if self.cool.get(key, 0) > time.time() and not mirror:
                return self.event("OVERSLAAN", f"{base_of(name)}: wachttijd na vorige trade") if main else None
            if base_of(name) == "BTC" and real and self.engine.state.get("open_trade"):
                return self.event("OVERSLAAN", "BTC: de BTC-strategieën hebben al een positie")
            spec = self.trade_specs.get(name)
            if real and (not spec or spec.get("state", "open") != "open"):
                return self.event("OVERSLAAN", f"{base_of(name)}: niet verhandelbaar op {self.mode}")
            if real and name in self.api.usdc_positions():
                return self.event("OVERSLAAN", f"{base_of(name)}: er staat al een manuele positie open")
            eq = self.equity(real)
            day = self._roll_day(real, eq)
            tag = "" if real else " (virtueel)"
            if day["trades"] >= s["max_trades_day"] and not mirror:
                return self.event("OVERSLAAN", f"{base_of(name)}: max. trades vandaag bereikt{tag}")
            halted = over_limit(day, s)
            if main:
                self.st["halted"] = halted
            if halted and not mirror:
                return self.event("OVERSLAAN", f"{base_of(name)}: dagelijkse verliesgrens bereikt{tag}")
            t = self._md().ticker(name)
            bid, ask = t.get("best_bid_price"), t.get("best_ask_price")
            if not bid or not ask or (ask - bid) / bid * 100 > s["max_spread_pct"] * 2:
                return self.event("OVERSLAAN", f"{base_of(name)}: spread te groot{tag}")
            long = sig["side"] == "buy"
            px, d = (ask if long else bid), (1 if long else -1)
            if (px - sig["sl"]) * d <= 0 or (sig["tp"] - px) * d <= (sig["tp"] - sig["sl"]) * d * 0.4:
                return self.event("OVERSLAAN", f"{base_of(name)}: koers al te ver doorgelopen{tag}")
            p_sl, p_tp = abs(px - sig["sl"]) / px, abs(sig["tp"] - px) / px
            mlev = (spec or self.specs[name]).get("max_leverage") or 10
            used = 0.0 if mirror else sum(p["usd"] for p in mine)
            usd = notional(eq, p_sl, s, mlev, used, slots)
            if usd < 10:
                why = ("geen USDC op je Deribit-rekening" if real and eq < 1 else
                       f"hefboom al in gebruik ({used / eq:.1f}x van max. {s['max_leverage']:g}x)"
                       if eq * s["max_leverage"] - used < 10 and used else "saldo te klein voor een order van $10")
                return self.event("OVERSLAAN", f"{base_of(name)}: {why}{tag}")
            try:
                fit = lambda lev: notional(eq, p_sl, s, lev, used, slots)
                pos = self._open_real(name, sig, spec, usd, px, p_sl, p_tp, fit) if real else \
                    {"amount": usd / px, "entry": px, "sl": px * (1 - d * p_sl), "tp": px * (1 + d * p_tp), "usd": usd}
            except Skip as e:
                return self.event("OVERSLAAN", f"{base_of(name)}: {e}")
            except Exception as e:
                self.event("FOUT", f"{base_of(name)}: {e}")
                notify.send(f"scalpR scanner: order {base_of(name)} mislukt – {e}")
                return
            now = int(time.time() * 1000)
            pos.update(real=real, mirror=mirror, side=sig["side"], t=pos.get("t", now), eq=eq, lev=round(pos["usd"] / eq, 1),
                       vol=sig["vol"], hi=sig["hi"], lo=sig["lo"], ref=px, mark=px, pnl=0.0,
                       ref_sl=px * (1 - d * p_sl), ref_tp=px * (1 + d * p_tp))
            self.positions[key] = pos
            day["trades"] += 1
            self.save()
            txt = f"{base_of(name)} {pos['lev']}x voor ${pos['usd']:,.0f}{'' if real else ' (virtueel)'}"
            self.event("LONG" if long else "SHORT", txt)
            if main:                                        # geen dubbele meldingen als echt en virtueel samenlopen
                notify.send(f"scalpR scanner: {'LONG' if long else 'SHORT'} {txt} @ {pos['entry']:g} "
                            f"(SL {pos['sl']:g}, TP {pos['tp']:g})")

    def _open_real(self, name, sig, spec, usd, px, p_sl, p_tp, fit=None):
        long, side = sig["side"] == "buy", sig["side"]
        exit_side, d = ("sell" if long else "buy"), (1 if long else -1)
        # Orderboek van het platform waar we echt handelen (testnet is vaak leeg en heeft andere koersen)
        book = self.api.order_book(name)
        asks, bids = book.get("asks") or [], book.get("bids") or []
        if not asks or not bids:
            raise Skip(f"leeg orderboek op {self.mode}")
        if (asks[0][0] - bids[0][0]) / bids[0][0] > max(0.003, p_sl / 2):
            raise Skip(f"spread te groot op {self.mode}")
        ref = (asks if long else bids)[0][0]
        room = p_sl / 4                                     # hooguit een kwart van de stopafstand aan slippage
        depth = sum(a for p, a in (asks if long else bids) if (p - ref) * d <= ref * room)
        back = (bids if long else asks)                     # kunnen we er straks ook weer uit?
        exit_room = room if self.mode == "live" else 0.01   # echt geld: de stop moet dicht bij zijn prijs kunnen vullen
        depth = min(depth, sum(a for p, a in back if abs(p - back[0][0]) <= back[0][0] * exit_room))
        amount = quantize(min(usd / ref, depth), spec["min_trade_amount"], ROUND_FLOOR)
        if amount <= 0 or amount * ref < 10:
            raise Skip(f"te weinig aanbod in het orderboek op {self.mode}")
        lev = self.account_leverage(name, side, amount, ref)
        if lev:                                             # jouw account kan minder hefboom krijgen dan de markt toelaat
            free = (self.st.get("free") or 0) * 0.9
            amount = quantize(min(amount, fit(lev) / ref if fit else amount, free * lev / ref), spec["min_trade_amount"], ROUND_FLOOR)
            if amount <= 0 or amount * ref < 10:
                raise Skip(f"te weinig vrije marge (Deribit geeft jou hier {lev:.0f}x)")
        start = int(time.time() * 1000) - 2000
        try:
            r = self.api.market(side, name, amount, label="scanner")
            order = r.get("order", {})
            if order.get("order_state") != "filled":        # rest mag niet blijven liggen: die zou zonder stop vullen
                self.api.cancel_all(name)
                order = self.api.order_state(order["order_id"])
            filled, avg = order.get("filled_amount") or 0, order.get("average_price") or 0
            if filled <= 0 or avg <= 0:
                raise Skip(f"order niet gevuld op {self.mode} ({order.get('order_state', 'onbekend')})")
            tick = tick_for(spec, avg)
            sl, tp = quantize(avg * (1 - d * p_sl), tick), quantize(avg * (1 + d * p_tp), tick)
            self.api.stop_mark(exit_side, name, filled, sl)
            self.api.limit(exit_side, name, filled, tp, label="scanner-tp")
        except Exception:
            self._emergency_close(name)                     # nooit een positie zonder stop laten staan
            raise
        return {"amount": filled, "entry": avg, "sl": sl, "tp": tp, "usd": filled * avg, "t": start,
                "fee_in": sum(t.get("fee") or 0 for t in r.get("trades") or []) or filled * avg * TAKER}

    def account_leverage(self, name, side, amount, price):
        """Hefboom die Deribit dit account voor deze order geeft, of None als dat niet op te vragen is."""
        try:
            need = self.api.margins(name, amount, price).get(side) or 0
        except Exception as e:
            log.warning(f"marge opvragen {name}: {e}")
            return None
        return amount * price / need if need > 0 else None

    def preflight(self):
        """Controle vóór de eerste echte order. Elk punt: ok / let op / fout. Plaatst zelf geen orders."""
        out = []
        add = lambda level, text: out.append({"level": level, "text": text})
        try:
            eq, free = self.api.usdc_account()
            add("ok", "API-sleutel werkt")
        except Exception as e:
            add("fout", f"Geen toegang tot je Deribit-rekening: {e}")
            return out
        scope = getattr(self.api, "scope", "")
        if "wallet:read_write" in scope:
            add("fout", "Deze sleutel mag geld opnemen. Maak een nieuwe met wallet op none of read")
        if "trade:" in scope and "trade:read_write" not in scope:
            add("fout", "Deze sleutel mag geen orders plaatsen. Zet trade op read_write")
        if "trade:read_write" in scope and "wallet:read_write" not in scope:
            add("ok", "Sleutel mag handelen maar geen geld opnemen")
        elif "trade:" not in scope:
            add("let op", "De rechten van je sleutel zijn niet af te lezen. Kijk zelf na: trade read_write, wallet none")
        try:
            money = self.api.balances()
            other = ", ".join(f"{v:.8g} {k}" for k, v in sorted(money.items()) if k != "USDC")
        except Exception as e:
            log.warning(f"saldi opvragen: {e}")
            other = ""
        if other:
            add("let op" if eq < 10 else "ok", f"Ook op je rekening: {other}. De scanner handelt enkel met USDC")
        start = self.settings["real_start"]
        if eq < 10:
            add("fout", f"Er staat maar ${eq:,.2f} USDC op je rekening. Zet eerst USDC op Deribit")
        elif start and eq < start * 0.95:
            add("let op", f"Er staat ${eq:,.2f} USDC, minder dan je startkapitaal van ${start:,.0f}")
        else:
            add("ok", f"${eq:,.2f} USDC beschikbaar" + (f", scalpR rekent met ${self.capital(eq):,.0f}" if start else ""))
        try:
            self.refresh_specs()
            others = [n for n in self.api.usdc_positions() if n not in self.positions]
            if others:
                add("let op", "Er staan al posities open die scalpR niet volgt: " + ", ".join(map(base_of, others)))
            for label, names in (("crypto", ["BTC", "ETH", "SOL"]), ("goud", ["GOLD"]), ("aandelen", ["SPY", "NVDA"])):
                name = next((f"{b}_USDC-PERPETUAL" for b in names if f"{b}_USDC-PERPETUAL" in self.specs), None)
                if not name:
                    continue
                book = self.api.order_book(name)
                px = book.get("mark_price")
                step = self.specs[name]["min_trade_amount"]
                lev = self.account_leverage(name, "buy", max(step, quantize(1000 / px, step)), px) if px else None
                if lev:
                    add("ok" if lev >= self.settings["max_leverage"] * 0.95 else "let op",
                        f"Deribit geeft jou op {label} ({base_of(name)}) tot {lev:.0f}x")
                if not book.get("asks") or not book.get("bids"):
                    add("let op", f"Orderboek van {base_of(name)} is nu leeg")
        except Exception as e:
            add("fout", f"Markten of orderboek niet leesbaar: {e}")
        s = self.settings
        if not s["daily_loss_pct"]:
            add("let op", "Dagelijkse verliesgrens staat uit")
        add("ok", f"Risico: {s['risk_pct']:g}% per trade, max. {s['max_positions']} posities, samen tot {s['max_leverage']:g}x, {s['max_trades_day']} trades per dag")
        return out

    def _emergency_close(self, name):
        """Positie zonder (volledige) bescherming meteen sluiten."""
        for attempt in range(6):
            try:
                x = self.api.usdc_positions().get(name)
                if not x:
                    self.api.cancel_all(name)               # kan een nog openstaande instaporder zijn
                    if name not in self.api.usdc_positions():
                        return
                else:
                    self._push_close(name, x, attempt)
            except Exception as e:
                log.error(f"noodsluiting {name} poging {attempt + 1}: {e}")
            time.sleep(1)
        self.event("ALARM", f"{base_of(name)} kon niet gesloten worden – sluit manueel op Deribit!")
        notify.send(f"⚠️ scalpR scanner: {base_of(name)} staat mogelijk open ZONDER stop. Sluit manueel op Deribit!")

    def _push_close(self, name, x, attempt, force=False):
        """Eén sluitpoging: agressieve limietorder. Wat niet meteen vult blijft liggen; de stop blijft actief."""
        self.refresh_specs()                                # na een herstart zijn de tickgroottes nog niet geladen
        size = x.get("size_currency") or x["size"]
        d = 1 if size > 0 else -1                           # long sluiten = verkopen, dus onder de markprijs
        self.api.cancel_limits(name)
        book = self.api.order_book(name)
        mark = book.get("mark_price") or x.get("mark_price")
        price = mark * (1 - d * CLOSE_STEPS[min(attempt, len(CLOSE_STEPS) - 1)])
        takers = book.get("bids" if d > 0 else "asks") or []
        left, value, worst = abs(size), 0.0, None
        for px, a in takers:                                # wat levert nu meteen sluiten op?
            q = min(left, a); value += q * px; left -= q; worst = px
            if left <= 0:
                break
        got = abs(size) - left
        exit_ = {"pct": round((value / got / mark - 1) * -d * 100, 1), "cost": round(abs(value - got * mark), 2),
                 "part": round(got / abs(size) * 100)} if got > 0 else None
        if force and worst:                                 # jij koos: sluiten tegen de beste beschikbare prijs
            price = min(price, worst) if d > 0 else max(price, worst)
        elif force and self.mode == "testnet":              # leeg boek: elke minuut 1 % aantrekkelijker, tot 10 %
            price = mark * (1 - d * min(0.10, 0.03 + attempt // 12 * 0.01))
        price = min(max(price, book.get("min_price") or 0), book.get("max_price") or float("inf"))
        self.api.close_limit(name, quantize(price, tick_for(self.trade_specs.get(name) or self.specs.get(name) or {}, price)))
        return exit_

    def _continue_close(self, name, p, x):
        try:
            e = p["exit"] = self._push_close(name, x, p.get("tries", 0), p.get("force", False))
            who = "kopers" if p["side"] == "buy" else "verkopers"
            step = f", order ligt nu {min(10, 3 + p.get('tries', 0) // 12)}% van de markprijs" if p.get("force") and self.mode == "testnet" else ", order ligt klaar"
            p["note"] = (f"geen {who} op {self.mode}{step}" if not e else
                         f"beste prijs ligt {abs(e['pct']):g}% slechter dan de markprijs (kost ongeveer ${e['cost']:,.0f})"
                         if e["pct"] > 3 else "order ligt klaar, wacht op vulling")
        except Exception as e:
            p["note"] = str(e)[:160]
            log.warning(f"sluiten {name}: {e}")
        p["tries"] = p.get("tries", 0) + 1

    def _protect(self, name, p, x):
        """Ontbrekende stop of target opnieuw plaatsen; is de koers al voorbij de stop, dan sluiten."""
        orders, d = self.api.open_orders(name), 1 if p["side"] == "buy" else -1
        size = x.get("size_currency") or p["amount"] * d
        exit_side, amount = ("sell" if d > 0 else "buy"), abs(size)
        stop = any(str(o.get("order_type", "")).startswith("stop") for o in orders)
        goal = any(o.get("order_type") == "limit" for o in orders)
        if stop and goal and not p.get("ok"):               # eerste controle na het openen: staat alles echt op Deribit?
            if size * d > 0 and abs(amount / p["amount"] - 1) < 0.01:
                self.event("GECONTROLEERD", f"{base_of(name)}: positie, stop {p['sl']:g} en target {p['tp']:g} staan op Deribit")
            else:
                self.event("ALARM", f"{base_of(name)}: op Deribit staat {size:g}, scalpR verwachtte {p['amount'] * d:g}")
                notify.send(f"⚠️ scalpR: {base_of(name)} wijkt af op Deribit, kijk dit na")
        p["ok"] = stop and goal
        if not any(str(o.get("order_type", "")).startswith("stop") for o in orders):
            if ((x.get("mark_price") or p["mark"]) - p["sl"]) * d <= 0:
                p["closing"] = "stop"
                self.event("STOP", f"{base_of(name)}: koers voorbij de stop, positie wordt gesloten")
                return
            self.api.stop_mark(exit_side, name, amount, p["sl"])
            self.event("HERSTEL", f"{base_of(name)}: ontbrekende stop opnieuw geplaatst")
        if not any(o.get("order_type") == "limit" for o in orders):
            self.api.limit(exit_side, name, amount, p["tp"], label="scanner-tp")

    # ---------- posities bewaken ----------
    def monitor(self):
        with self.lock:
            real = {k: p for k, p in self.positions.items() if p["real"]}
            virt = {k: p for k, p in self.positions.items() if not p["real"]}
            for key, p in virt.items():
                name = key.removesuffix(VIRT)
                start = p["t"] // CANDLE * CANDLE
                cs = self._md().candles(name, "5", max(start, p.get("seen", start)), int(time.time() * 1000))
                long, d = p["side"] == "buy", 1 if p["side"] == "buy" else -1
                hit = None
                for c in cs:
                    if c["t"] == start:                     # instapcandle: enkel het slot is zeker ná de instap
                        c = {**c, "h": max(c["c"], p["entry"]), "l": min(c["c"], p["entry"])}
                    if (c["l"] <= p["sl"]) if long else (c["h"] >= p["sl"]):
                        hit = (p["sl"], "stop"); break
                    if (c["h"] >= p["tp"]) if long else (c["l"] <= p["tp"]):
                        hit = (p["tp"], "target"); break
                if cs:
                    p["seen"], p["mark"] = cs[-1]["t"], cs[-1]["c"]
                    p["pnl"] = round(p["amount"] * (p["mark"] - p["entry"]) * d, 2)
                if hit:
                    self._book_virtual(name, p, *hit)
            if self.mode in ("testnet", "live"):
                self.equity(True)
                live = self.api.usdc_positions()            # bij een API-fout: exception, niets wijzigen
                self._watch_others(live)
                for name, p in real.items():
                    x = live.get(name)
                    if x:
                        p.update(mark=x.get("mark_price") or p["mark"], pnl=round(x.get("floating_profit_loss") or 0, 2),
                                 liq=x.get("estimated_liquidation_price"))
                        p.pop("gone", None)
                        if not p.get("closing") and time.time() - p.get("checked", 0) > 60:
                            try:
                                self._protect(name, p, x)
                                p["checked"] = time.time()
                            except Exception as e:
                                log.warning(f"stop controleren {name}: {e}")
                        if p.get("closing"):
                            self._continue_close(name, p, x)
                    else:
                        self._book_real(name, p)
            if self.positions or real or virt:
                self.save()

    def _finish(self, name, p, price, reason, pnl):
        key = key_of(name, p["real"])
        self.positions.pop(key, None)
        self.cool[key] = time.time() + self.settings["cooldown_min"] * 60
        day = self._roll_day(p["real"], p["eq"])
        day["pnl"] += pnl
        self.trades.append({"id": name, "base": base_of(name), "side": p["side"], "t": p["t"],
                            "exit_t": int(time.time() * 1000), "entry": p["entry"], "exit": price, "usd": round(p["usd"], 2),
                            "lev": p["lev"], "reason": reason, "pnl": round(pnl, 2),
                            "pct": round(pnl / p["eq"] * 100, 2), "real": p["real"],
                            "mirror": p.get("mirror", False)})
        self.event("SLUIT", f"{base_of(name)} {'LONG' if p['side'] == 'buy' else 'SHORT'} {p['lev']}x · {reason}"
                            f"{'' if p['real'] else ' (virtueel)'}", round(pnl, 2))
        if pnl < 0 and name not in self.ignored and self.streak(name, p["real"]) == LOSS_FLAG:
            where = self.mode if p["real"] else "virtueel"
            self.event("VLAG", f"{base_of(name)}: {LOSS_FLAG}x op rij verlies ({where}). Negeren of houden?")
            notify.send(f"scalpR scanner: {base_of(name)} verloor {LOSS_FLAG}x op rij ({where}). Kies in de app: negeren of houden.")
        if p["real"] or not self.real_mode():
            notify.send(f"scalpR scanner: {base_of(name)} gesloten ({reason}) {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}"
                        f"{'' if p['real'] else ' (virtueel)'}")
        self.save()

    def _book_virtual(self, name, p, price, reason):
        d = 1 if p["side"] == "buy" else -1
        pnl = p["amount"] * (price - p["entry"]) * d - p["amount"] * (price + p["entry"]) * FEE
        self.bank = max(0.0, (self.bank or p["eq"]) + pnl)
        self.curve.append([int(time.time() * 1000), round(self.bank, 2)])
        self._finish(name, p, price, reason, pnl)

    def _book_real(self, name, p, reason=None):
        """PnL uit de sluitende fills op Deribit, na fees. Blijven die weg, dan na 2 minuten een schatting."""
        reason = reason or p.get("closing")
        fills = [f for f in self.api.user_trades(name, p["t"] - 60_000) if f["direction"] != p["side"]]
        amt, d, est = sum(f["amount"] for f in fills), 1 if p["side"] == "buy" else -1, False
        value, fees = sum(f["amount"] * f["price"] for f in fills), sum(f.get("fee") or 0 for f in fills)
        if amt < p["amount"] * 0.999:
            p.setdefault("gone", time.time())
            if time.time() - p["gone"] < 120:
                return                                      # sluitende fill nog niet zichtbaar: volgende ronde
            rest, est = p["amount"] - amt, True             # op Deribit weg, maar fills onvindbaar: niet eeuwig open tonen
            value, fees, amt = value + rest * p["mark"], fees + rest * p["mark"] * TAKER, p["amount"]
        price = value / amt
        pnl = (price - p["entry"]) * p["amount"] * d - fees - p.get("fee_in", p["usd"] * TAKER)
        if not reason:
            reason = "stop" if abs(price - p["sl"]) < abs(price - p["tp"]) else "target"
        if est:
            reason += " (geschat)"
        self.api.cancel_all(name)                           # resterende stop of target opruimen
        self._finish(name, p, price, reason, pnl)

    def release(self, key):
        """Enkel testnet: positie afboeken op de markprijs en niet meer volgen. Op Deribit blijft ze staan, met haar stop."""
        with self.lock:
            p = self.positions.get(key)
            if not p or not p["real"]:
                raise RuntimeError("deze positie staat niet (meer) open")
            if self.mode != "testnet":
                raise RuntimeError("loslaten kan enkel op testnet")
            x = self.api.usdc_positions().get(key)
            if x:                                           # bescherming terugzetten die tijdens het sluiten geannuleerd werd
                p["mark"] = x.get("mark_price") or p["mark"]
                try:
                    self.api.cancel_limits(key)
                    self._protect(key, p, x)
                except Exception as e:
                    log.warning(f"loslaten {key}: {e}")
            d = 1 if p["side"] == "buy" else -1
            pnl = (p["mark"] - p["entry"]) * p["amount"] * d - p["usd"] * TAKER * 2
            self._finish(key, p, p["mark"], "losgelaten", pnl)

    def _watch_others(self, live):
        """Posities op Deribit die de scanner niet (meer) volgt: tonen, en sluiten als je dat gevraagd hebt."""
        for name in list(self.orphans):
            if name in self.positions:
                del self.orphans[name]
            elif name not in live:
                del self.orphans[name]
                self.api.cancel_all(name)                   # achtergebleven stop of sluitorder opruimen
                self.event("SLUIT", f"{base_of(name)}: positie op Deribit gesloten")
            else:
                self._continue_close(name, self.orphans[name], live[name])
        out = []
        for name, x in live.items():
            if name in self.positions and self.positions[name]["real"]:
                continue
            size = x.get("size_currency") or x["size"]
            out.append({"key": name, "id": name, "base": base_of(name), "side": "buy" if size > 0 else "sell",
                        "amount": abs(size), "entry": x.get("average_price"), "mark": x.get("mark_price"),
                        "usd": abs(size) * (x.get("mark_price") or 0), "pnl": round(x.get("floating_profit_loss") or 0, 2),
                        "real": True, "other": True, **self.orphans.get(name, {})})
        self.deribit = out

    def close_any(self, key, force=False):
        """Sluit elke positie: gevolgd door de scanner, virtueel, of los op Deribit."""
        with self.lock:
            if key in self.positions:
                return self.close(key, force=force)
            x = self.api.usdc_positions().get(key) if self.mode in ("testnet", "live") else None
            if not x:
                raise RuntimeError("deze positie staat niet (meer) open")
            self.orphans[key] = {"side": "buy" if (x.get("size_currency") or x["size"]) > 0 else "sell",
                                 "closing": "handmatig", "tries": 0, "force": force}
            self._continue_close(key, self.orphans[key], x)
            self._watch_others(self.api.usdc_positions())
            self.save()
            return "bezig" if key in self.orphans else "gesloten"

    def close(self, key, reason="handmatig", force=False):
        name = key.removesuffix(VIRT)
        with self.lock:
            p = self.positions.get(key)
            if not p:
                raise RuntimeError("deze positie staat niet (meer) open")
            if not p["real"]:
                t = self._md().ticker(name)
                price = t.get("best_bid_price" if p["side"] == "buy" else "best_ask_price") or p["mark"]
                self._book_virtual(name, p, price, reason)
                return "gesloten"
            p.update(closing=reason, tries=0, force=force)
            twin = self.positions.get(name + VIRT)
            if twin and twin.get("mirror"):                 # zelf gesloten: de virtuele tweeling sluit mee op de echte koers
                try:
                    self.close(name + VIRT, reason)
                except Exception as e:
                    log.warning(f"virtuele tweeling {name}: {e}")
            for _ in range(3):
                x = self.api.usdc_positions().get(name)
                if not x:
                    break
                self._continue_close(name, p, x)
                time.sleep(0.7)
            if name not in self.api.usdc_positions():
                self._book_real(name, p, reason)
                return "gesloten"
            self.save()                                     # monitor() blijft elke 5 s verder proberen
            self.event("SLUITEN", f"{base_of(name)}: nog niet (volledig) gevuld, {p.get('note')}")
            return "bezig"

    def panic(self):
        """Alle echte scanner-posities sluiten. Probeert elke positie, ook als er één mislukt."""
        errs = []
        self.update_settings({"mode": "signaal"})
        with self.lock:
            for name in [k for k, p in self.positions.items() if p["real"]]:
                try:
                    if self.close(name, "noodstop") == "bezig":
                        errs.append(f"{base_of(name)} is nog niet gesloten ({self.positions[name].get('note')})")
                except Exception as e:
                    errs.append(f"{base_of(name)}: {e}")
        if errs:
            raise RuntimeError("; ".join(errs))

    # ---------- markten negeren ----------
    def streak(self, name, real):
        """Aantal verliezen op rij. Zelf gesloten trades tellen niet mee, en niets van vóór je keuze 'houden'."""
        n = 0
        for t in reversed(self.trades):
            if t["id"] != name or t["real"] != real or t["reason"].startswith(("handmatig", "noodstop", "losgelaten")):
                continue
            if t["pnl"] >= 0 or t["exit_t"] <= self.kept.get(name, 0):
                break
            n += 1
        return n

    def choose_markets(self, names, action):
        """ignore = geen nieuwe trades (open posities lopen gewoon af), keep = vlag weg, restore = weer meedoen."""
        if action not in ("ignore", "keep", "restore"):
            raise ValueError("onbekende keuze")
        with self.lock:
            known = set(self.specs) | self.ignored | {t["id"] for t in self.trades}
            for n in names:
                if n not in known:
                    continue
                if action == "ignore":
                    self.ignored.add(n)
                else:
                    self.ignored.discard(n)
                    self.kept[n] = int(time.time() * 1000)
            self.save()

    def market_stats(self):
        out = {}
        for n in self.ignored:
            out[n] = {}
        for t in self.trades:
            m = out.setdefault(t["id"], {}).setdefault("real" if t["real"] else "virt", {"n": 0, "w": 0, "pnl": 0.0})
            m["n"] += 1; m["w"] += t["pnl"] > 0; m["pnl"] = round(m["pnl"] + t["pnl"], 2)
        rows = []
        for n, m in out.items():
            sv, sr = self.streak(n, False), self.streak(n, True)
            rows.append({"id": n, "base": base_of(n), "virt": m.get("virt"), "real": m.get("real"), "streak_virt": sv,
                         "streak_real": sr, "ignored": n in self.ignored,
                         "flag": n not in self.ignored and max(sv, sr) >= LOSS_FLAG})
        return sorted(rows, key=lambda r: (r["virt"] or {"pnl": 0})["pnl"])

    # ---------- lus ----------
    def tick(self, now=None):
        now, errs, b = now or time.time(), [], int((now or time.time()) // 300)
        jobs = [self.monitor]
        if b != self.last_boundary and 4 <= now % 300 <= 120:
            self.last_boundary = b                          # ook bij een fout niet eindeloos herhalen
            jobs.append(self.scan)
        elif not self.radar and now - self.st.get("warm", 0) > 60:
            self.st["warm"] = now
            jobs.append(self._warm)
        elif self.radar:
            jobs.append(self.refresh_live)
        for job in jobs:                                    # een fout in het ene deel legt het andere niet stil
            try:
                job()
            except Exception as e:
                errs.append(str(e))
                log.warning(f"scanner {job.__name__}: {e}")
        self.st["error"] = "; ".join(errs) or None

    def refresh_live(self):
        """Koersen op de radar tussen twee scans door (één verzoek voor alle markten)."""
        self.summ = self._md().summaries()
        with self.lock:
            for r in self.radar:
                x = self.summ.get(r["id"]) or {}
                b, a = x.get("bid_price"), x.get("ask_price")
                if b and a:
                    px = (a + b) / 2
                    r.update(price=float(f"{px:.8g}"), hour=round((px / r["h0"] - 1) * 100, 2),
                             pos=round((px - r["lo"]) / (r["hi"] - r["lo"]) * 100, 1) if r["hi"] > r["lo"] else 50.0)
        self.st["live"] = int(time.time() * 1000)

    def _warm(self):
        """Radar vullen zonder te handelen (bij opstarten, midden in een candle)."""
        keep, self.try_enter = self.try_enter, lambda *a: None
        try:
            h, e = list(self.hist), list(self.events)
            self.scan()
            self.hist, self.events = deque(h, maxlen=288), deque(e, maxlen=200)
        finally:
            self.try_enter = keep

    def loop(self):
        while True:
            self.tick()
            time.sleep(5)

    # ---------- weergave ----------
    def view(self):
        real = [t for t in self.trades if t["real"]]
        virt = [t for t in self.trades if not t["real"]]

        def agg(ts):
            w = [t["pnl"] for t in ts if t["pnl"] > 0]
            l = -sum(t["pnl"] for t in ts if t["pnl"] <= 0)
            return {"n": len(ts), "pnl": round(sum(t["pnl"] for t in ts), 2),
                    "winrate": round(len(w) / len(ts) * 100, 1) if ts else None,
                    "pf": round(sum(w) / l, 2) if l else None}
        return {"st": self.st, "settings": self.settings, "limits": LIMITS, "groups": GROUPS, "env": self.mode,
                "real_mode": self.real_mode(), "capital": self.capital(self.st["equity"]) if self.st["equity"] is not None else None,
                "radar": self.radar,
                "markets": self.market_stats(), "ignored": sorted(self.ignored), "loss_flag": LOSS_FLAG,
                "positions": [{"key": k, "id": k.removesuffix(VIRT), "base": base_of(k.removesuffix(VIRT)), **p} for k, p in list(self.positions.items())],
                "deribit": self.deribit, "events": list(self.events)[-60:][::-1], "hist": list(self.hist),
                "bank": self.bank, "bank_start": self.bank_start, "curve": self.curve[-400:],
                "trades": real[-100:][::-1] + virt[-100:][::-1], "days": self.day,
                "real_curve": self._real_curve(real), "real": agg(real), "virt": agg(virt), "virt_mirror": agg([t for t in virt if t.get("mirror")]),
                "server_time": int(time.time() * 1000)}

    @staticmethod
    def _real_curve(ts):
        out, total = [], 0.0
        for t in ts:
            if not out:
                out.append([t["t"], 0.0])
            total += t["pnl"]
            out.append([t["exit_t"], round(total, 2)])
        return out[-400:]

    def chart(self, name):
        cs, n = self.candles.get(name, []), self.settings["lookback"]
        if name in self.specs and cs:
            end = int(time.time() * 1000)
            cs = self._md().candles(name, "5", end - 150 * CANDLE, end)
        win = cs[-n - 1:-1]
        return {"id": name, "candles": cs, "hi": max((c["h"] for c in win), default=None),
                "lo": min((c["l"] for c in win), default=None), "tick": (self.specs.get(name) or {}).get("tick_size")}


# ---------------- backtest over meerdere markten ----------------
def simulate(data, levs, s, fee=FEE, slip=0.0003, start=1000.0):
    """data: {markt: candles}. Eén rekening over alle markten, zelfde regels als live."""
    ev = []
    for name, cs in data.items():
        for i, g in enumerate(signals(cs, s)):
            if g and g["ok"] and i + 1 < len(cs) and cs[i + 1]["t"] - cs[i]["t"] == CANDLE:
                ev.append((cs[i + 1]["t"], -g["vol"], name, i + 1, g))
    ev.sort(key=lambda e: e[:3])
    eq, peak, dd, open_, trades, cool, days, costs = start, start, 0.0, [], [], {}, {}, 0.0

    def settle(until):
        nonlocal eq, peak, dd, costs
        for t in sorted((t for t in open_ if t["exit_t"] < until), key=lambda t: t["exit_t"]):
            open_.remove(t)
            eq = max(0.0, eq + t["pnl"]); costs += t["cost"]
            peak = max(peak, eq); dd = max(dd, (peak - eq) / peak * 100 if peak else 0)
            d = days.setdefault(t["exit_t"] // 86_400_000, {"n": 0, "pnl": 0.0, "start": eq - t["pnl"]})
            d["pnl"] += t["pnl"]
            cool[t["id"]] = t["exit_t"] + CANDLE + s["cooldown_min"] * 60_000
            trades.append(t)
    for when, _, name, j, g in ev:
        settle(when)
        day = days.setdefault(when // 86_400_000, {"n": 0, "pnl": 0.0, "start": eq})
        if (eq < 10 or len(open_) >= s["max_positions"] or cool.get(name, 0) > when or day["n"] >= s["max_trades_day"]
                or over_limit(day, s) or any(t["id"] == name for t in open_)):
            continue
        cs, long, d = data[name], g["side"] == "buy", 1 if g["side"] == "buy" else -1
        entry = cs[j]["o"] * (1 + d * slip)
        if (entry - g["sl"]) * d <= 0 or (g["tp"] - entry) * d <= (g["tp"] - g["sl"]) * d * 0.4:
            continue
        usd = notional(eq, abs(entry - g["sl"]) / entry, s, levs.get(name, 10), sum(t["usd"] for t in open_), s["max_positions"])
        if usd < 10:
            continue
        price, why, k = cs[-1]["c"], "einde", len(cs) - 1
        for k in range(j, len(cs)):                         # stop telt eerst als beide in één candle vallen
            c = cs[k]
            if (c["l"] <= g["sl"]) if long else (c["h"] >= g["sl"]):
                worst = min(g["sl"], c["o"]) if long else max(g["sl"], c["o"])   # gat voorbij de stop
                price, why = worst * (1 - d * slip), "stop"; break
            if (c["h"] >= g["tp"]) if long else (c["l"] <= g["tp"]):
                price, why = g["tp"], "target"; break
        amt = usd / entry
        cost = amt * (entry + price) * fee
        pnl = amt * (price - entry) * d - cost
        day["n"] += 1
        open_.append({"id": name, "base": base_of(name), "side": g["side"], "t": when, "exit_t": cs[k]["t"],
                      "entry": entry, "exit": price, "reason": why, "usd": round(usd, 2), "lev": round(usd / eq, 1),
                      "vol": g["vol"], "pnl": pnl, "pct": round(pnl / eq * 100, 2), "cost": cost})
    settle(float("inf"))
    return {"trades": trades, "eq": eq, "dd": dd, "costs": costs, "start": start, "signals": len(ev)}


def summary(r):
    t = r["trades"]
    w = [x["pnl"] for x in t if x["pnl"] > 0]
    l = -sum(x["pnl"] for x in t if x["pnl"] <= 0)
    return {"trades": len(t), "winrate": round(len(w) / len(t) * 100, 1) if t else None,
            "pf": round(sum(w) / l, 2) if l else None, "netto": round((r["eq"] / r["start"] - 1) * 100, 1),
            "maxdd": round(r["dd"], 1), "lev": round(sum(x["lev"] for x in t) / len(t), 1) if t else None,
            "kosten": round(r["costs"] / r["start"] * 100, 1), "signalen": r["signals"]}


def run_backtest(sc, days=30, top=30, progress=lambda m: None, cache_dir=None):
    api = sc._md()
    sc.refresh_specs()
    sc.summ = api.summaries()
    names, s = [n for n in sc.eligible() if n not in sc.ignored][:top], dict(sc.settings)
    data, levs = {}, {}
    for i, n in enumerate(names, 1):
        progress(f"{base_of(n)} ophalen ({i}/{len(names)})")
        cs = backtest.fetch(days, "5", instrument=n, cache_dir=cache_dir, api=api)
        if len(cs) > s["lookback"] + 50:
            data[n], levs[n] = cs, sc.specs[n].get("max_leverage") or 10
    if not data:
        raise RuntimeError("geen markten die aan je filters voldoen")
    progress("rekenen…")
    lo = min(c[0]["t"] for c in data.values()); hi = max(c[-1]["t"] for c in data.values()); mid = (lo + hi) / 2
    full = simulate(data, levs, s)
    rows = [("Volledig", full),
            ("1e helft", simulate({k: [c for c in v if c["t"] < mid] for k, v in data.items()}, levs, s)),
            ("2e helft", simulate({k: [c for c in v if c["t"] >= mid] for k, v in data.items()}, levs, s)),
            ("Zonder kosten", simulate(data, levs, s, fee=0, slip=0))]
    per = {}
    for t in full["trades"]:
        p = per.setdefault(t["base"], {"n": 0, "w": 0, "pnl": 0.0})
        p["n"] += 1; p["w"] += t["pnl"] > 0; p["pnl"] += t["pnl"]
    return {"dagen": days, "markten": len(data), "van": lo, "tot": hi, "settings": s,
            "rijen": [{"label": a, **summary(r)} for a, r in rows],
            "per_markt": sorted(({"base": k, "n": v["n"], "winrate": round(v["w"] / v["n"] * 100),
                                  "pct": round(v["pnl"] / full["start"] * 100, 1)} for k, v in per.items()),
                                key=lambda x: -x["pct"]),
            "trades": [{**t, "pnl": round(t["pnl"], 2)} for t in full["trades"]][-300:][::-1]}
