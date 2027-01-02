# Changelog

## 5.3.2

- Na elke echte order controleert scalpR op Deribit of de positie, de stop en het target er staan (**GECONTROLEERD** in het logboek en een ✓ bij de positie). Wijkt de grootte af, dan volgt een ALARM.
- Startkapitaal live is $400.
- Elke scan schrijft een regel in het serverlogboek: handelt of pauze, aantal markten, signalen en open posities. Paginaverzoeken worden niet meer gelogd.

## 5.3.1

- Fix: wijzig je de rechten van je API-sleutel op Deribit, dan meldt scalpR zich vanzelf opnieuw aan. Voorheen bleef hij "invalid_credentials" geven tot een herstart.
- Duidelijke melding als de sleutel geweigerd wordt of rechten mist.

## 5.3.0

- **Automatisch starten** staat uit en is nu een instelling in de app. Na een update of herstart gebeurt er niets tot je zelf op Start klikt (scanner en BTC-strategieën).
- **Koppeling controleren** (live): leest je Deribit-rekening, saldi, rechten, hefboom en orderboeken, zonder orders te plaatsen.
- Alles van het virtuele portfolio is verborgen, ook op de pagina met BTC-strategieën en bij de instellingen.
- Live begint met maximaal 4 posities tegelijk.

## 5.2.0

- `compose.hostinger.yml`: scalpR op een VPS met Traefik (Hostinger Docker Manager), met updates vanuit de app.
- Zonder wachtwoord start de app nu wel, maar is inloggen geblokkeerd tot je er een instelt met `passwd.py`.
- Je blijft ingelogd na een herstart, ook zonder `SECRET_KEY`.
- Aanmeldpogingen worden ook op het echte netwerkadres geteld, zodat een vervalste Cloudflare-header niet helpt.

## 5.1.0

- scalpR kan verhuizen naar een eigen server (VPS): `server-start.sh` controleert of Deribit bereikbaar is, sluit de poort af voor het internet en start een eigen Cloudflare-tunnel. Stappen in de README. Op de NAS verandert er niets.

## 5.0.0

- Klaar voor echt geld (`MODE=live`). Live heeft een eigen map (`data/live`): testnetposities en -resultaten komen er niet in terecht, je instellingen gaan wel mee.
- **Live-check** vóór de eerste start: sleutel en rechten, USDC-saldo, hefboom die Deribit jouw account geeft, orderboeken en risico. Mag de sleutel geld opnemen, dan start scalpR niet.
- De eerste keer live start je zelf. Daarna hervat scalpR na een update of herstart, behalve na een NOODSTOP.
- Positiegrootte houdt rekening met de hefboom van je eigen account (particulieren krijgen 5x op aandelen en grondstoffen).
- Live alleen instappen als het orderboek vlak bij de prijs genoeg aanbod heeft om er ook weer uit te raken.
- **Startkapitaal**: scalpR rekent met dit bedrag plus zijn eigen resultaat, ook als er meer op je rekening staat. Live begint op $300.
- Het virtuele portfolio is in live verborgen en staat stil. Terugzetten kan bij Instellingen.
- De BTC-strategieën staan in live eerst allemaal op signaal: geen echte orders tot je dat zelf aanzet.

## 4.3.1

- Alle posities die op Deribit (USDC) openstaan zijn nu in de app te sluiten, ook losgelaten of zelf geopende: zie "Andere open posities op Deribit".
- **Toch sluiten** is altijd beschikbaar, ook bij een leeg orderboek. Op testnet blijft de order dan klaarliggen en wordt ze elke minuut 1 % aantrekkelijker, tot 10 % van de markprijs.

## 4.3.0

