"""Externe signaalbron: tweets van een trader op X (standaard @Crypto_Ed_NL).

Ophalen
- Via de officiële X API (pay-per-use, X_BEARER_TOKEN in .env). Tweets worden bewaard in
  /data/tweets/<account>.json; volgende keren wordt enkel opgehaald wat nieuw is.
- Of via import: JSON (X-archief of API-formaat), CSV (kolommen datum/tijd + tekst) of geplakte
  tekst met per tweet een regel "YYYY-MM-DD HH:MM tekst".

Interpreteren
- Een eenvoudige NL/EN-parser zoekt BTC-calls: richting (long/short, bullish/bearish, …) en
  eventuele niveaus (entry, stop/SL, target/TP). Dit is heuristiek: controleer de lijst in de UI
  en corrigeer waar nodig (long / short / negeren). Correcties worden apart bewaard.
"""
import csv
import hashlib
import io
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

import requests


def _hid(*parts):
    return 't' + hashlib.sha1('|'.join(parts).encode()).hexdigest()[:16]

log = logging.getLogger("tweets")
DATA = os.getenv("DATA_DIR", "/data")
DIR = os.path.join(DATA, "tweets")
ACCOUNT = os.getenv("X_ACCOUNT", "Crypto_Ed_NL").lstrip("@")
TOKEN = os.getenv("X_BEARER_TOKEN", "").strip().strip("'\"")
API = "https://api.x.com/2"
COST_PER_POST = 0.005  # USD, X API pay-per-use (post read)


def _path(name):
    os.makedirs(DIR, exist_ok=True)
    return os.path.join(DIR, name)


def _load(name, default):
    try:
        return json.load(open(_path(name)))
    except Exception:
        return default


def _save(name, obj):
    tmp = _path(name + ".tmp")
    json.dump(obj, open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, _path(name))


def tweets_file():
    return f"{ACCOUNT.lower()}.json"


def load_tweets():
    return _load(tweets_file(), [])


def store(new):
    """Voegt tweets toe (ontdubbeld op id) en geeft het aantal nieuwe terug."""
    cur = {t["id"]: t for t in load_tweets()}
    before = len(cur)
    for t in new:
        if t.get("text") and t.get("created_at"):
            cur[str(t["id"])] = {"id": str(t["id"]), "created_at": t["created_at"], "text": t["text"]}
    _save(tweets_file(), sorted(cur.values(), key=lambda t: t["created_at"]))
    return len(cur) - before


# ---------------- X API ----------------
def fetch_from_x(days=365, progress=None):
    if not TOKEN:
        raise RuntimeError("X_BEARER_TOKEN ontbreekt in .env")
    h = {"Authorization": f"Bearer {TOKEN}"}
    meta = _load("meta.json", {})
    uid = meta.get(f"uid_{ACCOUNT.lower()}")
    if not uid:
        r = requests.get(f"{API}/users/by/username/{ACCOUNT}", headers=h, timeout=20)
        _check(r)
        uid = r.json()["data"]["id"]
        meta[f"uid_{ACCOUNT.lower()}"] = uid
        _save("meta.json", meta)
    have = load_tweets()
    base = {"max_results": 100, "exclude": "retweets", "tweet.fields": "created_at,text,note_tweet"}
    start = datetime.fromtimestamp(time.time() - days * 86400, tz=timezone.utc)
    passes = []
    if not have:
        passes.append({"start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ")})
    else:
        newest = max(have, key=lambda t: t["created_at"])
        oldest = min(have, key=lambda t: t["created_at"])
        passes.append({"since_id": newest["id"]} if newest["id"].isdigit()
                      else {"start_time": newest["created_at"][:19] + "Z"})
        if oldest["created_at"] > start.isoformat():   # ook verder terug in de tijd
            passes.append({"start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "end_time": oldest["created_at"][:19] + "Z"})
    got, pages = [], 0
    for extra in passes:
        params = {**base, **extra}
        while True:
            r = requests.get(f"{API}/users/{uid}/tweets", headers=h, params=params, timeout=30)
            _check(r)
            j = r.json()
            for t in j.get("data", []):
                text = (t.get("note_tweet") or {}).get("text") or t["text"]
                got.append({"id": t["id"], "created_at": _norm_date(t["created_at"]), "text": text})
            pages += 1
            if progress:
                progress(f"{len(got)} tweets opgehaald (pagina {pages})")
            nxt = j.get("meta", {}).get("next_token")
            if not nxt:
                break
            params["pagination_token"] = nxt
            time.sleep(1)
    added = store(got)
    meta = _load("meta.json", {})
    meta["last_fetch"] = datetime.now(timezone.utc).isoformat()
    meta["spent_usd"] = round(meta.get("spent_usd", 0) + len(got) * COST_PER_POST, 3)
    _save("meta.json", meta)
    return {"opgehaald": len(got), "nieuw": added, "kost_usd": round(len(got) * COST_PER_POST, 3)}


def _check(r):
    if r.status_code == 401:
        raise RuntimeError("X API: token ongeldig (401)")
    if r.status_code == 402 or (r.status_code == 403 and "credit" in r.text.lower()):
        raise RuntimeError("X API: geen credits meer – vul aan in de X Developer Console")
    if r.status_code == 429:
        raise RuntimeError("X API: te veel verzoeken (429) – probeer later opnieuw")
    if r.status_code >= 400:
        raise RuntimeError(f"X API-fout {r.status_code}: {r.text[:200]}")


# ---------------- import ----------------
DATE_LINE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})[ T](\d{1,2}:\d{2})(?::\d{2})?\s*[-–|:]?\s*(.+)$")


