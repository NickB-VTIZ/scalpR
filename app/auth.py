"""Wachtwoordcontrole: eerst /data/auth.json (scrypt-hash), anders UI_PASSWORD uit de omgeving."""
import hashlib
import hmac
import json
import os
import secrets

AUTH_FILE = os.path.join(os.getenv("DATA_DIR", "/data"), "auth.json")


SECRET_FILE = os.path.join(os.getenv("DATA_DIR", "/data"), "session.key")


def session_key():
    """SECRET_KEY uit .env, anders eenmalig zelf gemaakt en bewaard (zo blijf je ingelogd na een herstart)."""
    if os.getenv("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    try:
        with open(SECRET_FILE) as f:
            key = f.read().strip()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    with os.fdopen(os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(key)
    return key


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
