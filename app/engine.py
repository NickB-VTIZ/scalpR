"""Trading-engine die in een achtergrondthread draait en zijn status bijhoudt voor de UI.

MODE (dry/testnet/live) komt UITSLUITEND uit de omgevingsvariabelen van de container,
niet uit de webinterface: zo kan niemand via de UI naar echt geld overschakelen.
In dry-mode houdt de engine een papieren positie bij, zodat je in de UI resultaten ziet.
"""
import csv
import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import asdict, fields
from datetime import datetime, timezone

from deribit import Deribit, DeribitError
import strategies
from strategy import Params, indicators

INSTRUMENT = "BTC-PERPETUAL"
DATA = os.getenv("DATA_DIR", "/data")
os.makedirs(DATA, exist_ok=True)
SETTINGS_FILE = os.path.join(DATA, "settings.json")
STATE_FILE = os.path.join(DATA, "state.json")
TRADES_FILE = os.path.join(DATA, "trades.csv")

MODE = os.getenv("MODE", "dry").lower()
HARD_MAX_RISK = float(os.getenv("HARD_MAX_RISK_PCT", "2"))
HARD_MAX_LEV = float(os.getenv("HARD_MAX_LEVERAGE", "5"))
HARD_MAX_POS = float(os.getenv("HARD_MAX_POSITION_USD", "10000"))

DEFAULT_RISK = {"risk_pct": 0.5, "max_leverage": 3.0, "daily_loss_pct": 2.0,
                "max_trades_day": 8, "max_position_usd": 2000.0}

log = logging.getLogger("engine")
LOG_BUFFER = deque(maxlen=300)


class BufferHandler(logging.Handler):
    def emit(self, record):
        LOG_BUFFER.append(self.format(record))


def setup_logging():
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.FileHandler(os.path.join(DATA, "bot.log")), logging.StreamHandler(), BufferHandler()):
        h.setFormatter(fmt)
        root.addHandler(h)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def round_tick(x, tick=0.5):
    return round(round(x / tick) * tick, 1)


