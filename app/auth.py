"""Wachtwoordcontrole: eerst /data/auth.json (scrypt-hash), anders UI_PASSWORD uit de omgeving."""
import hashlib
import hmac
import json
import os
import secrets

AUTH_FILE = os.path.join(os.getenv("DATA_DIR", "/data"), "auth.json")


def _hash(pw, salt):
    return hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


def set_password(pw):
    salt = secrets.token_hex(16)
    with open(AUTH_FILE, "w") as f:
        json.dump({"salt": salt, "hash": _hash(pw, salt)}, f)


def env_password():
    return os.getenv("UI_PASSWORD", "").strip().strip("\"'").strip()


def source():
    if os.path.exists(AUTH_FILE):
        return "auth.json"
    n = len(env_password())
    return f"UI_PASSWORD ({n} tekens)" if n else None


def check(pw):
    pw = pw.strip()
    if os.path.exists(AUTH_FILE):
        d = json.load(open(AUTH_FILE))
        return hmac.compare_digest(_hash(pw, d["salt"]), d["hash"])
    env = env_password()
    return bool(env) and hmac.compare_digest(pw.encode(), env.encode())