def _norm_date(s):
    s = s.strip()
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M"):
        try:
            d = datetime.strptime(s, fmt)
            if not d.tzinfo:
                d = d.replace(tzinfo=timezone.utc)
            return d.astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def import_text(raw, filename=""):
    """Herkent JSON (X-archief tweets.js, API-antwoord of lijst), CSV of tekstregels."""
    raw = raw.strip()
    items = []
    if raw.startswith("window.YTD"):
        raw = raw[raw.index("["):]
    if raw[:1] in "[{":
        data = json.loads(raw)
        if isinstance(data, dict):
            data = data.get("data", [])
        for t in data:
            t = t.get("tweet", t)
            text = t.get("full_text") or t.get("text") or ""
            d = _norm_date(t.get("created_at", ""))
            if d and text:
                items.append({"id": str(t.get("id_str") or t.get("id") or _hid(d, text)), "created_at": d, "text": text})
    elif filename.endswith(".csv") or ("," in raw.splitlines()[0] and any(k in raw.splitlines()[0].lower() for k in ("text", "tekst"))):
        for row in csv.DictReader(io.StringIO(raw)):
            low = {k.lower().strip(): v for k, v in row.items() if k}
            text = low.get("text") or low.get("tekst") or low.get("full_text") or ""
            date = low.get("created_at") or low.get("datum") or low.get("date") or low.get("tijd") or ""
            d = _norm_date(date)
            if d and text:
                items.append({"id": str(low.get("id") or _hid(d, text)), "created_at": d, "text": text})
    else:
        cur = None
        for line in raw.splitlines():
            m = DATE_LINE.match(line)
            if m:
                d = _norm_date(f"{m.group(1)} {m.group(2)}")
                cur = {"id": "", "created_at": d, "text": m.group(3)}
                items.append(cur)
            elif cur and line.strip():
                cur["text"] += "\n" + line.strip()
        for t in items:  # id pas definitief na volledige tekst
            t["id"] = _hid(t["created_at"], t["text"])
    added = store(items)
    return {"gelezen": len(items), "nieuw": added}


# ---------------- parser ----------------
LONG_WORDS = r"\blong(s|ed|ing)?\b|\bbullish\b|\bgekocht\b|\bkoop(en)?\b|\bbuy(ing)?\b|\bbijgekocht\b|\bentry long\b|🟢|🚀|\bopwaarts\b|\bbreakout\b|\bbounce\b"
SHORT_WORDS = r"\bshort(s|ed|ing)?\b|\bbearish\b|\bverkocht\b|\bverkopen\b|\bsell(ing)?\b|🔴|\bneerwaarts\b|\bbreakdown\b|\bdump\b"
CLOSE_WORDS = r"\bclosed?\b|\bgesloten\b|\bafgesloten\b|\bwinst genomen\b|\btp hit\b|\bsl hit\b|\bgestopt\b|\bstopped out\b|\buit de trade\b"
BTC_WORDS = r"\$?btc\b|\bbitcoin\b|#btc\b|\bxbt\b"
OTHER_COINS = r"\$(eth|sol|xrp|ada|doge|bnb|avax|link|dot|ltc|pepe|sui)\b|\b(ethereum|solana|ripple|dogecoin)\b"
NUM = r"(\d{1,3}(?:[.,]\d{3})+|\d{2,6}(?:[.,]\d+)?)\s*(k)?"


def _num(s, k):
    s = s.replace(" ", "")
    if k:
        v = float(s.replace(",", "."))
        return v * 1000
    if re.match(r"^\d{1,3}([.,]\d{3})+$", s):
        return float(re.sub(r"[.,]", "", s))
    return float(s.replace(",", "."))


def _level(text, keys):
    m = re.search(rf"(?:{keys})\s*[:=@]?\s*(?:op|at|bij|rond|around|~)?\s*\$?\s*{NUM}", text, re.I)
    if not m:
        return None
    try:
        return _num(m.group(1), m.group(2))
    except ValueError:
        return None


