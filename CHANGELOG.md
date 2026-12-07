# Changelog

## 1.0.2
- Wachtwoord instellen via `python passwd.py` in de container (scrypt-hash in /data/auth.json).
  Lost op dat Docker Compose `$` uit UI_PASSWORD weghaalt.
- Bij het opstarten logt de app waar het wachtwoord vandaan komt (en hoe lang het is).

## 1.0.1
- Wachtwoord uit .env wordt opgeschoond (spaties, aanhalingstekens, Windows-regeleinden).

## 1.0.0
- Eerste versie: trend-pullback-strategie op 5m, modi dry/testnet/live, webinterface met grafiek,
  start/pauze/noodstop, instelbaar risico met harde plafonds, backtest en tradejournaal.
