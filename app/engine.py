"""Trading-engine van scalpR.

- MODE (dry/testnet/live) komt UITSLUITEND uit de omgeving van de container, niet uit de UI.
- Elke strategie heeft een modus: "uit", "signaal" of "handelen".
  * Alle strategieën die niet "uit" staan, krijgen een VIRTUELE positie (papier), zodat je
    live kunt vergelijken welke strategie het best presteert.
  * Deribit kent per account één nettopositie op BTC-PERPETUAL. Daarom is er maximaal één
    ECHTE positie tegelijk: het eerste signaal van een strategie op "handelen" opent ze.
- Signalen worden enkel bevestigd bij het sluiten van een 5m-candle (geen 'repainting').
  Daarnaast is er elke 15 s een monitor-tick: stops/targets, account, en een
  voorbeeld van signalen die zich in de lopende candle aan het vormen zijn.
"""
import csv
import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone

import backtest
import chartdata
import notify
import strategies
from deribit import Deribit, DeribitError
from strategy import Params, indicators

INSTRUMENT = "BTC-PERPETUAL"
DATA = os.getenv("DATA_DIR", "/data")
os.makedirs(DATA, exist_ok=True)
MODE = os.getenv("MODE", "dry").lower()


def state_dir(data, mode):
    """Echt geld krijgt een eigen map: testnetposities en -resultaten mogen nooit in live terechtkomen.
    Bij de eerste keer live gaan de instellingen mee, maar staat alles wat orders plaatst uit."""
    if mode != "live":
        return data
    live = os.path.join(data, "live")
    os.makedirs(live, exist_ok=True)

    def read(path):
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}
    btc, scan = os.path.join(live, "settings.json"), os.path.join(live, "scanner_settings.json")
    if not os.path.exists(btc):
        old = read(os.path.join(data, "settings.json"))
        modes = {k: ("uit" if old.get("modes", {}).get(k) == "uit" else "signaal") for k in strategies.STRATEGIES}
        with open(btc, "w") as f:
            json.dump({**old, "modes": modes}, f, indent=2)
    if not os.path.exists(scan):
        with open(scan, "w") as f:
            old = read(os.path.join(data, "scanner_settings.json"))
            json.dump({**old, "v": 3, "mode": "signaal", "virtual": False, "autostart": False, "real_start": 300,
                       "max_positions": max(4, int(old.get("max_positions", 4)))}, f)
    return live


STATE_DIR = state_dir(DATA, MODE)
SETTINGS_FILE = os.path.join(STATE_DIR, "settings.json")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
TRADES_FILE = os.path.join(STATE_DIR, "trades.csv")
VIRTUAL_FILE = os.path.join(STATE_DIR, "virtual.csv")
SIGNALS_FILE = os.path.join(STATE_DIR, "signals.csv")

DEFAULT_RISK_PCT = 4.0
# Plafond uit .env; nooit lager dan het standaardrisico (oude .env-templates hadden 2%).
HARD_MAX_RISK = max(float(os.getenv("HARD_MAX_RISK_PCT", "10")), DEFAULT_RISK_PCT)
HARD_MAX_LEV = float(os.getenv("HARD_MAX_LEVERAGE", "5"))
HARD_MAX_POS = float(os.getenv("HARD_MAX_POSITION_USD", "10000"))
DERIBIT_MAX_LEV = 50.0          # BTC-PERPETUAL: maximale hefboom op Deribit
MAINT_MARGIN = 0.006            # ≈ onderhoudsmarge (benadering) voor de liquidatie-check
TICK_SECONDS = 15
TF_MIN = dict(backtest.RESOLUTIONS)   # Deribit-resolutie -> minuten ("1" … "1D")
OFFER_MINUTES = float(os.getenv("OFFER_MINUTES", "5"))  # zo lang kan je een signaal handmatig nemen
VIRTUAL_EQUITY = 10_000.0   # enkel nog als terugval zolang de echte equity onbekend is
FEE = 0.0005  # aangenomen taker-fee voor papier/virtueel, per kant

DEFAULT_RISK = {"risk_pct": DEFAULT_RISK_PCT, "max_leverage": 3.0, "daily_loss_pct": 2.0,
                "max_trades_day": 8, "max_position_usd": 2000.0}
MODES = ("uit", "signaal", "handelen")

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


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def round_tick(x, tick=0.5):
    return round(round(x / tick) * tick, 1)


# ---------------- CSV-journalen ----------------
FIELDS = ["tijd", "mode", "strategie", "actie", "side", "amount_usd", "prijs", "sl", "tp",
          "reden", "pnl_usd", "pnl_pct"]
SIGNAL_FIELDS = ["tijd", "strategie", "modus", "side", "prijs", "sl", "tp", "actie"]


def _append(path, fields, row):
    if os.path.exists(path):
        with open(path) as f:
            header = f.readline().strip().split(",")
        if header != fields:  # oud formaat -> apart bewaren
            base, ext = os.path.splitext(path)
            os.rename(path, f"{base}-oud-{datetime.now():%Y%m%d-%H%M%S}{ext}")
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in fields})


def journal(row, path=TRADES_FILE):
    _append(path, FIELDS, row)


def _read(path, limit):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))[-limit:][::-1]


def read_trades(limit=200):
    return _read(TRADES_FILE, limit)


def read_signals(limit=100):
    return _read(SIGNALS_FILE, limit)


def _stats(path, baseline_usd):
    if not os.path.exists(path):
        return {}
    by_label = {v["label"]: k for k, v in strategies.STRATEGIES.items()}
    stats, last = {}, None
    with open(path) as f:
        for r in csv.DictReader(f):
            sid = r.get("strategie") or by_label.get(r.get("reden", ""))
            if r.get("actie") == "entry":
                last = sid or last
                continue
            sid = sid or last
            if r.get("actie") != "exit" or not sid or r.get("pnl_usd") in ("", None):
                continue
            pnl = float(r["pnl_usd"])
            d = stats.setdefault(sid, {"trades": 0, "wins": 0, "pnl_usd": 0.0})
            d["trades"] += 1
            d["wins"] += pnl > 0
            d["pnl_usd"] += pnl
    return {sid: {"trades": d["trades"], "winrate": round(d["wins"] / d["trades"] * 100, 1),
                  "pnl_usd": round(d["pnl_usd"], 2),
                  "pnl_pct": round(d["pnl_usd"] / baseline_usd * 100, 2) if baseline_usd else None}
            for sid, d in stats.items()}


