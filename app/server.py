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
from engine import LOG_BUFFER, MODE, TICK_SECONDS, Engine, read_signals, read_trades, setup_logging, strategy_stats

setup_logging()
log = logging.getLogger("server")

import auth as pwauth

if not pwauth.source():
    raise SystemExit("Geen wachtwoord: zet UI_PASSWORD in .env of voer 'python passwd.py' uit in de container")
log.info(f"Wachtwoord voor de webinterface komt uit {pwauth.source()}")

app = Flask(__name__, static_folder="static")
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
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
    return send_from_directory("static", "index.html" if session.get("ok") else "login.html")


@app.post("/login")
def login():
    ip = request.headers.get("CF-Connecting-IP", request.remote_addr)
    n, t = fails.get(ip, (0, 0))
    if n >= 5 and time.time() - t < 900:
        return redirect("/?e=geblokkeerd")
    if pwauth.check(request.form.get("pw", "")):
        session.clear()
        session.update(ok=True, csrf=secrets.token_hex(16))
        session.permanent = True
        fails.pop(ip, None)
        log.info(f"Login vanaf {ip}")
        return redirect("/")
    fails[ip] = (n + 1, time.time())
    log.warning(f"Mislukte login vanaf {ip}")
    return redirect("/?e=fout")


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/")


@app.get("/api/status")
@auth
def status():
    return jsonify(status=engine.st, settings=engine.settings, csrf=session["csrf"],
                   strategies=strategies.describe(),
                   stats=strategy_stats(engine.state.get("baseline_usd")),
                   server_time=int(time.time() * 1000),
                   limits={"risk_pct": float(os.getenv("HARD_MAX_RISK_PCT", "2")),
                           "max_leverage": float(os.getenv("HARD_MAX_LEVERAGE", "5")),
                           "max_position_usd": float(os.getenv("HARD_MAX_POSITION_USD", "10000"))})


@app.get("/api/chart")
@auth
def chart():
    return jsonify(engine.chart())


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


@app.post("/api/start")
@auth
def start():
    engine.start()
    return jsonify(ok=True)


@app.post("/api/stop")
@auth
def stop():
    engine.stop()
    return jsonify(ok=True)


@app.post("/api/panic")
@auth
def panic():
    try:
        engine.panic()
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(error=str(e)), 500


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


@app.post("/api/backtest")
@auth
def run_backtest():
    if backtest_state["running"]:
        return jsonify(error="backtest loopt al"), 409
    body = request.get_json(force=True)
    days = int(min(max(int(body.get("days", 60)), 7), 365))
    taker, maker = float(body.get("taker", 0.05)), float(body.get("maker", 0.0))

    which = body.get("strategy", "enabled")
    names = list(strategies.STRATEGIES) if which == "all" else (engine.enabled() or list(strategies.STRATEGIES))

    def job():
        backtest_state.update(running=True, result=None, error=None)
        try:
            candles = backtest.fetch(days)
            risk = engine.settings["risk"]["risk_pct"]
            half = len(candles) // 2
            res = {"candles": len(candles), "dagen": days, "strategieen": []}
            for n in names:
                p = strategies.make_params(n, engine.settings["params"][n])
                run = lambda data, t=taker, m=maker, sl=0.01: backtest.run(data, p, t, m, sl, risk, strategy=n)
                res["strategieen"].append({
                    "id": n, "label": strategies.STRATEGIES[n]["label"],
                    "volledig": run(candles), "eerste_helft": run(candles[:half]),
                    "tweede_helft": run(candles[half:]), "zonder_fees": run(candles, 0, 0, 0),
                })
            backtest_state["result"] = res
        except Exception as e:
            backtest_state["error"] = str(e)
        finally:
            backtest_state["running"] = False

    threading.Thread(target=job, daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/backtest")
@auth
def backtest_result():
    return jsonify(backtest_state)


def market_refresher():
    """Houdt prijs/positie/equity actueel voor de UI, ook als de engine gepauzeerd is."""
    while True:
        try:
            engine.tick()
        except Exception as e:
            engine.st["error"] = f"refresh: {e}"
        time.sleep(TICK_SECONDS)


threading.Thread(target=market_refresher, daemon=True).start()
if os.getenv("AUTOSTART", "false") == "true":
    engine.start()
log.info(f"Webinterface klaar (MODE={MODE})")