- Updates vanuit de app: is er een nieuwe versie, dan verschijnt bovenaan **Update naar vX.Y.Z**. Een aparte container (`scalpr-updater`) voert de update uit en zet de vorige versie terug als de nieuwe niet start. De app zelf krijgt geen toegang tot Docker. Het app-dashboard blijft ook werken.
- Vastzittende posities: je ziet nu wat meteen sluiten kost, en kiest **Toch sluiten** (beste beschikbare prijs) of op testnet **Loslaten** (afboeken en de plek vrijgeven).
- Instappen gebeurt alleen nog als er ook genoeg aanbod is om er weer uit te raken.
- Knoppen en PnL staan vooraan in de tabel met posities, zodat je op gsm niet hoeft te schuiven.

## 4.2.0

- Elke testnet-trade loopt nu tegelijk ook in het virtuele portfolio, op echte mainnet-koersen, ook als de virtuele plekken vol zijn. Sluit je een testnet-trade zelf, dan sluit de virtuele mee. Signalen die testnet overslaat blijven virtueel ook meedoen.
- De virtuele kaart toont apart het resultaat van de trades die samen met testnet liepen.
- Het virtuele portfolio begint bij deze update eenmalig opnieuw met $300. De oude gegevens staan in `data/scanner_state_voor_4.2.json`. Bij "Virtueel opnieuw beginnen" kies je zelf het bedrag.

## 4.1.0

- Markten negeren: verliest een markt 3 keer op rij (virtueel of testnet/echt), dan vraagt scalpR of je ze wilt negeren of houden. Ook als melding via Telegram/ntfy.
- Nieuw overzicht "Resultaat per markt", met virtueel en testnet naast elkaar. Daar kun je elke markt negeren of weer laten meedoen.

## 4.0.4

- Fix: posities van de scanner sluiten lukte niet bij een dun orderboek, en de oude knop annuleerde dan ook de stop en het target. Sluiten gebeurt nu met een limietorder die elke 5 s opnieuw geplaatst wordt (tot 3 % van de markprijs) tot alles gevuld is. De stop blijft intussen staan.
- scalpR controleert elke minuut of stop en target er nog staan en plaatst ze opnieuw. Is de koers al voorbij de stop, dan wordt de positie gesloten.
- Fix: een positie die op Deribit al weg was, kon in de app open blijven staan. Fills ouder dan 24 uur worden nu ook gevonden, zodat de PnL van lange trades klopt.

## 4.0.3

- De dagelijkse verliesgrens van de scanner staat uit, voor testnet/echt en virtueel. Weer aanzetten kan bij Instellingen (0 = geen grens).

## 4.0.2

- Fix: twee virtuele posities konden samen alle hefboom opgebruiken, waardoor de derde plek nooit gevuld werd ("positie te klein"). De max. hefboom wordt nu gelijk verdeeld over de plekken (20x bij 3 plekken = max. 6,7x per positie). Met één plek verandert er niets.
- Duidelijkere melding als de hefboom of het saldo niet volstaat.

## 4.0.1

- Na een update of herstart start het handelen altijd vanzelf (scanner en BTC-strategieën), ook als je gepauzeerd had. Uitzondering: na een NOODSTOP blijft alles uit tot je zelf op Start klikt.
- `AUTO_RESUME` vervangt `AUTOSTART` (die laatste wordt genegeerd). Uitzetten kan met `AUTO_RESUME=false` in `.env`.

## 4.0.0

- Nieuwe startpagina: **scalpR Terminal**. Interactief uitbraakveld met alle markten tussen hun 2-uursmuren, kluis, marktradar, grafiek met meebewegende muren en 2x-volumelijn, live koersen elke 5 s, en aftelling naar de volgende scan. De BTC-strategieën staan nu op `/btc`.
- Twee gescheiden portfolio's (testnet/echt en virtueel), elk met eigen saldo, posities, trades en verloop.
- Fix: virtuele trades en de radar stonden stil zolang de bot op Pauze stond, dus ook na elke update of herstart. Virtueel loopt nu altijd.
- Virtueel mag 3 posities tegelijk openen (instelbaar), zodat één lange trade de rest niet blokkeert.
- Start handelen / Pauze op de terminal gelden enkel voor de scanner; de BTC-strategieën hebben hun eigen knoppen. Op testnet hervat de scanner na een herstart, met echt geld nooit vanzelf.
- Een fout op de handelsrekening legt het virtuele portfolio niet meer stil.

