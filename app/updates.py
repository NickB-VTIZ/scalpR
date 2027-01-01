"""Updates vanuit de app. scalpR zelf kan NIET aan Docker: het legt enkel een verzoek klaar in de datamap.
De aparte container scalpr-updater (updater.sh) voert dat uit, en alleen voor versies uit de eigen GitHub-repo."""
import json
import os
import re
import threading
import time

import requests

DIR = os.getenv("DATA_DIR", "/data")
REPO = os.getenv("UPDATE_REPO", "NickB-VTIZ/scalpR")
REQUEST, STATUS, ALIVE = (os.path.join(DIR, f) for f in ("update-request", "update-status.json", "updater-alive"))
_cache, _lock = {"t": 0, "latest": None, "notes": "", "error": None}, threading.Lock()


def current():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "package.json"), os.path.join(here, "..", "package.json")):
        try:
            with open(p) as f:
                return json.load(f)["version"]
        except (OSError, ValueError, KeyError):
            continue
    return None


def key(v):
    return tuple(int(x) for x in v.split("."))


def latest(max_age=300):
    with _lock:
        if time.time() - _cache["t"] > max_age:
            _cache["t"] = time.time()
            try:
                r = requests.get(f"https://api.github.com/repos/{REPO}/releases/latest", timeout=8,
                                 headers={"Accept": "application/vnd.github+json"})
                v = str(r.json().get("tag_name", "")).lstrip("v") if r.ok else ""
                if not re.fullmatch(r"\d+\.\d+\.\d+", v):
                    raise ValueError(f"GitHub gaf geen versie terug ({r.status_code})")
                _cache.update(latest=v, error=None)
            except Exception as e:
                _cache["error"] = str(e)[:200]
        return _cache["latest"]


def helper_ok():
    try:
        return time.time() - os.path.getmtime(ALIVE) < 60
    except OSError:
        return False


def status():
    try:
        with open(STATUS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def busy():
    s = status()
    return os.path.exists(REQUEST) or bool(s and s.get("state") == "bezig" and time.time() - s.get("t", 0) < 900)


def info():
    cur, new = current(), latest()
    return {"current": cur, "latest": new, "available": bool(cur and new and key(new) > key(cur)),
            "helper": helper_ok(), "busy": busy(), "status": status(), "error": _cache["error"]}


def request_update():
    i = info()
    if i["busy"]:
        raise RuntimeError("er loopt al een update")
    if not i["available"]:
        raise RuntimeError("je hebt al de nieuwste versie")
    if not i["helper"]:
        raise RuntimeError("de update-helper draait niet; werk bij via het app-dashboard")
    tmp = REQUEST + ".tmp"
    with open(tmp, "w") as f:
        f.write(i["latest"])
    os.replace(tmp, REQUEST)
    return i["latest"]
