#!/bin/sh
# Start scalpR op een eigen server (bv. een Hostinger-VPS), nadat de map van de NAS gekopieerd is.
# Gebruik:  cd /opt/scalpR && sudo sh server-start.sh
set -u
cd "$(dirname "$0")" || exit 1
stop() { echo "GESTOPT: $1"; exit 1; }
set_env() {  # set_env NAAM waarde
  grep -v "^$1=" .env > .env.tmp; [ -n "$(tail -c1 .env.tmp)" ] && echo >> .env.tmp
  printf '%s=%s\n' "$1" "$2" >> .env.tmp; cat .env.tmp > .env; rm -f .env.tmp
}

[ "$(id -u)" = 0 ] || stop "voer uit met sudo"
[ -f .env ] || stop ".env ontbreekt: kopieer eerst de volledige map van de NAS"
docker compose version > /dev/null 2>&1 || stop "Docker met compose ontbreekt. Installeer: curl -fsSL https://get.docker.com | sh"

# Deribit weigert sommige landen; dat hangt af van waar je server staat, niet van waar jij woont
code=$(curl -s -o /dev/null -m 15 -w '%{http_code}' https://www.deribit.com/api/v2/public/get_time)
[ "$code" = 200 ] || stop "Deribit is vanaf deze server niet bereikbaar (code $code). Kies een serverlocatie in de EU"

chmod 600 .env
mkdir -p data
set_env SCALPR_DIR "$(pwd)"
set_env APP_BIND 127.0.0.1          # enkel via de tunnel bereikbaar, niet rechtstreeks op het internet
if ! grep -q '^TUNNEL_TOKEN=.' .env; then
  printf 'Token van je nieuwe Cloudflare-tunnel (leeg = geen tunnel): '
  stty -echo 2> /dev/null; read -r token; stty echo 2> /dev/null; echo
  if [ -n "$token" ]; then set_env TUNNEL_TOKEN "$token"; set_env COMPOSE_PROFILES tunnel; fi
fi

mode=$(sed -n 's/^MODE=//p' .env | tail -1)
echo
echo "Modus: ${mode:-dry}. Draait scalpR nog op de NAS met dezelfde sleutels, dan krijg je DUBBELE orders."
printf 'Is scalpR op de NAS gestopt? Typ ja: '
read -r ok; [ "$ok" = ja ] || stop "stop eerst de NAS-versie (docker compose down)"

docker compose up -d || stop "starten mislukt, zie de melding hierboven"
sleep 8
docker ps --filter name=scalpr --format '{{.Names}}: {{.Status}}'
echo "IP van deze server (voor de IP-beperking van je Deribit-sleutel): $(curl -s -m 10 https://api.ipify.org)"
echo "Klaar. Open scalpR via je Cloudflare-adres."
