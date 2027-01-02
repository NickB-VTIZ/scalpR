"""Webinterface voor de BTC-scalper (Flask). Draait samen met de engine in één container."""
import logging
import os
import secrets
import threading
import time
from functools import wraps

from flask import Flask, jsonify, redirect, request, send_from_directory, session
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix

import backtest
import strategies
import tweets
import optimize
import scanner as scanner_mod
import updates
import engine as engine_mod
from engine import LOG_BUFFER, MODE, STATE_DIR, TICK_SECONDS, Engine, read_signals, read_trades, setup_logging, strategy_stats

setup_logging()
log = logging.getLogger("server")

import auth as pwauth

if pwauth.source():
    log.info(f"Wachtwoord voor de webinterface komt uit {pwauth.source()}")
else:
    log.warning("Nog geen wachtwoord: inloggen kan niet. Voer uit: docker exec -it scalpr python passwd.py")

app = Flask(__name__, static_folder="static")
app.secret_key = pwauth.session_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=12 * 3600)
# cloudflared zet X-Forwarded-Proto: https -> request.is_secure klopt ook achter de tunnel
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "auto").lower()


class SessionInterface(SecureCookieSessionInterface):
    """Secure-cookie via https (tunnel), gewone cookie via http://NAS-IP:poort."""
    def get_cookie_secure(self, app):
        if COOKIE_SECURE in ("true", "false"):
            return COOKIE_SECURE == "true"
        return request.is_secure


app.session_interface = SessionInterface()

engine = Engine()
scanner = scanner_mod.Scanner(engine, STATE_DIR, MODE)
backtest_state = {"running": False, "result": None, "error": None}
fails = {}