def journal(row):
    new = not os.path.exists(TRADES_FILE)
    with open(TRADES_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def read_trades(limit=200):
    if not os.path.exists(TRADES_FILE):
        return []
    with open(TRADES_FILE) as f:
        return list(csv.DictReader(f))[-limit:][::-1]


class Engine:
    def __init__(self):
        if MODE == "live" and os.getenv("CONFIRM_LIVE") != "JA_IK_BEGRIJP_HET_RISICO":
            raise SystemExit("MODE=live vereist CONFIRM_LIVE=JA_IK_BEGRIJP_HET_RISICO")
        if MODE not in ("dry", "testnet", "live"):
            raise SystemExit(f"Onbekende MODE={MODE}")
        self.api = Deribit(os.getenv("DERIBIT_CLIENT_ID"), os.getenv("DERIBIT_CLIENT_SECRET"),
                           testnet=(MODE != "live"))
        # marktdata altijd van mainnet (testnet-prijzen wijken soms af) – enkel publieke calls
        self.market = Deribit(testnet=False) if MODE == "dry" else self.api
        self.lock = threading.RLock()
        self.thread = None
        self.stop_evt = threading.Event()
        self.load_settings()
        self.st = {
            "mode": MODE, "running": False, "price": None, "equity_usd": None,
            "position_usd": 0, "avg_price": 0, "sl": None, "tp": None,
            "day_start_eq": None, "pnl_today_usd": 0.0, "trades_today": 0,
            "halted_today": False, "last_signal": None, "last_check": None,
            "rsi": None, "atr": None, "trend": None, "error": None,
            "pnl_total_usd": 0.0, "pnl_since": None,
        }
        self.state = self._load_state()
        self.day = None
        self.entry_time = None
        self.paper = None  # dry-mode positie
        self.paper_eq = float(self.state.get("paper_eq", 10_000.0))
        self.st["pnl_since"] = self.state.get("baseline_time")
        self.candles, self.ind = [], None

    # ---------- persistente status (PnL-basis, papieren equity) ----------
    def _load_state(self):
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            return {}

    def _save_state(self):
        json.dump(self.state, open(STATE_FILE, "w"), indent=2)

    def reset_pnl(self, archive=True):
        """PnL-teller op nul: nieuwe basis = huidige equity. Tradejournaal wordt gearchiveerd."""
        with self.lock:
            if not self.trading():
                if self.paper:
                    self._close_paper(self.st["price"], "PnL-reset")
                self.paper_eq = 10_000.0
            eq = self.st["equity_usd"] if self.trading() else self.paper_eq
            if eq is None:
                raise RuntimeError("Nog geen equity bekend – probeer over enkele seconden opnieuw")
            now = datetime.now(timezone.utc).isoformat()
            self.state.update(baseline_eq=eq, baseline_time=now, paper_eq=self.paper_eq)
            self._save_state()
            self.st.update(day_start_eq=eq, pnl_today_usd=0.0, pnl_total_usd=0.0, pnl_since=now,
                           trades_today=0, halted_today=False, equity_usd=round(eq, 2))
            if archive and os.path.exists(TRADES_FILE):
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                os.rename(TRADES_FILE, os.path.join(DATA, f"trades-{stamp}.csv"))
        log.warning(f"PnL gereset – nieuwe basis ${eq:,.2f}")

    # ---------- instellingen ----------
    def load_settings(self):
        s = {"risk": dict(DEFAULT_RISK), "active": strategies.DEFAULT,
             "params": strategies.default_params()}
        if os.path.exists(SETTINGS_FILE):
            try:
                saved = json.load(open(SETTINGS_FILE))
                s["risk"].update(saved.get("risk", {}))
                if "strategy" in saved:  # oud formaat (v1.0.x)
                    s["params"]["trend_pullback"].update(saved["strategy"])
                for k, v in saved.get("params", {}).items():
                    if k in s["params"]:
                        s["params"][k].update(v)
                if saved.get("active") in strategies.STRATEGIES:
                    s["active"] = saved["active"]
            except Exception as e:
                log.error(f"settings.json onleesbaar: {e}")
        self.settings = self._clamp(s)

    def _clamp(self, s):
        r = s["risk"]
        r["risk_pct"] = min(max(float(r["risk_pct"]), 0.05), HARD_MAX_RISK)
        r["max_leverage"] = min(max(float(r["max_leverage"]), 0.1), HARD_MAX_LEV)
        r["max_position_usd"] = min(max(float(r["max_position_usd"]), 10), HARD_MAX_POS)
        r["daily_loss_pct"] = min(max(float(r["daily_loss_pct"]), 0.1), 20)
        r["max_trades_day"] = int(min(max(int(r["max_trades_day"]), 0), 100))
        if s.get("active") not in strategies.STRATEGIES:
            s["active"] = strategies.DEFAULT
        s["params"] = {k: asdict(strategies.make_params(k, v)) for k, v in s["params"].items()
                       if k in strategies.STRATEGIES}
        return s

    def save_settings(self, new):
        with self.lock:
            params = {k: dict(v) for k, v in self.settings["params"].items()}
            for k, v in new.get("params", {}).items():
                if k in params:
                    params[k].update(v)
            s = {"risk": {**self.settings["risk"], **new.get("risk", {})},
                 "active": new.get("active", self.settings["active"]), "params": params}
            self.settings = self._clamp(s)
            json.dump(self.settings, open(SETTINGS_FILE, "w"), indent=2)
            log.info(f"Instellingen bijgewerkt: strategie {self.settings['active']}, "
                     f"risico {self.settings['risk']}")
        return self.settings

    @property
    def p(self):
        a = self.settings["active"]
        return strategies.make_params(a, self.settings["params"][a])

    @property
    def strat(self):
        return strategies.STRATEGIES[self.settings["active"]]

    # ---------- start/stop ----------
    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return
            self.stop_evt.clear()
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
            self.st["running"] = True
            log.info(f"Engine gestart (MODE={MODE})")

    def stop(self):
        self.stop_evt.set()
        self.st["running"] = False
        log.info("Engine gepauzeerd (open posities blijven staan met hun SL/TP)")

    def panic(self):
        """Alles sluiten en pauzeren."""
        self.stop()
        try:
            self.flatten("noodstop via UI")
        except DeribitError as e:
            log.error(f"Noodstop mislukt: {e} – sluit manueel op Deribit!")
            raise

    def trading(self):
        return MODE in ("testnet", "live")

    # ---------- marktdata (ook als engine gepauzeerd is) ----------
    def refresh_market(self):
        candles = self.market.candles(INSTRUMENT, "5")
        closed = candles[:-1]
        ind = indicators(closed, Params())
        with self.lock:
            self.candles, self.ind = candles, ind
            self.st["price"] = candles[-1]["c"]
            self.st["rsi"] = round(ind["rsi"][-1], 1)
            self.st["atr"] = round(ind["atr"][-1], 1)
            c, ef, es, et = closed[-1]["c"], ind["ef"][-1], ind["es"][-1], ind["et"][-1]
            self.st["trend"] = ("op" if c > et and ef > es > et else
                                "neer" if c < et and ef < es < et else "geen")
        return closed, ind

    def refresh_account(self):
        price = self.st["price"]
        if self.trading():
            eq = self.api.equity_btc() * price
            size, avg = self.api.position(INSTRUMENT)
        else:
            eq = self.paper_eq + self._paper_unrealized(price)
            size, avg = (self.paper["size"], self.paper["entry"]) if self.paper else (0, 0)
        today = datetime.now(timezone.utc).date()
        with self.lock:
            if today != self.day:
                self.day = today
                self.st.update(day_start_eq=eq, trades_today=0, halted_today=False)
            if "baseline_eq" not in self.state:
                self.state.update(baseline_eq=eq, baseline_time=datetime.now(timezone.utc).isoformat())
                self._save_state()
                self.st["pnl_since"] = self.state["baseline_time"]
            self.st.update(equity_usd=round(eq, 2), position_usd=size, avg_price=avg,
                           pnl_today_usd=round(eq - self.st["day_start_eq"], 2),
                           pnl_total_usd=round(eq - self.state["baseline_eq"], 2))
            if not size:
                self.st.update(sl=None, tp=None)
        return eq, size

    def _paper_unrealized(self, price):
        if not self.paper:
            return 0.0
        d = 1 if self.paper["size"] > 0 else -1
        return abs(self.paper["size"]) * (price - self.paper["entry"]) / self.paper["entry"] * d

    # ---------- orders ----------
    def flatten(self, reason):
        if self.trading():
            size, _ = self.api.position(INSTRUMENT)
            self.api.cancel_all(INSTRUMENT)
            if size:
                self.api.market("sell" if size > 0 else "buy", INSTRUMENT, abs(size), reduce_only=True)
                log.warning(f"Positie gesloten ({reason}): {size} USD")
        elif self.paper:
            self._close_paper(self.st["price"], reason)
        self.entry_time = None

    def _close_paper(self, price, reason):
        pnl = self._paper_unrealized(price) - abs(self.paper["size"]) * 0.0005 * 2
        self.paper_eq += pnl
        self.state["paper_eq"] = self.paper_eq
        self._save_state()
        log.info(f"[PAPIER] positie gesloten ({reason}) @ {price:.1f}, PnL ${pnl:.2f}")
        journal({"tijd": datetime.now(timezone.utc).isoformat(), "mode": MODE, "actie": "exit",
                 "side": "", "amount_usd": abs(self.paper["size"]), "prijs": round(price, 1),
                 "sl": "", "tp": "", "reden": reason, "pnl_usd": round(pnl, 2)})
        self.paper = None

    def _check_paper_exits(self, candle):
        if not self.paper:
            return
        long = self.paper["size"] > 0
        if (candle["l"] <= self.paper["sl"]) if long else (candle["h"] >= self.paper["sl"]):
            self._close_paper(self.paper["sl"], "SL")
        elif (candle["h"] >= self.paper["tp"]) if long else (candle["l"] <= self.paper["tp"]):
            self._close_paper(self.paper["tp"], "TP")

    # ---------- één cyclus per gesloten candle ----------
    def step(self):
        closed, chart_ind = self.refresh_market()
        p, r, strat = self.p, self.settings["risk"], self.strat
        price = closed[-1]["c"]
        if not self.trading():
            self._check_paper_exits(closed[-1])
        eq, size = self.refresh_account()
        self.st["last_check"] = datetime.now(timezone.utc).isoformat()

        if not self.st["halted_today"] and eq < self.st["day_start_eq"] * (1 - r["daily_loss_pct"] / 100):
            self.st["halted_today"] = True
            self.flatten("dagelijkse verliesgrens")
            log.warning("Dagelijkse verliesgrens bereikt – geen nieuwe trades vandaag.")
            return

        if size:
            if self.entry_time and time.time() - self.entry_time > p.max_bars * 300:
                self.flatten("tijdstop")
            return

        if self.trading() and self.api.open_orders(INSTRUMENT):
            self.api.cancel_all(INSTRUMENT)
        self.entry_time = None

        if self.st["halted_today"] or self.st["trades_today"] >= r["max_trades_day"]:
            return

        ind = strat["prepare"](closed, p)
        s = strat["signal"](closed, ind, len(closed) - 1, p)
        log.info(f"[{strat['label']}] prijs {price:.1f} | RSI {chart_ind['rsi'][-1]:.1f} | "
                 f"ATR {chart_ind['atr'][-1]:.1f} | trend {self.st['trend']} | signaal {s['side'] if s else '-'}")
        if not s:
            return

        long = s["side"] == "buy"
        if (s["sl"] >= price or s["tp"] <= price) if long else (s["sl"] <= price or s["tp"] >= price):
            log.warning(f"Ongeldig signaal genegeerd (SL/TP aan verkeerde kant): {s}")
            return
        stop_pct = abs(price - s["sl"]) / price
        usd = min(eq * r["risk_pct"] / 100 / stop_pct, eq * r["max_leverage"], r["max_position_usd"])
        amount = int(usd // 10 * 10)
        if amount < 10:
            log.info("Positie te klein, overgeslagen.")
            return

        side, exit_side = s["side"], ("sell" if s["side"] == "buy" else "buy")
        sl, tp, avg = s["sl"], s["tp"], price
        if self.trading():
            try:
                self.api.market(side, INSTRUMENT, amount)
                filled, avg = self.api.position(INSTRUMENT)
                amount = abs(filled)
                d_sl, d_tp = abs(price - s["sl"]), abs(price - s["tp"])
                sl = avg - d_sl if side == "buy" else avg + d_sl
                tp = avg + d_tp if side == "buy" else avg - d_tp
                self.api.stop_market(exit_side, INSTRUMENT, amount, round_tick(sl))
                self.api.limit(exit_side, INSTRUMENT, amount, round_tick(tp))
            except DeribitError as e:
                log.error(f"Orderfout: {e} – positie sluiten voor de zekerheid")
                self.flatten("orderfout")
                return
        else:
            self.paper = {"size": amount if side == "buy" else -amount, "entry": price,
                          "sl": sl, "tp": tp}
        self.entry_time = time.time()
        with self.lock:
            self.st["trades_today"] += 1
            self.st.update(sl=round_tick(sl), tp=round_tick(tp),
                           last_signal={"side": side, "strategie": self.settings["active"], "tijd": datetime.now(timezone.utc).isoformat(),
                                        "prijs": avg})
        log.info(f"{'[PAPIER] ' if not self.trading() else ''}ENTRY {side} {amount} USD @ {avg:.1f} "
                 f"SL {sl:.1f} TP {tp:.1f}")
        journal({"tijd": datetime.now(timezone.utc).isoformat(), "mode": MODE, "actie": "entry",
                 "side": side, "amount_usd": amount, "prijs": round(avg, 1), "sl": round_tick(sl),
                 "tp": round_tick(tp), "reden": strat["label"], "pnl_usd": ""})

    def _loop(self):
        errors = 0
        while not self.stop_evt.is_set():
            wait = 300 - time.time() % 300 + 5
            if self.stop_evt.wait(wait):
                break
            try:
                self.step()
                errors, self.st["error"] = 0, None
            except DeribitError as e:
                errors += 1
                self.st["error"] = str(e)
                log.error(f"API-fout ({errors}): {e}")
                if errors >= 5:
                    log.critical("5 fouten op rij – positie sluiten en pauzeren")
                    try:
                        self.flatten("te veel fouten")
                    finally:
                        self.stop()
            except Exception as e:  # onverwacht: niet blind doorhandelen
                self.st["error"] = repr(e)
                log.exception("Onverwachte fout – engine gepauzeerd")
                self.stop()

    def chart(self, n=150):
        with self.lock:
            if not self.ind:
                return {}
            c = self.candles[-n:]
            k = len(self.ind["ef"])
            sl = slice(max(0, k - n + 1), k)
            return {"candles": c, "ema_fast": self.ind["ef"][sl], "ema_slow": self.ind["es"][sl],
                    "ema_trend": self.ind["et"][sl], "sl": self.st["sl"], "tp": self.st["tp"],
                    "entry": self.st["avg_price"] or None}