def realized(path):
    """Som van gerealiseerde PnL (exits) in een journaal: (totaal, vandaag, #exits, #exits vandaag).
    'Vandaag' volgens de lokale tijd van de container (TZ)."""
    if not os.path.exists(path):
        return 0.0, 0.0, 0, 0
    today = datetime.now().astimezone().date()
    tot = day = 0.0
    n = nd = 0
    with open(path) as f:
        for r in csv.DictReader(f):
            if r.get("actie") != "exit" or r.get("pnl_usd") in ("", None):
                continue
            v = float(r["pnl_usd"])
            tot += v; n += 1
            try:
                if datetime.fromisoformat(r["tijd"]).astimezone().date() == today:
                    day += v; nd += 1
            except ValueError:
                pass
    return tot, day, n, nd


def strategy_stats(baseline_usd):
    """Per strategie: echte trades (trades.csv) en virtuele trades (virtual.csv), sinds laatste reset."""
    real = _stats(TRADES_FILE, baseline_usd)
    virt = _stats(VIRTUAL_FILE, baseline_usd or VIRTUAL_EQUITY)
    out = []
    for sid, v in strategies.STRATEGIES.items():
        out.append({"id": sid, "label": v["label"], "echt": real.get(sid), "virtueel": virt.get(sid)})
    return out


def check_exit(pos, candles):
    """Raakt een candle sinds de entry de SL of TP? Conservatief: SL eerst."""
    long = pos["side"] == "buy"
    for c in candles:
        if c["t"] < pos["entry_candle"]:
            continue
        if (c["l"] <= pos["sl"]) if long else (c["h"] >= pos["sl"]):
            return pos["sl"], "SL"
        if (c["h"] >= pos["tp"]) if long else (c["l"] <= pos["tp"]):
            return pos["tp"], "TP"
    return None, None