## 3.1.0

- Het virtuele portfolio van de scanner loopt nu altijd mee, ook in de modus Handelen. Het volgt dezelfde regels en limieten op echte mainnet-koersen, ook als de echte order op testnet niet lukt.
- Echt en virtueel staan los van elkaar: eigen rekening, posities, trades en wachttijd per markt.

## 3.0.1

- Scanner controleert vóór elke order het orderboek van het platform waarop je handelt. Leeg, te dun of een te grote spread: de markt wordt overgeslagen (of de positie verkleind) in plaats van "order niet uitgevoerd".
- Fix: bij een gedeeltelijk gevulde order wordt de rest geannuleerd, zodat die later niet zonder stop kan vullen.

## 3.0.0

- Nieuw: **Markt-scanner** (`/scanner`). Scant bij elke gesloten 5m-candle alle USDC-perpetuals op Deribit (crypto, memecoins, aandelen, goud, olie) op een uitbraak uit het 2-uursbereik met minstens 2x het gemiddelde volume.
- Hefboom tot 20x, begrensd door de limiet van elke markt, je risico per trade en de afstand tot liquidatie.
- Stop (markprijs) en target staan als reduce-only orders op Deribit. Geen tijdstop. Lukt de stop niet, dan wordt de positie meteen gesloten.
- Staat standaard op **Virtueel**; Handelen zet je zelf aan. Vraagt USDC (of cross collateral) op je Deribit-rekening.
- Backtest over meerdere markten met kosten, twee helften en resultaat per markt.
- NOODSTOP sluit nu ook alle scannerposities.
- Fix: een order wordt na een netwerkfout niet meer automatisch herhaald (kon een dubbele positie geven).

## 2.3.3
- FIX: orders tijdens de dagelijkse Deribit-settlement (08:00 UTC = 09:00 Belgische tijd) faalden met
  10041 "settlement_in_progress". Tijdelijke fouten (settlement, te veel verzoeken, volle wachtrij)
  worden nu tot 90 s opnieuw geprobeerd i.p.v. het signaal te verliezen.

## 2.3.2
- Equity ook in BTC (testnet/live: rechtstreeks het Deribit-saldo; dry: omgerekend tegen de koers).

## 2.3.1
- Overzicht bovenaan herwerkt in 5 blokken: Markt (prijs + trend/RSI/ATR), Rekening (equity + trades vandaag),
  Echte PnL (vandaag | sinds reset, elk met gesloten/open), Virtueel en Positie (met instap, mark, stop/target,
  hefboom/liquidatie en knop "Positie sluiten").
- FIX: na een PnL-reset toonden de detailregels nog even de oude waarden.

## 2.3.0
- Positie-kaart toont de echte positie zoals Deribit: grootte in USD en BTC, instap, mark-prijs,
  PnL (omgerekend tegen de Deribit-markprijs), ROE % (t.o.v. marge, zoals Deribit) én % van je equity,
  hefboom en liquidatieprijs, plus welke strategie de positie opende.
- Resultaattabel: nieuwe kolom "Open echte positie", los van de virtuele positie.

## 2.2.1
- FIX: interface bleef leeg door een syntaxfout in de JavaScript (v2.2.0). Test toegevoegd die de JS controleert.

## 2.2.0
- Tijdstop volledig verwijderd (live, virtueel, backtest, strategie-zoeker, Crypto Ed): een positie sluit
  enkel op SL, TP of handmatig. In de backtest worden posities die aan het einde van de data nog openstaan
  afgesloten als "EINDE".
