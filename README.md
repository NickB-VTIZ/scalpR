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
Vanaf dan bijwerken in de app zelf (knop **Update naar vX.Y.Z**), of bijwerken/terugrollen via het dashboard.
Staat de map niet in `/volume1/docker/scalpR`, zet dan `SCALPR_DIR` in `.env`.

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
| Mean Reversion Channel | Terug naar het gemiddelde nadat de koers buiten het buitenkanaal (SuperSmoother ± π × gem. range) ging en weer binnen sluit |
| RSI(2) dip-koper | Korte, scherpe dip (RSI(2) < 10) kopen in een stijgende markt; kleine target, ruimere stop |
| Bollinger-fade | Terug binnen de 2,5σ-band in een vlakke markt, richting middenband |
| NY opening-range breakout | Uitbraak uit de range van de eerste 30 min na 9:30 New York |

Per strategie kies je een **timeframe** (1m – 1d) en een modus:
- **uit**
- **signaal**: meldt signalen en houdt een *virtuele* positie bij (eigen papieren rekening van $10.000)
- **handelen**: zoals signaal, en opent ook echte orders

Deribit kent per account één nettopositie op BTC-PERPETUAL, dus er is maximaal **één echte positie tegelijk**:
het eerste bevestigde signaal van een strategie op "handelen" opent ze. De tabel "Resultaat per strategie"
toont virtuele en echte resultaten naast elkaar.

Signalen worden bevestigd bij het sluiten van een candle van de gekozen timeframe (de engine kijkt elke minuut). Daarnaast volgt een monitor elke 15 s de markt
(stops/targets en signalen "in vorming").

Vergelijk de strategieën eerst met de backtest ("Alle strategieën vergelijken").

## Backtest
- Elke Deribit-timeframe: 1m, 3m, 5m, 10m, 15m, 30m, 1u, 2u, 3u, 6u, 12u, 1d (1m max. 60 dagen, 3m max. 180, rest tot 730).
- **Elke bron apart** of **alles samen** (zoals live: één positie tegelijk, eerste signaal in prioriteitsvolgorde wint),
  met bijdrage per bron en hoeveel signalen wegvielen omdat er al een positie openstond.
- Aantal trades, trades per week en per maand, en een volledige tradelijst (filter per bron, CSV-export).
- Candles worden bewaard in `./data/cache`, volgende backtests halen enkel het ontbrekende op.
- De NY opening-range breakout is bedoeld voor timeframes tot 30m.

## Strategie-zoeker
Test per strategie een raster van parameters (o.a. target/stop) op echte Deribit-data, voor de gekozen
timeframes (standaard 5m en 15m, 180 dagen). Er wordt geoptimaliseerd op de eerste 70% en beoordeeld op de
laatste 30% (walk-forward). "Voldoet" = test-winrate ≥ minimum én profit factor > 1 op train en test.
Met "Toepassen" worden parameters + timeframe ingesteld (modus "signaal").

## Crypto Ed (X)
Tweets van @Crypto_Ed_NL als extra signaalbron (analyse, backtest, grafiek – nog niet live).
- Ophalen via de X API: zet `X_BEARER_TOKEN` in `.env` en klik "Tweets ophalen". X rekent per gelezen post
  (pay-per-use); bewaarde tweets worden niet opnieuw opgehaald.
- Of importeer zelf: X-archief (`tweets.js`), CSV (`datum`,`tekst`) of tekstregels `YYYY-MM-DD HH:MM tekst`.
- Een NL/EN-parser haalt richting (long/short) en niveaus (entry, SL, TP) uit de tekst. Controleer en corrigeer
  in de lijst; zonder niveau gebruikt de backtest de ingestelde stop/target-%.
- Analyse: hoe vaak bewoog BTC 1u / 4u / 24u na de call in de aangegeven richting.

## Meldingen
Zet `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` en/of `NTFY_URL` in `.env` (daarna `docker compose up -d`).
Je krijgt dan een bericht bij elk signaal, elke echte entry/exit, en bij fouten of de dagelijkse verliesgrens.

