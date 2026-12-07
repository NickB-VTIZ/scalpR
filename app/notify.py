"""Meldingen naar Telegram en/of ntfy (optioneel, via .env). Nooit blokkerend."""
import logging
import os
import threading

import requests

log = logging.getLogger("notify")
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip().strip("'\"")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip().strip("'\"")
NTFY_URL = os.getenv("NTFY_URL", "").strip().strip("'\"")   # bv. https://ntfy.sh/mijn-geheime-topic


def enabled():
    return [n for n, ok in (("telegram", TG_TOKEN and TG_CHAT), ("ntfy", NTFY_URL)) if ok]


def _send(text):
    try:
        if TG_TOKEN and TG_CHAT:
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          data={"chat_id": TG_CHAT, "text": text}, timeout=10)
        if NTFY_URL:
            requests.post(NTFY_URL, data=text.encode(), headers={"Title": "scalpR"}, timeout=10)
    except Exception as e:
        log.warning(f"Melding versturen mislukt: {e}")


def send(text):
    if enabled():
        threading.Thread(target=_send, args=(text,), daemon=True).start()