- Nieuwe knop "✕ Sluiten" bij de positie: echte positie + SL/TP-orders sluiten zonder de bot te pauzeren.

## 2.1.0
- Strategie-zoeker: doel kiezen (hoogste profit factor – standaard –, netto of winrate). Profit factor
  wordt beoordeeld als de zwakste van train én test (consistentie). Tijdstop wordt mee gevarieerd
  (384 combinaties per timeframe). Standaard 5m, 15m, 30m, 1u en 3u.
- "Alle aanbevolen instellingen toepassen": per strategie de beste timeframe + parameters in één klik.
- "↺ Standaard strategieën" en "↺ Standaard risico": terug naar de standaardinstellingen (modi blijven).

## 2.0.0
- Strategie-zoeker: raster van parameters per strategie op echte data (5m/15m/…), walk-forward
  (70% train / 30% test), filter op winrate en profit factor, "Toepassen" met één klik.
- Nieuwe strategieën gericht op hoge winrate: RSI(2) dip-koper (Connors-stijl, trendfilter)
  en Bollinger-fade. Beide standaard op "signaal".

## 1.9.6
- PnL-kaarten tonen de echte PnL van echte trades: gerealiseerd (journaal) + open positie
  (testnet/live: floating PnL van Deribit). Virtuele trades staan apart in een eigen kaart.
- Dagelijkse verliesgrens kijkt naar echte PnL én equity-verandering (de strengste van beide).

## 1.9.5
- Grafiek: huidige tijd en aftelling tot de volgende candle (linksboven), plus aftelling onder het
  prijslabel op de rechteras, zoals op TradingView. Volgt de gekozen grafiek-timeframe.

## 1.9.4
- Standaard risico per trade 4% (bestaande instellingen worden eenmalig op 4% gezet).
- Risicoplafond standaard 10% en nooit lager dan 4%, zodat .env niet aangepast hoeft te worden.

## 1.9.3
- Virtuele posities die nog op de oude $10.000 openstonden, worden herschaald naar je echte equity.

## 1.9.2
- Virtuele trades gebruiken je echte beschikbare equity (dry: papieren rekening, testnet/live: Deribit-saldo)
  en dezelfde sizing als een echte trade (risico, hefboom, max. positie, liquidatie-beveiliging).
  Virtuele PnL % is t.o.v. je echte equity.
- Oude virtuele posities op een afwijkende testnet-koers (>20% van de marktprijs) worden opgeruimd.

## 1.9.1
- Grotere posities mogelijk: plafonds blijven in .env (HARD_MAX_RISK_PCT, HARD_MAX_LEVERAGE,
  HARD_MAX_POSITION_USD), hefboom tot het Deribit-maximum van 50x. Backtest gebruikt je hefboom (niet meer max. 5x).
- Liquidatie-beveiliging: positie wordt verkleind als de liquidatie anders vóór de stop zou liggen.
- Risico-samenvatting in de UI: max. verlies per trade, max. positie, liquidatie-afstand.

## 1.9.0
- Timeframe per strategie (1m – 1d): elke strategie zoekt signalen en handelt op haar eigen timeframe;
  de engine kijkt elke minuut welke candles gesloten zijn. Tijdstop telt in candles van die timeframe.
- Grafiek: timeframe kiezen (1m – 1d).
- FIX: marktdata (signalen, virtuele posities, grafiek) komt altijd van Deribit mainnet. Op testnet
  werden tot nu de testnet-koersen gebruikt, die kunnen afwijken van de echte markt.
- Testnet-orders: stop/target als %-afstand t.o.v. de testnet-fill; de grafiek toont de mainnet-referentie.

## 1.8.0
- Signaal van een strategie op "signaal" handmatig nemen: knop "Trade toch nemen" in de flash-balk
  en in de signalenlijst, met aftelling. Kan enkel als er geen echte positie openstaat, binnen
  OFFER_MINUTES (standaard 5 min), als de koers nog tussen stop en target staat en nog niet meer dan
  de helft richting target liep. Bevestiging met modus, stop, target en risico. Daily limits blijven gelden.