## Posities
Een positie (echt of virtueel) sluit **enkel** op de stop, het target of handmatig (✕ Sluiten bij Positie,
of de noodstop). Er is geen tijdstop.

## Interface
Live prijs, equity, PnL, positie met SL/TP · 5m-grafiek met EMA 21/50/200 · start / pauze / **noodstop**
· risico- en strategieparameters (begrensd door `HARD_MAX_*` in `.env`) · backtest · tradejournaal · log.

Pauze laat een open positie staan, met haar SL/TP-orders nog actief. De noodstop sluit alles.

## Data
`./data/settings.json`, `./data/trades.csv`, `./data/bot.log`. Geen database: het dashboard maakt
voor deze app geen DB-backup; kopieer `./data` als je de historiek wilt bewaren.

## Licenties
De grafiek gebruikt [TradingView Lightweight Charts™](https://github.com/tradingview/lightweight-charts) (Apache 2.0), meegeleverd in `app/static/vendor/`.

## Verhuizen naar een eigen server (VPS)

Nodig: een VPS met Docker, liefst in de EU, en een nieuwe Cloudflare-tunnel (Zero Trust, Networks, Tunnels) met
public hostname `scalpr.…` naar `http://app:8088`. **Laat nooit twee kopieën met dezelfde Deribit-sleutel draaien.**

Op de NAS, als root (`sudo -i`):
```bash
cd /volume1/docker/scalpR && docker compose down
tar czf - -C /volume1/docker scalpR | ssh root@SERVER-IP 'tar xzf - -C /opt'
mv .env .env.verhuisd        # zo kan de NAS-versie niet per ongeluk opnieuw starten
```
Op de server:
```bash
cd /opt/scalpR && sudo sh server-start.sh
```
Open posities houden intussen hun stop en target op Deribit. Terug naar de NAS: omgekeerd, en `.env.verhuisd` weer `.env` noemen.

### VPS met Traefik (Hostinger)
Gebruik `compose.hostinger.yml` als project `scalpr` in de Docker Manager, met `APP_VERSION`, `SCALPR_HOST` en `MODE` als
omgeving. Stel daarna het wachtwoord in met `docker exec -it scalpr python passwd.py`. Sleutels zet je in `/docker/scalpr/.env`,
gevolgd door `cd /docker/scalpr && docker compose up -d`.

## Live gaan (echt geld)

1. Maak op www.deribit.com een API-sleutel met `account: read`, `trade: read_write`, `wallet: none`. Testnetsleutels werken hier niet.
2. Zet USDC op je Deribit-rekening.
3. Pas `.env` aan: `MODE=live`, `CONFIRM_LIVE=JA_IK_BEGRIJP_HET_RISICO`, `DERIBIT_CLIENT_ID` en `DERIBIT_CLIENT_SECRET`.
4. `sudo docker compose up -d`, open de app en klik op **Start handelen** voor de live-check.

Terug naar testnet: `MODE=testnet` met je testnetsleutels. Beide modi houden hun eigen gegevens.

## Terminal (startpagina)

Scant bij elke gesloten 5m-candle alle liquide USDC-perpetuals van Deribit: een slot buiten het bereik van de vorige 2 uur, met minstens 2x het gemiddelde volume, geeft een signaal.

- **Virtueel portfolio**: loopt altijd, op mainnet-koersen, zonder orders.
- **Testnet/echt portfolio**: orders volgens `MODE`. Vraagt **USDC** op Deribit (of cross collateral).
- Positiegrootte = risico % / stopafstand, met als plafond 20x, 80 % van de hefboom die de markt toelaat en je maximale positie.
- Na een update of herstart start het handelen vanzelf, behalve na een NOODSTOP (uitzetten: `AUTO_RESUME=false`).
- Pauze stopt nieuwe orders tot je zelf start of tot de volgende herstart; open posities houden hun stop en target op Deribit. NOODSTOP sluit alle echte posities.
- De BTC-strategieën staan op `/btc`, met eigen Start en Pauze.