def auth(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("ok"):
            return jsonify(error="niet ingelogd"), 401
        if request.method == "POST" and request.headers.get("X-CSRF") != session.get("csrf"):
            return jsonify(error="ongeldige CSRF-token"), 403
        return f(*a, **k)
    return w


@app.after_request
def no_cache(resp):
    # Nooit laten cachen door Cloudflare of de browser: "/" verschilt per login-status
    resp.headers["Cache-Control"] = "no-store, private"
    resp.headers["Vary"] = "Cookie"
    return resp


@app.get("/")
def index():
    return send_from_directory("static", "scanner.html" if session.get("ok") else "login.html")


@app.get("/btc")
def btc_page():
    return send_from_directory("static", "index.html" if session.get("ok") else "login.html")


@app.post("/login")
def login():
    if not pwauth.source():
        return redirect("/?e=geen")
    # CF-Connecting-IP is te vervalsen als de server ook buiten Cloudflare om bereikbaar is: tel ook het echte adres
    ip, peer = request.headers.get("CF-Connecting-IP", request.remote_addr), f"peer:{request.remote_addr}"
    for who, top in ((ip, 5), (peer, 20)):
        n, t = fails.get(who, (0, 0))
        if n >= top and time.time() - t < 900:
            return redirect("/?e=geblokkeerd")
    if pwauth.check(request.form.get("pw", "")):
        session.clear()
        session.update(ok=True, csrf=secrets.token_hex(16))
        session.permanent = True
        fails.pop(ip, None)
        log.info(f"Login vanaf {ip}")
        return redirect("/")
    for who in (ip, peer):
        n, t = fails.get(who, (0, 0))
        fails[who] = ((n if time.time() - t < 900 else 0) + 1, time.time())
    log.warning(f"Mislukte login vanaf {ip}")
    return redirect("/?e=fout")


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/")


@app.get("/api/status")
@auth
def status():
    engine.st["offers"] = engine.offers_view()
    engine.st["taken_offers"] = engine.state.get("taken_offers", [])[-50:]
    return jsonify(hide_virtual=not scanner.settings["virtual"], status=engine.st, settings=engine.settings, csrf=session["csrf"],
                   strategies=strategies.describe(), timeframes=list(backtest.RESOLUTIONS),
                   stats=strategy_stats(engine.state.get("baseline_usd")),
                   server_time=int(time.time() * 1000),
                   limits={"risk_pct": engine_mod.HARD_MAX_RISK,
                           "max_leverage": float(os.getenv("HARD_MAX_LEVERAGE", "5")),
                           "max_position_usd": float(os.getenv("HARD_MAX_POSITION_USD", "10000"))})


@app.get("/api/chart")
@auth
def chart():
    return jsonify(engine.chart(request.args.get("tf", "5")))


@app.get("/api/trades")
@auth
def trades():
    return jsonify(read_trades())


@app.get("/api/signals")
@auth
def signals():
    return jsonify(read_signals())


@app.get("/api/logs")
@auth
def logs():
    return jsonify(list(LOG_BUFFER)[-150:])


HALT_FILE = os.path.join(os.getenv("DATA_DIR", "/data"), "noodstop")


def halted():
    return os.path.exists(HALT_FILE)


def set_halt(on):
    if on:
        open(HALT_FILE, "w").close()
    elif halted():
        os.remove(HALT_FILE)


LIVE_FILE = os.path.join(STATE_DIR, "gestart")     # bestaat zodra je live zelf één keer gestart hebt


def autostart():
    """Na een update of herstart meteen verder handelen, behalve als de NOODSTOP als laatste gebruikt werd."""
    if halted():
        scanner.update_settings({"mode": "signaal"})
        log.warning("Niet automatisch gestart: de NOODSTOP is gebruikt. Start zelf opnieuw.")
        return False
    if not scanner.settings["autostart"]:
        scanner.update_settings({"mode": "signaal"})
        log.info("Automatisch starten staat uit: wacht op een klik op Start")
        return False
    engine.start()
    if MODE == "live" and not os.path.exists(LIVE_FILE):
        scanner.update_settings({"mode": "signaal"})
        log.warning("Live: wacht op je eerste klik op Start. Daarna hervat scalpR zelf na een herstart.")
        return False
    scanner.update_settings({"mode": "handelen"})
    log.info("Handelen automatisch gestart")
    return True


@app.post("/api/start")
@auth
def start():
    set_halt(False)
    engine.start()
    return jsonify(ok=True)


@app.post("/api/stop")
@auth
def stop():
    engine.stop()
    return jsonify(ok=True)


@app.post("/api/close-position")
@auth
def close_position():
    try:
        engine.close_position()
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.post("/api/panic")
@auth
def panic():
    set_halt(True)                  # blijft uit, ook na een herstart
    errs = []                       # BTC-positie én scanner-posities; de ene fout mag de andere niet blokkeren
    for fn in (engine.panic, scanner.panic):
        try:
            fn()
        except Exception as e:
            errs.append(str(e))
    return (jsonify(error="; ".join(errs)), 500) if errs else jsonify(ok=True)


@app.post("/api/offers/take")
@auth
def take_offer():
    try:
        return jsonify(engine.take_offer(str(request.get_json(force=True).get("id"))))
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.post("/api/reset-pnl")
@auth
def reset_pnl():
    try:
        engine.reset_pnl(archive=bool(request.get_json(force=True).get("archive", True)))
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.post("/api/settings")
@auth
def settings():
    return jsonify(engine.save_settings(request.get_json(force=True)))


CACHE_DIR = os.path.join(os.getenv("DATA_DIR", "/data"), "cache")
ED = {"id": "crypto_ed", "label": "Crypto Ed (X)"}
tweet_state = {"running": False, "progress": None, "result": None, "error": None, "analyse": None}


def ed_external(candles, tf_min, body):
    calls = [c for c in tweets.calls(min_conf=int(body.get("ed_min_conf", 2))) if c["gebruik"]]
    sig = backtest.external_signals(candles, calls, tf_min, float(body.get("ed_sl_pct", 2.0)),
                                    float(body.get("ed_tp_pct", 4.0)))
    return {**ED, "signals": sig}, calls


@app.post("/api/backtest")
@auth
def run_backtest():
    if backtest_state["running"]:
        return jsonify(error="backtest loopt al"), 409
    body = request.get_json(force=True)
    tf = str(body.get("tf", "5"))
    if tf not in backtest.RESOLUTIONS:
        return jsonify(error=f"onbekende timeframe {tf}"), 400
    days = int(min(max(int(body.get("days", 60)), 1), backtest.max_days(tf)))
    taker, maker = float(body.get("taker", 0.05)), float(body.get("maker", 0.0))
    mode = "samen" if body.get("mode") == "samen" else "apart"
    names = [n for n in (body["strategies"] if "strategies" in body else engine.enabled()) if n in strategies.STRATEGIES]
    with_ed = bool(body.get("crypto_ed"))
    if not names and not with_ed:
        return jsonify(error="kies minstens één strategie of Crypto Ed"), 400

    def job():
        backtest_state.update(running=True, result=None, error=None, progress="start")
        try:
            candles = backtest.fetch(days, tf, cache_dir=CACHE_DIR,
                                     progress=lambda m: backtest_state.update(progress=m))
            backtest_state["progress"] = f"{len(candles)} candles – rekenen…"
            r = engine.settings["risk"]
            sources = [(n, strategies.make_params(n, engine.settings["params"][n])) for n in names]
            ext = None
            if with_ed:
                ext, calls = ed_external(candles, backtest.RESOLUTIONS[tf], body)
            res = backtest.full_run(candles, sources, mode, external=ext, taker=taker, maker=maker,
                                    risk=r["risk_pct"], max_lev=r["max_leverage"], days=days)
            res.update(dagen=days, tf=tf, mode=mode)
            if with_ed:
                res["crypto_ed_calls"] = len(calls)
            backtest_state["result"] = res
        except Exception as e:
            log.exception("backtest")
            backtest_state["error"] = str(e)
        finally:
            backtest_state.update(running=False, progress=None)

    threading.Thread(target=job, daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/backtest")
@auth
def backtest_result():
    return jsonify(backtest_state)


# ---------- strategie-zoeker ----------
opt_state = {"running": False, "progress": None, "result": None, "error": None}


@app.post("/api/optimize")
@auth
def run_optimize():
    if opt_state["running"] or backtest_state["running"]:
        return jsonify(error="er loopt al een backtest of zoektocht"), 409
    b = request.get_json(force=True)
    tfs = [t for t in b.get("tfs", ["5", "15"]) if t in backtest.RESOLUTIONS] or ["5", "15"]
    days = int(min(max(int(b.get("days", 180)), 14), 365))
    names = [n for n in b.get("strategies", list(optimize.GRIDS)) if n in optimize.GRIDS]

    def job():
        opt_state.update(running=True, result=None, error=None, progress="start")
        try:
            data = {}
            for tf in tfs:
                data[tf] = backtest.fetch(min(days, backtest.max_days(tf)), tf, cache_dir=CACHE_DIR,
                                          progress=lambda m, tf=tf: opt_state.update(progress=f"{tf}: {m}"))
            r = engine.settings["risk"]
            res = optimize.run(data, engine.settings["params"], risk=r["risk_pct"], max_lev=r["max_leverage"],
                               taker=float(b.get("taker", 0.05)), maker=float(b.get("maker", 0.0)),
                               min_winrate=float(b.get("min_winrate", 60)), min_trades=int(b.get("min_trades", 20)),
                               strategies=names, progress=lambda m: opt_state.update(progress=m),
                               objective=b.get("doel", "pf") if b.get("doel") in ("pf", "netto", "winrate") else "pf")
            res.update(dagen=days, tfs=tfs, candles={tf: len(c) for tf, c in data.items()})
            opt_state["result"] = res
        except Exception as e:
            log.exception("optimize")
            opt_state["error"] = str(e)
        finally:
            opt_state.update(running=False, progress=None)

    threading.Thread(target=job, daemon=True).start()
    return jsonify(ok=True, combinaties=optimize.count() * len(tfs))


@app.post("/api/optimize/apply_all")
@auth
def optimize_apply_all():
    res = opt_state.get("result")
    if not res or not res.get("aanbevolen"):
        return jsonify(error="geen aanbevolen instellingen – voer eerst een zoektocht uit"), 400
    new = {"params": {}, "tf": {}}
    for r in res["aanbevolen"]:
        new["params"][r["strategie"]] = r["volledige_params"]
        new["tf"][r["strategie"]] = r["tf"]
    return jsonify(settings=engine.save_settings(new), toegepast=[r["strategie"] for r in res["aanbevolen"]])


@app.post("/api/settings/reset")
@auth
def settings_reset():
    scope = request.get_json(force=True).get("scope", "strategies")
    if scope not in ("strategies", "risk", "all"):
        return jsonify(error="ongeldige scope"), 400
    return jsonify(engine.reset_settings(scope))


@app.get("/api/optimize")
@auth
def optimize_result():
    return jsonify(opt_state)


@app.post("/api/optimize/apply")
@auth
def optimize_apply():
    b = request.get_json(force=True)
    sid, tf = b.get("strategie"), str(b.get("tf"))
    if sid not in strategies.STRATEGIES or tf not in backtest.RESOLUTIONS:
        return jsonify(error="ongeldige strategie of timeframe"), 400
    new = {"params": {sid: b.get("params", {})}, "tf": {sid: tf}}
    if b.get("mode") in ("signaal", "handelen"):
        new["modes"] = {sid: b["mode"]}
    return jsonify(engine.save_settings(new))


# ---------- Crypto Ed (tweets) ----------
@app.get("/api/tweets")
@auth
def tweets_list():
    days = int(request.args.get("days", 365))
    min_conf = int(request.args.get("min_conf", 2))
    return jsonify(status=tweets.status(), calls=tweets.calls(min_conf, days)[::-1],
                   job={k: v for k, v in tweet_state.items() if k != "analyse"},
                   analyse=tweet_state["analyse"])


def _tweet_job(fn):
    if tweet_state["running"]:
        return jsonify(error="er loopt al een taak"), 409

    def run():
        tweet_state.update(running=True, error=None, result=None, progress="start")
        try:
            tweet_state["result"] = fn()
        except Exception as e:
            log.exception("tweets")
            tweet_state["error"] = str(e)
        finally:
            tweet_state.update(running=False, progress=None)

    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/tweets/fetch")
@auth
def tweets_fetch():
    days = int(min(max(int(request.get_json(force=True).get("days", 365)), 1), 730))
    return _tweet_job(lambda: tweets.fetch_from_x(days, lambda m: tweet_state.update(progress=m)))


@app.post("/api/tweets/import")
@auth
def tweets_import():
    if "file" in request.files:
        f = request.files["file"]
        raw, name = f.read().decode("utf-8", "replace"), f.filename or ""
    else:
        body = request.get_json(force=True)
        raw, name = body.get("text", ""), body.get("filename", "")
    if not raw.strip():
        return jsonify(error="niets om te importeren"), 400
    try:
        return jsonify(tweets.import_text(raw, name))
    except Exception as e:
        return jsonify(error=f"kon niet lezen: {e}"), 400


@app.post("/api/tweets/override")
@auth
def tweets_override():
    b = request.get_json(force=True)
    tweets.set_override(str(b.get("id")), b.get("value"))
    return jsonify(ok=True)


@app.post("/api/tweets/analyse")
@auth
def tweets_analyse():
    b = request.get_json(force=True)
    days, min_conf = int(b.get("days", 365)), int(b.get("min_conf", 2))

    def fn():
        candles = backtest.fetch(days + 2, "15", cache_dir=CACHE_DIR,
                                 progress=lambda m: tweet_state.update(progress=m))
        tweet_state["analyse"] = tweets.analyze(tweets.calls(min_conf, days), candles)
        return {"ok": True}
    return _tweet_job(fn)


# ---------- updates vanuit de app ----------
@app.get("/api/update")
@auth
def update_info():
    return jsonify(updates.info())


@app.post("/api/update")
@auth
def update_start():
    try:
        return jsonify(ok=True, version=updates.request_update())
    except RuntimeError as e:
        return jsonify(error=str(e)), 409


# ---------- markt-scanner ----------
scan_bt = {"running": False, "progress": None, "result": None, "error": None}


@app.get("/scanner")
def scanner_page():
    return redirect("/")


@app.get("/api/scanner")
@auth
def scanner_view():
    return jsonify({**scanner.view(), "csrf": session["csrf"], "btc_running": engine.st["running"], "halted": halted(),
                    "first_live": MODE == "live" and not os.path.exists(LIVE_FILE)})


@app.get("/api/scanner/chart")
@auth
def scanner_chart():
    try:
        return jsonify(scanner.chart(request.args.get("id", "")))
    except Exception as e:
        return jsonify(error=str(e)), 502


@app.post("/api/scanner/settings")
@auth
def scanner_settings():
    b = request.get_json(force=True)
    if b.get("mode") == "handelen":
        if MODE == "live":
            bad = [c["text"] for c in scanner.preflight() if c["level"] == "fout"]
            if bad:
                return jsonify(error="Niet gestart. " + "; ".join(bad)), 409
            open(LIVE_FILE, "w").close()
        set_halt(False)
    return jsonify(scanner.reset_settings() if b.get("reset") else scanner.update_settings(b))


@app.get("/api/scanner/preflight")
@auth
def scanner_preflight():
    return jsonify(checks=scanner.preflight() if MODE in ("testnet", "live") else [])


@app.post("/api/scanner/close")
@auth
def scanner_close():
    try:
        b = request.get_json(force=True)
        if b.get("release"):
            scanner.release(str(b.get("id")))
            return jsonify(ok=True, status="losgelaten")
        return jsonify(ok=True, status=scanner.close_any(str(b.get("id")), force=bool(b.get("force"))))
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.post("/api/scanner/markets")
@auth
def scanner_markets():
    b = request.get_json(force=True)
    try:
        scanner.choose_markets([str(x) for x in b.get("ids", [])][:200], b.get("action"))
        return jsonify(ok=True)
    except ValueError as e:
        return jsonify(error=str(e)), 400


@app.post("/api/scanner/reset-bank")
@auth
def scanner_reset_bank():
    b = request.get_json(silent=True) or {}
    if b.get("amount") is not None:
        scanner.update_settings({"virt_start": b["amount"]})
    scanner.reset_bank()
    return jsonify(ok=True)


@app.post("/api/scanner/backtest")
@auth
def scanner_backtest():
    if scan_bt["running"]:
        return jsonify(error="er loopt al een backtest"), 409
    b = request.get_json(force=True)
    days, top = min(max(int(b.get("days", 30)), 3), 180), min(max(int(b.get("top", 30)), 1), 60)
    scan_bt.update(running=True, result=None, error=None, progress="start")

    def job():
        try:
            scan_bt["result"] = scanner_mod.run_backtest(
                scanner, days, top, lambda m: scan_bt.update(progress=m), CACHE_DIR)
        except Exception as e:
            log.exception("scanner-backtest")
            scan_bt["error"] = str(e)
        finally:
            scan_bt.update(running=False, progress=None)

    threading.Thread(target=job, daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/scanner/backtest")
@auth
def scanner_backtest_result():
    return jsonify(scan_bt)


def market_refresher():
    """Houdt prijs/positie/equity actueel voor de UI, ook als de engine gepauzeerd is."""
    while True:
        try:
            engine.tick()
        except Exception as e:
            engine.st["error"] = f"refresh: {e}"
        time.sleep(TICK_SECONDS)


threading.Thread(target=market_refresher, daemon=True).start()
if os.getenv("AUTO_RESUME", "true") == "true":       # vervangt het oude AUTOSTART
    autostart()
if os.getenv("SCANNER_LOOP", "true") == "true":      # tests zetten dit uit
    threading.Thread(target=scanner.loop, daemon=True).start()
log.info(f"Webinterface klaar (MODE={MODE})")