class Engine:
    def __init__(self):
        if MODE == "live" and os.getenv("CONFIRM_LIVE") != "JA_IK_BEGRIJP_HET_RISICO":
            raise SystemExit("MODE=live vereist CONFIRM_LIVE=JA_IK_BEGRIJP_HET_RISICO")
        if MODE not in ("dry", "testnet", "live"):
            raise SystemExit(f"Onbekende MODE={MODE}")
        self.api = Deribit(os.getenv("DERIBIT_CLIENT_ID"), os.getenv("DERIBIT_CLIENT_SECRET"),
                           testnet=(MODE != "live"))
        # Marktdata (signalen, virtuele posities, grafiek) ALTIJD van mainnet: de testnet-koers
        # wijkt soms duizenden dollars af. Testnet-orders gebruiken %-afstanden t.o.v. de testnet-fill.
        self.market = Deribit(testnet=False)
        self.tf_cache = {}
        self.last_eval = {}   # sid -> starttijd van de laatst geëvalueerde gesloten candle
        self.lock = threading.RLock()
        self.cycle = threading.RLock()  # tick() en step() nooit tegelijk
        self.thread = None
        self.stop_evt = threading.Event()
        self.load_settings()
        self.state = self._load_state()
        self.st = {
            "mode": MODE, "running": False, "price": None, "equity_usd": None,
            "position_usd": 0, "avg_price": 0, "sl": None, "tp": None,
            "day_start_eq": None, "pnl_today_usd": 0.0, "trades_today": 0,
            "halted_today": False, "last_signal": None, "last_check": None, "last_tick": None,
            "rsi": None, "atr": None, "trend": None, "error": None,
            "pnl_total_usd": 0.0, "pnl_since": self.state.get("baseline_time"),
            "started_at": None, "next_check": None, "last_result": None,
            "open_trade": self.state.get("open_trade"), "virtual": {}, "forming": [],
            "notify": notify.enabled(),
        }
        self.day = None
        self.day_start_u = None
        self.exit_reason = None
        self.paper = self.state.get("paper")  # dry-mode echte (papieren) positie
        self.paper_eq = float(self.state.get("paper_eq", 10_000.0))
        self.virtual = self.state.get("virtual", {})  # sid -> positie
        self.offers = self.state.get("offers", {})    # id -> signaal dat je handmatig kan nemen
        self.candles, self.ind = [], None

    # ---------- persistente status ----------
    def _load_state(self):
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            return {}

    def _save_state(self):
        self.state["virtual"] = self.virtual
        self.state["offers"] = self.offers
        tmp = STATE_FILE + ".tmp"
        json.dump(self.state, open(tmp, "w"), indent=2)
        os.replace(tmp, STATE_FILE)

    def reset_pnl(self, archive=True):
        """PnL op nul: nieuwe basis = huidige equity. Journalen worden gearchiveerd,
        virtuele posities gesloten."""
        with self.lock:
            if not self.trading():
                if self.paper:
                    self._close_paper(self.st["price"], "PnL-reset")
                self.paper_eq = 10_000.0
            u = self.state.get("last_u") if self.trading() else self.paper_eq
            if u is None or self.st["price"] is None:
                raise RuntimeError("Nog geen equity bekend – probeer over enkele seconden opnieuw")
            eq = u * self._conv()
            self.virtual = {}
            t = now_iso()
            self.state.update(baseline_u=u, baseline_usd=eq, baseline_time=t, paper_eq=self.paper_eq)
            self._save_state()
            self.day_start_u = u
            self.st.update(pnl_realized_today=0.0, pnl_realized_total=0.0, real_closed_today=0, real_closed_total=0,
                           virt_pnl_total=0.0, virt_realized=0.0, virt_open_usd=0.0, virt_closed=0, virt_open_n=0)
            self.st.update(day_start_eq=eq, pnl_today_usd=0.0, pnl_total_usd=0.0, pnl_since=t,
                           trades_today=0, halted_today=False, equity_usd=round(eq, 2), virtual={})
            if archive:
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                for path in (TRADES_FILE, VIRTUAL_FILE, SIGNALS_FILE):
                    if os.path.exists(path):
                        base, ext = os.path.splitext(path)
                        os.rename(path, f"{base}-{stamp}{ext}")
        log.warning(f"PnL gereset – nieuwe basis ${eq:,.2f}")

    # ---------- instellingen ----------
    def load_settings(self):
        s = {"risk": dict(DEFAULT_RISK), "params": strategies.default_params(),
             "modes": {k: ("handelen" if k == strategies.DEFAULT else "signaal")
                       for k in strategies.STRATEGIES},
             "tf": {k: "5" for k in strategies.STRATEGIES}}
        if os.path.exists(SETTINGS_FILE):
            try:
                saved = json.load(open(SETTINGS_FILE))
                s["risk"].update(saved.get("risk", {}))
                if not saved.get("risk_v2"):          # eenmalig: nieuw standaardrisico 4%
                    s["risk"]["risk_pct"] = DEFAULT_RISK_PCT
                if "strategy" in saved:  # formaat v1.0.x
                    s["params"]["trend_pullback"].update(saved["strategy"])
                for k, v in saved.get("params", {}).items():
                    if k in s["params"]:
                        s["params"][k].update(v)
                s["tf"].update({k: str(v) for k, v in saved.get("tf", {}).items() if k in s["tf"]})
                if "modes" in saved:
                    s["modes"].update({k: v for k, v in saved["modes"].items() if k in s["modes"]})
                elif saved.get("active") in strategies.STRATEGIES:  # formaat v1.1/v1.2
                    s["modes"] = {k: ("handelen" if k == saved["active"] else "signaal")
                                  for k in strategies.STRATEGIES}
            except Exception as e:
                log.error(f"settings.json onleesbaar: {e}")
        self.settings = self._clamp(s)

    def _clamp(self, s):
        r = s["risk"]
        r["risk_pct"] = min(max(float(r["risk_pct"]), 0.05), HARD_MAX_RISK)
        r["max_leverage"] = min(max(float(r["max_leverage"]), 0.1), HARD_MAX_LEV, DERIBIT_MAX_LEV)
        r["max_position_usd"] = min(max(float(r["max_position_usd"]), 10), HARD_MAX_POS)
        r["daily_loss_pct"] = min(max(float(r["daily_loss_pct"]), 0.1), 20)
        r["max_trades_day"] = int(min(max(int(r["max_trades_day"]), 0), 100))
        s["params"] = {k: asdict(strategies.make_params(k, v)) for k, v in s["params"].items()
                       if k in strategies.STRATEGIES}
        s["modes"] = {k: (s["modes"].get(k) if s["modes"].get(k) in MODES else "uit")
                      for k in strategies.STRATEGIES}
        s["tf"] = {k: (str(s.get("tf", {}).get(k)) if str(s.get("tf", {}).get(k)) in TF_MIN else "5")
                   for k in strategies.STRATEGIES}
        s["risk_v2"] = True
        return s

    def save_settings(self, new):
        with self.lock:
            params = {k: dict(v) for k, v in self.settings["params"].items()}
            for k, v in new.get("params", {}).items():
                if k in strategies.STRATEGIES:
                    params.setdefault(k, {}).update(v)
            modes = {**self.settings["modes"], **new.get("modes", {})}
            tfs = {**self.settings["tf"], **{k: str(v) for k, v in new.get("tf", {}).items()}}
            s = {"risk": {**self.settings["risk"], **new.get("risk", {})}, "params": params, "modes": modes, "tf": tfs}
            self.settings = self._clamp(s)
            # virtuele posities van uitgezette strategieën sluiten
            for sid in [k for k in self.virtual if self.settings["modes"][k] == "uit"]:
                self._close_virtual(sid, self.st["price"], "strategie uitgezet")
            tmp = SETTINGS_FILE + ".tmp"
            json.dump(self.settings, open(tmp, "w"), indent=2)
            os.replace(tmp, SETTINGS_FILE)
            log.info("Instellingen bijgewerkt: " + ", ".join(
                f"{strategies.STRATEGIES[k]['label']}={v}/{self.tf_label(k)}" for k, v in self.settings["modes"].items()))
        return self.settings

    def reset_settings(self, scope="strategies"):
        """Terug naar de standaardinstellingen. scope: 'strategies' (parameters + timeframes),
        'risk' (risico-instellingen) of 'all' (beide). De modi (uit/signaal/handelen) blijven staan."""
        new = {}
        if scope in ("strategies", "all"):
            new["params"] = strategies.default_params()
            new["tf"] = {k: "5" for k in strategies.STRATEGIES}
        if scope in ("risk", "all"):
            new["risk"] = dict(DEFAULT_RISK)
        with self.lock:
            if "params" in new:
                self.settings["params"] = {}
            res = self.save_settings(new)
        log.warning(f"Instellingen teruggezet naar standaard ({scope})")
        return res

    def params(self, sid):
        return strategies.make_params(sid, self.settings["params"][sid])

    def tf_min(self, sid):
        return TF_MIN[self.settings["tf"][sid]]

    def tf_label(self, sid):
        m = self.tf_min(sid)
        return "1d" if m == 1440 else f"{m // 60}u" if m >= 60 else f"{m}m"

    def candles_tf(self, res, max_age=10):
        """Candles van mainnet voor een timeframe (laatste ≈450), kort gecachet."""
        hit = self.tf_cache.get(res)
        if hit and time.time() - hit[0] < max_age:
            return hit[1]
        tfms = TF_MIN[res] * 60_000
        end = int(time.time() * 1000)
        c = self.market.candles(INSTRUMENT, res, end - 450 * tfms, end)
        self.tf_cache[res] = (time.time(), c)
        return c

    @staticmethod
    def closed_only(candles, res):
        tfms = TF_MIN[res] * 60_000
        now = time.time() * 1000
        return [c for c in candles if c["t"] + tfms <= now + 1000]

    def next_close(self):
        """Seconden tot de eerstvolgende candle-close van een ingeschakelde strategie."""
        now = time.time()
        secs = [TF_MIN[self.settings["tf"][sid]] * 60 for sid in self.enabled()] or [300]
        return min(t - now % t for t in secs)

    def enabled(self):
        return [k for k, m in self.settings["modes"].items() if m != "uit"]

    # ---------- start/stop ----------
    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return
            self.stop_evt.clear()
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.st.update(running=True, started_at=now_iso(),
                           last_result="gestart – eerste controle loopt…", next_check=None)
            self.thread.start()
            log.info(f"Engine gestart (MODE={MODE})")

    def stop(self):
        self.stop_evt.set()
        self.st.update(running=False, next_check=None, started_at=None)
        log.info("Engine gepauzeerd (echte positie blijft staan met haar SL/TP)")

    def close_position(self):
        """Echte positie (en haar SL/TP-orders) handmatig sluiten, zonder de bot te pauzeren."""
        with self.cycle:
            if not (self.st["position_usd"] or self.paper or self.state.get("open_trade")):
                raise RuntimeError("er staat geen positie open")
            self.flatten("handmatig gesloten")
            self.refresh_account()
        log.info("Positie handmatig gesloten via de UI")

    def panic(self):
        self.stop()
        try:
            self.flatten("noodstop via UI")
        except DeribitError as e:
            log.error(f"Noodstop mislukt: {e} – sluit manueel op Deribit!")
            raise

    def trading(self):
        return MODE in ("testnet", "live")

    # ---------- marktdata / account ----------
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
        return candles

    def _conv(self):
        """Equity-eenheid -> USD. Testnet/live staat in BTC (invers contract): PnL wordt in BTC
        gemeten en tegen de huidige prijs omgerekend, zodat koersstijging geen 'winst' is."""
        return self.st["price"] if self.trading() else 1.0

    def refresh_account(self):
        price = self.st["price"]
        if self.trading():
            u = self.api.equity_btc()
            size, avg = self.api.position(INSTRUMENT)
        else:
            u = self.paper_eq + self._paper_unrealized(price)
            size, avg = (self.paper["size"], self.paper["entry"]) if self.paper else (0, 0)
        conv = self._conv()
        eq = u * conv
        today = datetime.now(timezone.utc).date()
        with self.lock:
            if today != self.day or self.day_start_u is None:
                self.day, self.day_start_u = today, u
                self.st.update(day_start_eq=eq, trades_today=0, halted_today=False)
            if "baseline_u" not in self.state:
                if not self.trading() and "baseline_eq" in self.state:
                    self.state["baseline_u"] = self.state["baseline_eq"]
                else:
                    self.state.update(baseline_u=u, baseline_time=now_iso())
                self.state["baseline_usd"] = self.state["baseline_u"] * conv
                self.st["pnl_since"] = self.state["baseline_time"]
            self.state["last_u"] = u
            ot = self.state.get("open_trade")
            if self.trading() and ot and not size:
                self._record_live_exit(ot, u, price)
            self._save_state()
            # open (niet-gerealiseerde) PnL van de echte positie
            ot = self.state.get("open_trade") or {}
            detail = None
            if self.trading():
                lp = (getattr(self.api, "last_position", None) or {}) if size else {}
                mark = lp.get("mark_price") or price or 0
                fl = lp.get("floating_profit_loss") or 0.0                   # BTC
                im = lp.get("initial_margin") or 0.0                          # BTC
                open_pnl = fl * mark if size else 0.0                         # zoals Deribit het toont
                if size:
                    detail = {"bron": "deribit", "size_usd": size, "size_btc": lp.get("size_currency"),
                              "entry": round(avg, 1), "mark": round(mark, 1), "pnl_usd": round(open_pnl, 2),
                              "roe_pct": round(fl / im * 100, 2) if im else None,
                              "liq": lp.get("estimated_liquidation_price"), "leverage": lp.get("leverage")}
            else:
                open_pnl = self._paper_unrealized(price)
                if size:
                    detail = {"bron": "papier", "size_usd": size, "size_btc": round(abs(size) / price, 4) if price else None,
                              "entry": round(avg, 1), "mark": round(price, 1), "pnl_usd": round(open_pnl, 2),
                              "roe_pct": None, "liq": None, "leverage": None}
            if detail:
                detail.update(strategy=ot.get("strategy"), label=ot.get("label"),
                              pct_equity=round(open_pnl / eq * 100, 2) if eq else None,
                              sl=self.st.get("sl"), tp=self.st.get("tp"))
            self.st["position_detail"] = detail
            r_tot, r_day, n_tot, n_day = realized(TRADES_FILE)
            v_tot, v_day, vn_tot, _ = realized(VIRTUAL_FILE)
            v_open = sum(x["pnl_usd"] for x in self.st.get("virtual", {}).values())
            self.st["equity_btc"] = round(u if self.trading() else (eq / price if price else 0), 6)
            self.st.update(equity_usd=round(eq, 2), position_usd=size, avg_price=avg,
                           # echte trades: gerealiseerd (journaal sinds reset) + open positie
                           pnl_today_usd=round(r_day + open_pnl, 2), pnl_total_usd=round(r_tot + open_pnl, 2),
                           pnl_open_usd=round(open_pnl, 2), pnl_realized_today=round(r_day, 2),
                           pnl_realized_total=round(r_tot, 2), real_closed_total=n_tot, real_closed_today=n_day,
                           # virtueel apart
                           virt_pnl_total=round(v_tot + v_open, 2), virt_realized=round(v_tot, 2),
                           virt_open_usd=round(v_open, 2), virt_closed=vn_tot, virt_open_n=len(self.virtual),
                           # equity-verandering vandaag (voor de dagelijkse verliesgrens)
                           eq_pnl_today_usd=round((u - self.day_start_u) * conv, 2),
                           open_trade=self.state.get("open_trade"))
            if not size:
                self.st.update(sl=None, tp=None)
        return eq, size

    def _record_live_exit(self, ot, u, price):
        pnl = (u - ot["u_before"]) * price
        reason = self.exit_reason or ("TP" if pnl > 0 else "SL")
        self.exit_reason = None
        pct = pnl / (ot["u_before"] * price) * 100
        log.info(f"Positie gesloten ({reason}) – {ot['label']}: PnL ${pnl:.2f} ({pct:+.2f}%)")
        journal({"tijd": now_iso(), "mode": MODE, "strategie": ot["strategy"], "actie": "exit",
                 "side": ot["side"], "amount_usd": ot["amount"], "prijs": round(price, 1),
                 "reden": reason, "pnl_usd": round(pnl, 2), "pnl_pct": round(pct, 3)})
        self.st["last_result"] = f"positie gesloten ({reason}): {'+' if pnl >= 0 else ''}${pnl:.2f}"
        notify.send(f"scalpR: positie gesloten ({reason}) – {ot['label']}: "
                    f"{'+' if pnl >= 0 else ''}${pnl:.2f} ({pct:+.2f}%)")
        self.state["open_trade"] = None

    def _paper_unrealized(self, price):
        if not self.paper:
            return 0.0
        d = 1 if self.paper["size"] > 0 else -1
        return abs(self.paper["size"]) * (price - self.paper["entry"]) / self.paper["entry"] * d

    # ---------- echte orders ----------
    def flatten(self, reason):
        if self.trading():
            size, _ = self.api.position(INSTRUMENT)
            self.api.cancel_all(INSTRUMENT)
            if size:
                self.exit_reason = reason
                self.api.market("sell" if size > 0 else "buy", INSTRUMENT, abs(size), reduce_only=True)
                log.warning(f"Positie gesloten ({reason}): {size} USD")
                self.refresh_account()
        elif self.paper:
            self._close_paper(self.st["price"], reason)

    def _close_paper(self, price, reason):
        pnl = self._paper_unrealized(price) - abs(self.paper["size"]) * FEE * 2
        ot = self.state.get("open_trade") or {}
        before = ot.get("u_before", self.paper_eq)
        self.paper_eq += pnl
        log.info(f"[PAPIER] positie gesloten ({reason}) @ {price:.1f}, PnL ${pnl:.2f}")
        journal({"tijd": now_iso(), "mode": MODE, "strategie": ot.get("strategy", ""), "actie": "exit",
                 "side": "buy" if self.paper["size"] > 0 else "sell", "amount_usd": abs(self.paper["size"]),
                 "prijs": round(price, 1), "reden": reason, "pnl_usd": round(pnl, 2),
                 "pnl_pct": round(pnl / before * 100, 3)})
        self.st["last_result"] = f"[papier] positie gesloten ({reason}): {'+' if pnl >= 0 else ''}${pnl:.2f}"
        notify.send(f"scalpR [papier]: positie gesloten ({reason}) – {ot.get('label', '')}: "
                    f"{'+' if pnl >= 0 else ''}${pnl:.2f}")
        self.paper = None
        self.state.update(paper_eq=self.paper_eq, paper=None, open_trade=None)
        self._save_state()

    @staticmethod
    def safe_leverage(stop_pct):
        """Hoogste hefboom waarbij de liquidatieprijs nog ruim (25%) voorbij de stop ligt.
        Liquidatie-afstand ≈ 1/hefboom − onderhoudsmarge."""
        return 1 / (stop_pct * 1.25 + MAINT_MARGIN)

    def position_usd(self, eq, stop_pct):
        """Positiegrootte volgens de risico-instellingen + liquidatie-beveiliging. -> (usd, verkleind?)"""
        r = self.settings["risk"]
        usd = min(eq * r["risk_pct"] / 100 / stop_pct, eq * r["max_leverage"], r["max_position_usd"])
        safe = eq * self.safe_leverage(stop_pct)
        return (safe, True) if usd > safe else (usd, False)

    def _enter_real(self, sid, s, price, eq, candle_t, manual=False):
        r, label = self.settings["risk"], strategies.STRATEGIES[sid]["label"] + (" (handmatig)" if manual else "")
        stop_pct = abs(price - s["sl"]) / price
        usd, reduced = self.position_usd(eq, stop_pct)
        if reduced:
            log.warning(f"Positie verkleind naar ${usd:,.0f}: anders zou de liquidatie vóór "
                        f"de stop ({stop_pct * 100:.2f}%) liggen")
        amount = int(usd // 10 * 10)
        if amount < 10:
            return "positie te klein"
        side, exit_side = s["side"], ("sell" if s["side"] == "buy" else "buy")
        sl, tp, avg = s["sl"], s["tp"], price
        if self.trading():
            try:
                self.api.market(side, INSTRUMENT, amount)
                filled, avg = self.api.position(INSTRUMENT)
                amount = abs(filled)
                # %-afstanden: werkt ook als de testnet-koers ver van mainnet ligt
                p_sl, p_tp = abs(price - s["sl"]) / price, abs(price - s["tp"]) / price
                sl = avg * (1 - p_sl) if side == "buy" else avg * (1 + p_sl)
                tp = avg * (1 + p_tp) if side == "buy" else avg * (1 - p_tp)
                self.api.stop_market(exit_side, INSTRUMENT, amount, round_tick(sl))
                self.api.limit(exit_side, INSTRUMENT, amount, round_tick(tp))
            except DeribitError as e:
                log.error(f"Orderfout: {e} – positie sluiten voor de zekerheid")
                self.flatten("orderfout")
                return f"orderfout: {e}"
        else:
            self.paper = {"size": amount if side == "buy" else -amount, "entry": price, "sl": sl,
                          "tp": tp, "side": side, "entry_candle": candle_t}
        with self.lock:
            self.state["open_trade"] = {
                "strategy": sid, "label": label, "side": side, "amount": amount,
                "entry_time": time.time(), "entry": round(avg, 1),
                "u_before": self.state.get("last_u") if self.trading() else self.paper_eq,
                "tf_min": self.tf_min(sid), "ref_entry": round(price, 1), "ref_sl": round(s["sl"], 1),
                "ref_tp": round(s["tp"], 1),
            }
            self.state["paper"] = self.paper
            self._save_state()
            self.st["trades_today"] += 1
            self.st.update(sl=round_tick(sl), tp=round_tick(tp), open_trade=self.state["open_trade"])
        log.info(f"{'[PAPIER] ' if not self.trading() else ''}ENTRY {label}: {side} {amount} USD "
                 f"@ {avg:.1f} SL {sl:.1f} TP {tp:.1f}")
        journal({"tijd": now_iso(), "mode": MODE, "strategie": sid, "actie": "entry", "side": side,
                 "amount_usd": amount, "prijs": round(avg, 1), "sl": round_tick(sl), "tp": round_tick(tp),
                 "reden": label})
        notify.send(f"scalpR{' [papier]' if not self.trading() else ''}: {label} opent {side.upper()} "
                    f"{amount} USD @ {avg:.1f} (SL {sl:.1f}, TP {tp:.1f})")
        return None

    # ---------- virtuele posities (per strategie) ----------
    def _open_virtual(self, sid, s, price, candle_t):
        """Virtuele positie zoals een echte trade nu zou zijn: zelfde grootte, op basis van je
        werkelijk beschikbare equity (dry: papieren rekening, testnet/live: Deribit-saldo)."""
        eq = self.st.get("equity_usd") or VIRTUAL_EQUITY
        stop_pct = abs(price - s["sl"]) / price
        size, _ = self.position_usd(eq, stop_pct)
        self.virtual[sid] = {"side": s["side"], "entry": price, "sl": s["sl"], "tp": s["tp"],
                             "size": size, "entry_time": time.time(), "entry_candle": candle_t,
                             "tf_min": self.tf_min(sid), "eq": eq}
        _append(VIRTUAL_FILE, FIELDS, {"tijd": now_iso(), "mode": "virtueel", "strategie": sid,
                                       "actie": "entry", "side": s["side"], "amount_usd": round(size),
                                       "prijs": round(price, 1), "sl": round_tick(s["sl"]),
                                       "tp": round_tick(s["tp"]), "reden": strategies.STRATEGIES[sid]["label"]})

    def _close_virtual(self, sid, price, reason):
        v = self.virtual.pop(sid, None)
        if not v or price is None:
            return
        d = 1 if v["side"] == "buy" else -1
        pnl = v["size"] * (price - v["entry"]) / v["entry"] * d - v["size"] * FEE * 2
        _append(VIRTUAL_FILE, FIELDS, {"tijd": now_iso(), "mode": "virtueel", "strategie": sid,
                                       "actie": "exit", "side": v["side"], "amount_usd": round(v["size"]),
                                       "prijs": round(price, 1), "reden": reason, "pnl_usd": round(pnl, 2),
                                       "pnl_pct": round(pnl / v.get("eq", VIRTUAL_EQUITY) * 100, 3)})
        log.info(f"[virtueel] {strategies.STRATEGIES[sid]['label']} gesloten ({reason}): ${pnl:.2f}")
        self._save_state()

    def _update_virtuals(self, candles, running):
        price = candles[-1]["c"]
        for sid in list(self.virtual):
            v = self.virtual[sid]
            eq_now = self.st.get("equity_usd")
            if "eq" not in v and eq_now:                # geopend vóór v1.9.2 (op $10.000): herschalen
                v["size"], _ = self.position_usd(eq_now, abs(v["entry"] - v["sl"]) / v["entry"])
                v["eq"] = eq_now
                log.info(f"Virtuele positie {sid} herschaald naar ${v['size']:,.0f} op equity ${eq_now:,.0f}")
                self._save_state()
            if abs(v["entry"] - price) / price > 0.2:   # bv. geopend op een afwijkende testnet-koers
                self.virtual.pop(sid)
                log.warning(f"Virtuele positie {sid} @ {v['entry']:.1f} verwijderd: wijkt >20% af van de "
                            f"marktprijs {price:.1f} (oude testnet-koers)")
                self._save_state()
                continue
            long = v["side"] == "buy"
            px, why = check_exit(v, candles)
            if px is None and ((price <= v["sl"]) if long else (price >= v["sl"])):
                px, why = price, "SL"          # vangnet: koers staat al voorbij de stop
            if px is not None:
                self._close_virtual(sid, px, why)
        out = {}
        for sid, v in self.virtual.items():
            d = 1 if v["side"] == "buy" else -1
            pnl = v["size"] * (price - v["entry"]) / v["entry"] * d
            risk = v["size"] * abs(v["entry"] - v["sl"]) / v["entry"]
            out[sid] = {"side": v["side"], "entry": round(v["entry"], 1), "sl": round(v["sl"], 1),
                        "tp": round(v["tp"], 1), "size": round(v["size"]), "pnl_usd": round(pnl, 2),
                        "pnl_pct": round(pnl / v.get("eq", VIRTUAL_EQUITY) * 100, 2), "r": round(pnl / risk, 2) if risk else None,
                        "eq": round(v.get("eq", VIRTUAL_EQUITY)),
                        "sinds": datetime.fromtimestamp(v["entry_time"], tz=timezone.utc).isoformat(),
                        "tf_min": v.get("tf_min", 5)}
        self.st["virtual"] = out

    # ---------- handmatig een signaal nemen ----------
    def _offer_problem(self, o, price):
        if time.time() > o["expires"]:
            return "verlopen"
        if self.st["position_usd"] or self.state.get("open_trade"):
            return "er staat al een positie open"
        if self.st["halted_today"]:
            return "dagelijkse verliesgrens bereikt"
        if self.st["trades_today"] >= self.settings["risk"]["max_trades_day"]:
            return "max. trades vandaag bereikt"
        if price is None:
            return "geen actuele prijs"
        long = o["side"] == "buy"
        if (price <= o["sl"] or price >= o["tp"]) if long else (price >= o["sl"] or price <= o["tp"]):
            return "koers staat al voorbij de stop of het target"
        # niet meer instappen als al meer dan de helft van de weg naar het target afgelegd is
        if abs(price - o["price"]) > 0.5 * abs(o["tp"] - o["price"]) and ((price > o["price"]) == long):
            return "koers is al te ver richting target gelopen"
        return None

    def offers_view(self):
        price = self.st["price"]
        return [{**o, "probleem": self._offer_problem(o, price), "seconden": max(0, int(o["expires"] - time.time()))}
                for o in sorted(self.offers.values(), key=lambda x: x["tijd"], reverse=True)]

    def take_offer(self, oid):
        with self.cycle:
            o = self.offers.get(oid)
            if not o:
                raise RuntimeError("signaal niet (meer) beschikbaar")
            self.refresh_market()
            eq, size = self.refresh_account()
            price = self.st["price"]
            prob = self._offer_problem(o, price)
            if prob:
                raise RuntimeError(prob)
            s = {"side": o["side"], "sl": o["sl"], "tp": o["tp"]}
            err = self._enter_real(o["strategy"], s, price, eq, self.candles[-1]["t"], manual=True)
            if err:
                raise RuntimeError(err)
            self.offers.pop(oid, None)
            self.refresh_account()
            o["genomen"] = now_iso()
            self.state.setdefault("taken_offers", []).append(oid)
            self.state["taken_offers"] = self.state["taken_offers"][-200:]
            self._save_state()
            self.st["last_result"] = f"handmatig genomen: {o['label']} {o['side'].upper()} @ {price:.1f}"
            log.info(f"Signaal handmatig genomen: {o['label']} {o['side']} @ {price:.1f} (signaal @ {o['price']:.1f})")
            return {"ok": True, "prijs": price}

    # ---------- monitor-tick (elke 15 s, ook als de bot gepauzeerd is) ----------
    def tick(self):
        with self.cycle:
            self._tick()

    def _tick(self):
        candles = self.refresh_market()
        running = self.st["running"]
        with self.lock:
            # papieren echte positie: SL/TP binnen de lopende candle
            if self.paper and not self.trading():
                px, why = check_exit({"entry_candle": candles[-1]["t"], **self.paper}, candles)
                if px is not None:
                    self._close_paper(px, why)
            self._update_virtuals(candles, running)
        eq, size = self.refresh_account()
        ot = self.state.get("open_trade")
        # geen tijdstop: een positie sluit enkel op SL, TP of handmatig
        # voorbeeld: signalen die zich in de lopende candle vormen (niet verhandeld)
        forming = []
        if running:
            for sid in self.enabled():
                st, p = strategies.STRATEGIES[sid], self.params(sid)
                try:
                    cs = self.candles_tf(self.settings["tf"][sid], max_age=TICK_SECONDS)
                    s = st["signal"](cs, st["prepare"](cs, p), len(cs) - 1, p)
                except Exception:
                    s = None
                if s:
                    forming.append({"id": sid, "label": st["label"], "side": s["side"], "tf": self.tf_label(sid)})
        self.offers = {k: v for k, v in self.offers.items() if v["expires"] > time.time() - 3600}
        self.st.update(forming=forming, last_tick=now_iso(), offers=self.offers_view(),
                       taken_offers=self.state.get("taken_offers", [])[-50:])

    # ---------- candle-close: signalen bevestigen ----------
    def step(self, first=False, force=False):
        """force=True: alle strategieën nu evalueren (tests / handmatig)."""
        with self.cycle:
            self._step(first, force)

    def _step(self, first=False, force=False):
        candles = self.refresh_market()
        closed = candles[:-1]
        price = closed[-1]["c"]
        r = self.settings["risk"]
        with self.lock:
            if self.paper and not self.trading():
                px, why = check_exit({"entry_candle": closed[-1]["t"], **self.paper}, closed)
                if px is not None:
                    self._close_paper(px, why)
            self._update_virtuals(closed, True)
        eq, size = self.refresh_account()

        if not self.st["halted_today"] and min(self.st["pnl_today_usd"], self.st.get("eq_pnl_today_usd", 0)) \
                < -self.st["day_start_eq"] * r["daily_loss_pct"] / 100:
            self.st["halted_today"] = True
            self.flatten("dagelijkse verliesgrens")
            log.warning("Dagelijkse verliesgrens bereikt – geen nieuwe echte trades vandaag.")
            notify.send("scalpR: dagelijkse verliesgrens bereikt – geen echte trades meer vandaag")
            size = 0

        if not size and self.trading() and self.api.open_orders(INSTRUMENT):
            self.api.cancel_all(INSTRUMENT)

        price = self.st["price"] or price          # actuele koers (mainnet)
        entry_candle = candles[-1]["t"]           # lopende 5m-candle: daar begint de positie
        boundary = int(time.time() // 60 * 60)
        results, checked, by_tf = [], [], {}
        for sid in self.enabled():
            res = self.settings["tf"][sid]
            tfsec = TF_MIN[res] * 60
            if not (first or force) and boundary % min(tfsec, 3600) != 0:
                continue                          # candle van deze timeframe is nog niet gesloten
            if res not in by_tf:
                by_tf[res] = self.closed_only(self.candles_tf(res, max_age=0), res)
            tclosed = by_tf[res]
            if len(tclosed) < 30 or self.last_eval.get(sid) == tclosed[-1]["t"]:
                continue                          # geen nieuwe gesloten candle -> niet dubbel signaleren
            self.last_eval[sid] = tclosed[-1]["t"]
            checked.append(f"{strategies.STRATEGIES[sid]['label']} ({self.tf_label(sid)})")
            mode = self.settings["modes"][sid]
            st, p = strategies.STRATEGIES[sid], self.params(sid)
            s = st["signal"](tclosed, st["prepare"](tclosed, p), len(tclosed) - 1, p)
            if not s:
                continue
            stale = first and time.time() - (tclosed[-1]["t"] / 1000 + tfsec) > 90
            long = s["side"] == "buy"
            if (s["sl"] >= price or s["tp"] <= price) if long else (s["sl"] <= price or s["tp"] >= price):
                log.warning(f"Ongeldig signaal genegeerd ({st['label']}): {s}")
                continue
            if stale:
                results.append(f"{st['label']}: signaal op oude candle genegeerd")
                continue
            # virtuele positie per strategie
            if sid not in self.virtual:
                self._open_virtual(sid, s, price, entry_candle)
            # echte positie: één tegelijk, enkel voor strategieën op 'handelen'
            if mode != "handelen":
                actie = "enkel signaal"
                if not (size or self.state.get("open_trade")) and not self.st["halted_today"] \
                        and self.st["trades_today"] < r["max_trades_day"]:
                    actie = "enkel signaal – handmatig te nemen"
            elif size or self.state.get("open_trade"):
                actie = "niet gehandeld: er staat al een positie open"
            elif self.st["halted_today"]:
                actie = "niet gehandeld: dagelijkse verliesgrens"
            elif self.st["trades_today"] >= r["max_trades_day"]:
                actie = "niet gehandeld: max. trades vandaag"
            else:
                err = self._enter_real(sid, s, price, eq, entry_candle)
                actie = f"niet gehandeld: {err}" if err else "gehandeld"
                if not err:
                    size = 1
            row = {"tijd": now_iso(), "strategie": sid, "modus": f"{mode} · {self.tf_label(sid)}", "side": s["side"],
                   "prijs": round(price, 1), "sl": round_tick(s["sl"]), "tp": round_tick(s["tp"]), "actie": actie}
            _append(SIGNALS_FILE, SIGNAL_FIELDS, row)
            if actie.endswith("handmatig te nemen"):
                oid = f"{row['tijd']}|{sid}"
                self.offers[oid] = {"id": oid, "strategy": sid, "label": st["label"], "side": s["side"],
                                    "sl": s["sl"], "tp": s["tp"], "price": price, "candle": entry_candle,
                                    "expires": time.time() + OFFER_MINUTES * 60, "tijd": row["tijd"]}
            self.st["last_signal"] = {**row, "label": st["label"]}
            results.append(f"{st['label']}: {s['side'].upper()} ({actie})")
            log.info(f"SIGNAAL {st['label']}: {s['side']} @ {price:.1f} – {actie}")
            if actie != "gehandeld":  # gehandelde entries krijgen al een eigen melding
                extra = (f" – open scalpR binnen {OFFER_MINUTES:g} min om de trade te nemen"
                         if actie.endswith("handmatig te nemen") else "")
                notify.send(f"scalpR signaal – {st['label']}: {s['side'].upper()} @ {price:.1f} "
                            f"(SL {s['sl']:.1f}, TP {s['tp']:.1f}) – {actie}{extra}")
        self._save_state()
        if not checked:
            return                                # deze minuut sloot er geen relevante candle
        self.st["last_check"] = now_iso()
        if results:
            self.st["last_result"] = " · ".join(results)
        elif self.state.get("open_trade"):
            self.st["last_result"] = f"positie open ({self.state['open_trade']['label']}) – geen nieuwe signalen"
        else:
            self.st["last_result"] = f"geen signaal · gecontroleerd: {', '.join(checked)}"
        log.info(f"Controle {datetime.now():%H:%M} – {self.st['last_result']}")

    def _loop(self):
        errors, first = 0, True
        while not self.stop_evt.is_set():
            if not first:
                self.st["next_check"] = int((time.time() + self.next_close() + 5) * 1000)
                wait = 60 - time.time() % 60 + 5      # elke minuut: strategieën met een gesloten candle
                if self.stop_evt.wait(wait):
                    break
            try:
                f, first = first, False
                self.step(first=f)
                errors, self.st["error"] = 0, None
            except DeribitError as e:
                errors += 1
                self.st["error"] = str(e)
                log.error(f"API-fout ({errors}): {e}")
                if errors >= 5:
                    log.critical("5 fouten op rij – positie sluiten en pauzeren")
                    notify.send("scalpR: 5 API-fouten op rij – positie gesloten en bot gepauzeerd")
                    try:
                        self.flatten("te veel fouten")
                    finally:
                        self.stop()
            except Exception as e:
                self.st["error"] = repr(e)
                log.exception("Onverwachte fout – engine gepauzeerd")
                notify.send(f"scalpR: onverwachte fout, bot gepauzeerd: {e!r}")
                self.stop()

    def chart(self, res="5"):
        res = res if res in TF_MIN else "5"
        candles = list(self.candles) if res == "5" else self.candles_tf(res, max_age=20)
        with self.lock:
            if not candles:
                return {}
            d = chartdata.build(candles, self.settings, STATE_DIR, TF_MIN[res] * 60)
            d["tf"] = res
            lines = []
            if self.st["position_usd"] and self.st["sl"]:
                ot = self.state.get("open_trade") or {}
                # testnet: niveaus van de testnet-order liggen niet op de mainnet-grafiek -> referentie tonen
                ref = MODE == "testnet" and ot.get("ref_entry")
                en, sl, tp = ((ot["ref_entry"], ot["ref_sl"], ot["ref_tp"]) if ref
                              else (self.st["avg_price"], self.st["sl"], self.st["tp"]))
                lines += [{"price": en, "color": "#ffffff", "title": f"ECHT {ot.get('label', '')}"},
                          {"price": sl, "color": "#f85149", "title": "ECHT SL"},
                          {"price": tp, "color": "#3fb950", "title": "ECHT TP"}]
            for sid, v in self.virtual.items():
                col = chartdata.COLORS.get(sid, "#888")
                lines += [{"price": v["entry"], "color": col, "title": f"{chartdata.SHORT[sid]} in", "strategy": sid},
                          {"price": v["sl"], "color": col, "title": f"{chartdata.SHORT[sid]} SL", "strategy": sid, "dashed": True},
                          {"price": v["tp"], "color": col, "title": f"{chartdata.SHORT[sid]} TP", "strategy": sid, "dashed": True}]
            d["lines"] = lines
            return d