def parse(tweet):
    text = tweet["text"]
    low = text.lower()
    btc = bool(re.search(BTC_WORDS, low))
    other = bool(re.search(OTHER_COINS, low))
    nl = len(re.findall(LONG_WORDS, low))
    ns = len(re.findall(SHORT_WORDS, low))
    closing = bool(re.search(CLOSE_WORDS, low))
    side = None
    if nl > ns:
        side = "buy"
    elif ns > nl:
        side = "sell"
    entry = _level(text, r"entry|instap|ingestapt|gekocht op|buy at")
    if entry is None:
        m = re.search(rf"\b(?:long|short)\b[^\d\n]{{0,20}}?\b(?:op|at|vanaf|from|@|rond)\s*\$?\s*{NUM}", text, re.I)
        if m:
            try:
                entry = _num(m.group(1), m.group(2))
            except ValueError:
                entry = None
    sl = _level(text, r"\bsl\b|stop[- ]?loss|stoploss|\bstop\b|invalidatie|invalidation")
    tp = _level(text, r"\btp\d?\b|target|targets|doel|take[- ]?profit")
    conf = 0
    if side:
        conf += 1
    if btc:
        conf += 1
    if entry or sl or tp:
        conf += 1
    if other and not btc:
        conf = 0
    if closing and not (entry or sl):
        conf = min(conf, 1)  # waarschijnlijk een update over een bestaande trade
    return {"side": side, "entry": entry, "sl": sl, "tp": tp, "btc": btc, "ander_munt": other,
            "update": closing, "zekerheid": conf}


def calls(min_conf=2, days=None):
    """Alle tweets met parse-resultaat + correcties. 'gebruik' = komt mee in analyse/backtest."""
    ov = _load("overrides.json", {})
    out = []
    cutoff = datetime.fromtimestamp(time.time() - days * 86400, tz=timezone.utc).isoformat() if days else ""
    for t in load_tweets():
        if t["created_at"] < cutoff:
            continue
        p = parse(t)
        o = ov.get(t["id"])
        side = p["side"]
        use = p["zekerheid"] >= min_conf and side is not None
        if o in ("buy", "sell"):
            side, use = o, True
        elif o == "skip":
            use = False
        ts = int(datetime.fromisoformat(t["created_at"]).timestamp() * 1000)
        out.append({"id": t["id"], "t": ts, "created_at": t["created_at"], "text": t["text"],
                    **p, "side": side, "gebruik": use, "correctie": o})
    return out


def set_override(tid, value):
    ov = _load("overrides.json", {})
    if value in ("buy", "sell", "skip"):
        ov[tid] = value
    else:
        ov.pop(tid, None)
    _save("overrides.json", ov)


def status():
    tw = load_tweets()
    meta = _load("meta.json", {})
    return {"account": ACCOUNT, "x_api": bool(TOKEN), "aantal": len(tw),
            "van": tw[0]["created_at"] if tw else None, "tot": tw[-1]["created_at"] if tw else None,
            "laatst_opgehaald": meta.get("last_fetch"), "besteed_usd": meta.get("spent_usd", 0),
            "kost_per_post": COST_PER_POST}


# ---------------- analyse ----------------
def analyze(call_list, candles, horizons_h=(1, 4, 24)):
    """Hoe bewoog BTC na elke call (in de richting van de call)? candles: 5m of 15m, gesorteerd."""
    import bisect
    if not candles:
        return {}
    times = [c["t"] for c in candles]
    tf = candles[1]["t"] - candles[0]["t"] if len(candles) > 1 else 300_000
    rows, agg = [], {h: [] for h in horizons_h}
    for c in call_list:
        if not c["gebruik"]:
            continue
        j = bisect.bisect_left(times, c["t"])
        if j >= len(candles):
            continue
        px = candles[j]["o"]
        d = 1 if c["side"] == "buy" else -1
        r = {"id": c["id"], "created_at": c["created_at"], "side": c["side"], "prijs": round(px, 1)}
        for h in horizons_h:
            k = j + int(h * 3_600_000 / tf)
            if k < len(candles):
                ret = (candles[k]["c"] - px) / px * 100 * d
                r[f"{h}u"] = round(ret, 2)
                agg[h].append(ret)
        rows.append(r)
    summ = {}
    for h, v in agg.items():
        if v:
            summ[f"{h}u"] = {"n": len(v), "juist_%": round(sum(1 for x in v if x > 0) / len(v) * 100, 1),
                             "gem_%": round(sum(v) / len(v), 3)}
    return {"per_call": rows, "samenvatting": summ, "longs": sum(1 for c in call_list if c["gebruik"] and c["side"] == "buy"),
            "shorts": sum(1 for c in call_list if c["gebruik"] and c["side"] == "sell")}
