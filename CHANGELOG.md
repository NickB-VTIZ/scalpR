# Changelog

## 1.1.0
- Strategiekeuze in de interface: Trend-pullback, VWAP-reversion, Bollinger-squeeze breakout,
  NY opening-range breakout. Parameters per strategie.
- Backtest kan alle strategieën naast elkaar vergelijken (volledig, per helft, zonder fees).
- PnL-reset: "PnL sinds reset" met ↺-knop; tradelijst wordt gearchiveerd in ./data.
  In dry-mode wordt de papieren equity terug op $10.000 gezet.
- Papieren equity en PnL-basis blijven bewaard na herstart (./data/state.json).
- Oude settings.json wordt automatisch omgezet.

## 1.0.4
- `Cache-Control: no-store` op alle antwoorden, zodat Cloudflare de loginpagina niet cachet
  (anders bleef je na inloggen via de tunnel op het loginscherm).

## 1.0.3
- Login bleef hangen op het loginscherm via http://NAS-IP:3020: cookie-instelling `COOKIE_SECURE=auto`
  (standaard) kiest nu zelf Secure via https/tunnel en gewoon via http. SameSite=Lax.

## 1.0.2
- Wachtwoord instellen via `python passwd.py` in de container (scrypt-hash in /data/auth.json).
  Lost op dat Docker Compose `$` uit UI_PASSWORD weghaalt.
- Bij het opstarten logt de app waar het wachtwoord vandaan komt (en hoe lang het is).

## 1.0.1
- Wachtwoord uit .env wordt opgeschoond (spaties, aanhalingstekens, Windows-regeleinden).

## 1.0.0
- Eerste versie: trend-pullback-strategie op 5m, modi dry/testnet/live, webinterface met grafiek,
  start/pauze/noodstop, instelbaar risico met harde plafonds, backtest en tradejournaal.
