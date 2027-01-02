"""Minimale Deribit REST-client (API v2, JSON-RPC over HTTP GET).

Enkel de calls die de bot nodig heeft. Standaard op TESTNET.
"""
import time
import requests

TESTNET = "https://test.deribit.com/api/v2"
MAINNET = "https://www.deribit.com/api/v2"


class DeribitError(Exception):
    pass


class Deribit:
    # 10041 settlement_in_progress, 10028 too_many_requests, 10047 matching_engine_queue_full
    RETRY_CODES = {10041, 10028, 10047}
    RETRY_MAX_WAIT = 90.0   # seconden

    @staticmethod
    def log(msg):
        import logging
        logging.getLogger("deribit").warning(msg)

    def __init__(self, client_id=None, client_secret=None, testnet=True, timeout=10):
        self.base = TESTNET if testnet else MAINNET
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self.session = requests.Session()
        self._token = None
        self.scope = ""
        self._token_exp = 0

    # ---------- intern ----------
    def _auth(self):
        if self._token and time.time() < self._token_exp - 60:
            return
        if not (self.client_id and self.client_secret):
            raise DeribitError("Geen API-sleutels ingesteld")
        res = self._call("public/auth", {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }, private=False)
        self._token = res["access_token"]
        self.scope = res.get("scope") or ""
        self._token_exp = time.time() + res["expires_in"]

    def _call(self, method, params=None, private=False, retries=3):
        params = {k: (str(v).lower() if isinstance(v, bool) else v)
                  for k, v in (params or {}).items()}
        headers = {}
        if private:
            self._auth()
            headers["Authorization"] = f"Bearer {self._token}"
        last, attempt, waited, renewed = None, 0, 0.0, False
        if method in ("private/buy", "private/sell"):
            retries = 1   # na een time-out kan de order wél aangekomen zijn: herhalen = dubbele positie
        while True:
            try:
                r = self.session.get(f"{self.base}/{method}", params=params,
                                     headers=headers, timeout=self.timeout)
                data = r.json()
            except (requests.RequestException, ValueError) as e:
                last, attempt = e, attempt + 1
                if attempt >= retries:
                    raise DeribitError(f"{method}: netwerkfout na {retries} pogingen: {last}")
                time.sleep(1.5 * attempt)
                continue
            if "error" in data:
                code = (data["error"] or {}).get("code")
                # Tijdelijke fouten: dagelijkse settlement (08:00 UTC, enkele seconden) of te veel
                # verzoeken -> even wachten en opnieuw proberen i.p.v. het signaal te verliezen.
                if code in self.RETRY_CODES and waited < self.RETRY_MAX_WAIT:
                    pause = 2.0 if code == 10041 else 1.0
                    self.log(f"Deribit {method}: {data['error'].get('message')} – opnieuw over {pause:.0f} s")
                    time.sleep(pause)
                    waited += pause
                    continue
                # Toegang vervallen: sleutel op Deribit gewijzigd of token verlopen. Eén keer opnieuw aanmelden.
                # Veilig bij orders: Deribit heeft dit verzoek geweigerd, er is dus niets uitgevoerd.
                if private and code in (13004, 13009) and not renewed:
                    renewed, self._token = True, None
                    self._auth()
                    headers["Authorization"] = f"Bearer {self._token}"
                    continue
                if method == "public/auth" and code == 13004:
                    raise DeribitError("Deribit weigert je API-sleutel. Controleer DERIBIT_CLIENT_ID en DERIBIT_CLIENT_SECRET "
                                       "in .env (een testnetsleutel werkt niet op de echte Deribit, en omgekeerd)")
                if private and code in (13004, 13021):
                    raise DeribitError(f"Je API-sleutel heeft niet de juiste rechten voor {method.split('/')[-1]}. "
                                       "Nodig: account read, trade read_write")
                raise DeribitError(f"{method}: {data['error']}")
            return data["result"]

    # ---------- publiek ----------
    def candles(self, instrument, resolution="5", start_ms=None, end_ms=None):
        end_ms = end_ms or int(time.time() * 1000)
        start_ms = start_ms or end_ms - 300 * 5 * 60 * 1000
        r = self._call("public/get_tradingview_chart_data", {
            "instrument_name": instrument, "resolution": resolution,
            "start_timestamp": start_ms, "end_timestamp": end_ms,
        })
        return [
            {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}
            for t, o, h, l, c, v in zip(r["ticks"], r["open"], r["high"],
                                        r["low"], r["close"], r["volume"])
        ]

    def ticker(self, instrument):
        return self._call("public/ticker", {"instrument_name": instrument})

    # ---------- privé ----------
    def equity_btc(self, currency="BTC"):
        return self._call("private/get_account_summary",
                          {"currency": currency}, private=True)["equity"]

    def position(self, instrument):
        """Positiegrootte in USD: + long, - short, 0 flat."""
        p = self._call("private/get_position",
                       {"instrument_name": instrument}, private=True)
        self.last_position = p   # bevat o.a. floating_profit_loss (in BTC)
        return p["size"], p.get("average_price") or 0.0

    def open_orders(self, instrument):
        return self._call("private/get_open_orders_by_instrument",
                          {"instrument_name": instrument}, private=True)

    def cancel_all(self, instrument):
        return self._call("private/cancel_all_by_instrument",
                          {"instrument_name": instrument}, private=True)

    def market(self, side, instrument, amount, label="scalper", reduce_only=False):
        return self._call(f"private/{side}", {
            "instrument_name": instrument, "amount": amount, "type": "market",
            "label": label, "reduce_only": reduce_only,
        }, private=True)

    def stop_market(self, side, instrument, amount, trigger_price, label="scalper-sl"):
        return self._call(f"private/{side}", {
            "instrument_name": instrument, "amount": amount, "type": "stop_market",
            "trigger_price": trigger_price, "trigger": "last_price",
            "reduce_only": True, "label": label,
        }, private=True)

    def limit(self, side, instrument, amount, price, reduce_only=True, label="scalper-tp"):
        return self._call(f"private/{side}", {
            "instrument_name": instrument, "amount": amount, "type": "limit",
            "price": price, "reduce_only": reduce_only, "label": label,
        }, private=True)

    # ---------- markt-scanner (lineaire USDC-perpetuals) ----------
    def linear_perps(self):
        r = self._call("public/get_instruments", {"currency": "USDC", "kind": "future", "expired": False})
        return {i["instrument_name"]: i for i in r
                if i["instrument_name"].endswith("-PERPETUAL") and i.get("instrument_type") == "linear"}

    def summaries(self):
        r = self._call("public/get_book_summary_by_currency", {"currency": "USDC", "kind": "future"})
        return {x["instrument_name"]: x for x in r if x["instrument_name"].endswith("-PERPETUAL")}

    def usdc_account(self):
        """(equity, vrije marge) in USD. Met cross collateral telt het totale onderpand mee."""
        a = self._call("private/get_account_summary", {"currency": "USDC"}, private=True)
        eq = a.get("equity") or 0.0
        if a.get("cross_collateral_enabled") and a.get("total_equity_usd") is not None:
            eq = a["total_equity_usd"]
        return eq, a.get("available_funds") or 0.0

    def balances(self):
        """Saldo per munt, enkel de munten waar iets op staat."""
        r = self._call("private/get_account_summaries", {}, private=True)
        return {x["currency"]: x["equity"] for x in r.get("summaries", []) if abs(x.get("equity") or 0) > 1e-9}

    def usdc_positions(self):
        r = self._call("private/get_positions", {"currency": "USDC", "kind": "future"}, private=True)
        return {x["instrument_name"]: x for x in r if x.get("size")}

    def close_limit(self, instrument, price):
        """Sluit de volledige positie met een limietorder (Deribit maakt er zelf reduce-only van)."""
        return self._call("private/close_position",
                          {"instrument_name": instrument, "type": "limit", "price": price}, private=True)

    def cancel_limits(self, instrument):
        """Enkel gewone limietorders (target, vorige sluitpoging); de stop blijft staan."""
        return self._call("private/cancel_all_by_instrument",
                          {"instrument_name": instrument, "type": "limit"}, private=True)

    def order_book(self, instrument, depth=20):
        return self._call("public/get_order_book", {"instrument_name": instrument, "depth": depth})

    def margins(self, instrument, amount, price):
        """Marge die Deribit voor JOUW account vraagt (particulieren krijgen op sommige markten minder hefboom)."""
        return self._call("private/get_margins", {"instrument_name": instrument, "amount": amount, "price": price},
                          private=True)

    def order_state(self, order_id):
        return self._call("private/get_order_state", {"order_id": order_id}, private=True)

    def user_trades(self, instrument, start_ms):
        """Alle eigen fills sinds start. Deribit geeft standaard enkel de laatste 24 u; ouder zit in 'historical'."""
        now = int(time.time() * 1000)
        out = {}
        for old in ([False, True] if now - start_ms > 23 * 3_600_000 else [False]):
            r = self._call("private/get_user_trades_by_instrument_and_time", {
                "instrument_name": instrument, "start_timestamp": int(start_ms), "end_timestamp": now + 60_000,
                "count": 1000, "historical": "true" if old else "false"}, private=True)
            out.update({t["trade_id"]: t for t in r.get("trades", [])})
        return list(out.values())

    def stop_mark(self, side, instrument, amount, trigger_price, label="scanner-sl"):
        """Stop op de markprijs: op dunne markten kan één losse trade de last_price doen uitschieten."""
        return self._call(f"private/{side}", {
            "instrument_name": instrument, "amount": amount, "type": "stop_market",
            "trigger_price": trigger_price, "trigger": "mark_price",
            "reduce_only": True, "label": label}, private=True)
