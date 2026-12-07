# scalpR

BTC 5m-scalper voor Deribit (BTC-PERPETUAL) met webinterface. Python/Flask, één container.
Zelfde opbouw als de andere apps: image op GHCR, versiebeheer via het app-dashboard.

## Eerste installatie op de NAS
```bash
cd /volume1/docker
git clone https://github.com/NickB-VTIZ/scalpR.git && cd scalpR
cp .env.example .env && nano .env      # UI_PASSWORD, SECRET_KEY, Deribit testnet-sleutels
echo "APP_VERSION=1.0.0" >> .env
mkdir -p data                          # Synology maakt bind-mountmappen niet zelf aan
sudo docker compose pull && sudo docker compose up -d
```
Voeg daarna `apps.config.snippet.json` toe aan `/volume1/docker/apps.config.json` (array `apps`).
Vanaf dan bijwerken/terugrollen via het dashboard.

## Wachtwoord
Aanbevolen: `sudo docker exec -it scalpr python passwd.py` (gehasht in `./data/auth.json`, geen herstart nodig,
heeft voorrang op `UI_PASSWORD`). In `.env` wordt een `$` door Docker Compose weggehaald.

Bereikbaar op `http://10.18.0.1:3020`.
Via de tunnel: zet er **Cloudflare Access** voor, want deze interface kan posities openen en sluiten.

## Nieuwe versie uitbrengen
```bash
npm version patch        # of minor / major (past enkel package.json aan)
git push --follow-tags
```
De workflow **Release image** bouwt `ghcr.io/nickb-vtiz/scalpr:<versie>` en maakt GitHub Release `v<versie>`.
Daarna verschijnt in het dashboard de badge "Nieuw: vX.Y.Z".

Tests lokaal: `pip install -r requirements.txt pytest && pytest -q tests`

## Modi (alleen via `.env`, bewust niet via de UI)
`dry` (papier) → `testnet` (nepgeld, minstens 2–4 weken) → eventueel `live` met
`CONFIRM_LIVE=JA_IK_BEGRIJP_HET_RISICO`, een klein bedrag en een API-sleutel **zonder opnamerechten**.

## Strategieën (kiezen in de interface)
| Strategie | Idee |
|---|---|
| Trend-pullback | Met de trend (EMA 21/50/200) instappen na een terugval, RSI-herstel als trigger |
| VWAP-reversion | Terug naar de dag-VWAP na een overdreven uitschieter, alleen in een zijwaartse markt |
| Bollinger-squeeze breakout | Uitbraak met volume na een periode van lage volatiliteit |
| NY opening-range breakout | Uitbraak uit de range van de eerste 30 min na 9:30 New York |

Vergelijk ze eerst met de backtest ("Alle strategieën vergelijken") voor je er één activeert.

## Interface
Live prijs, equity, PnL, positie met SL/TP · 5m-grafiek met EMA 21/50/200 · start / pauze / **noodstop**
· risico- en strategieparameters (begrensd door `HARD_MAX_*` in `.env`) · backtest · tradejournaal · log.

Pauze laat een open positie staan, met haar SL/TP-orders nog actief. De noodstop sluit alles.

## Data
`./data/settings.json`, `./data/trades.csv`, `./data/bot.log`. Geen database: het dashboard maakt
voor deze app geen DB-backup; kopieer `./data` als je de historiek wilt bewaren.