## 1.7.2
- Open virtuele positie toont naast het bedrag ook het % van de papieren rekening.

## 1.7.1
- "Open virtuele positie": toont LONG/SHORT @ instapprijs, PnL en R-multiple; tooltip met SL/TP/grootte.
- Negatieve bedragen als −$145,91 i.p.v. $-145,91.
- Vangnet: een virtuele positie sluit meteen als de koers al voorbij de stop staat (bv. na een herstart).
- Tijdstop van virtuele posities geldt ook als de bot gepauzeerd is.

## 1.7.0
- Nieuw signaal flasht: knipperende groene/rode balk bovenaan, rij licht op, geluid (aan/uit),
  optionele bureaubladmelding, knipperende paginatitel en oranje stip op het icoon.
- Paginatitel toont live: status (● draait / ⏸ pauze), prijs, PnL vandaag, positie en open virtuele posities.
- Eigen icoon (candles + scalpel), favicon met statusstip (groen = draait, grijs = pauze),
  web-manifest zodat je scalpR als app op je gsm/desktop kunt installeren.

## 1.6.0
- Nieuwe strategie: Mean Reversion Channel (SuperSmoother-gemiddelde met binnen- en buitenkanaal).
  Instap bij terugkeer binnen het buitenkanaal, target richting gemiddelde of binnenkanaal.
  Kanaal ook zichtbaar in de grafiek. Standaard op "signaal".

## 1.5.0
- Backtest op elke timeframe (1m–1d), tot 730 dagen, met candle-cache op de NAS.
- Backtest "alles samen" zoals live (één positie, eerste signaal wint) met bijdrage per bron.
- Aantal trades, per week en per maand; volledige tradelijst met filter en CSV-export.
- Crypto Ed (X): tweets ophalen via de X API of importeren, NL/EN-parser met correcties,
  analyse (juist % na 1u/4u/24u), als bron in de backtest en als markers in de grafiek.

## 1.4.0
- Interactieve grafiek met TradingView Lightweight Charts (Apache 2.0, lokaal meegeleverd):
  zoomen, verschuiven, crosshair met OHLC, volume.
- Per strategie aan/uit te zetten in de grafiek: indicatoren (EMA's, VWAP, Bollinger, NY-range),
  signalen, virtuele exits en virtuele posities (entry/SL/TP-lijnen). Echte trades apart.

## 1.3.0
- Meerdere strategieën tegelijk: per strategie modus uit / signaal / handelen.
- Elke ingeschakelde strategie houdt een virtuele positie bij; resultaattabel toont virtueel én echt.
- Max. één echte positie tegelijk (Deribit: één nettopositie per instrument); eerste signaal wint.
- Signalenlijst met wat er met elk signaal gebeurde.
- Live monitor elke 15 s: stops/targets binnen de candle, tijdstop, signalen "in vorming".
- Meldingen via Telegram en/of ntfy.

## 1.2.0
- Duidelijke status: groene balk "Bot draait" met strategie, laatste controle + resultaat en
  aftelling tot de volgende candle-close. Start/Pauze-knoppen tonen hun toestand, melding bij klikken.
- Na Start gebeurt meteen een eerste controle (instappen enkel als de laatste candle < 90 s geleden sloot).
- Resultaat per strategie (trades, winrate, PnL $, PnL %) sinds de laatste PnL-reset.
- Testnet/live: exits via SL/TP op Deribit worden nu herkend en met PnL in het journaal gezet.
- Testnet/live: PnL wordt in BTC gemeten en omgerekend, zodat een stijgende BTC-koers niet als
  winst van de bot telt. (De PnL-basis wordt hiervoor eenmalig opnieuw gezet.)
- Papieren positie blijft bewaard na herstart.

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
