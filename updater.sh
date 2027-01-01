#!/bin/sh
# Update-helper van scalpR. Enige container met toegang tot Docker; luistert niet op het netwerk.
# Leest een versienummer uit data/update-request en zet de app op precies die release van de eigen repo.
# Alles zit in functies: git checkout vervangt dit bestand terwijl het draait.
DATA=./data

status() {  # status <bezig|klaar|fout> <versie> <tekst>
  printf '{"state":"%s","version":"%s","text":"%s","t":%s}' "$1" "$2" "$3" "$(date +%s)" > $DATA/update-status.tmp
  mv $DATA/update-status.tmp $DATA/update-status.json
  echo "$1 $2 $3"
}

set_version() {
  if grep -q '^APP_VERSION=' .env; then sed -i "s/^APP_VERSION=.*/APP_VERSION=$1/" .env
  else [ -n "$(tail -c1 .env)" ] && echo >> .env; echo "APP_VERSION=$1" >> .env; fi
}

stable() {  # 15 s na elkaar draaien zonder herstart
  n=0; last=""
  for _ in $(seq 1 45); do
    touch $DATA/updater-alive
    s=$(docker inspect -f '{{.State.Running}} {{.State.Restarting}} {{.State.StartedAt}}' scalpr 2>/dev/null)
    case "$s" in "true false "*) if [ "$s" = "$last" ]; then n=$((n + 1)); else n=0; fi ;; *) n=0 ;; esac
    last="$s"; [ $n -ge 7 ] && return 0
    sleep "${STEP:-2}"
  done
  return 1
}

update() {
  v="$1"
  echo "$v" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || { status fout "" "ongeldig versienummer"; return; }
  old=$(sed -n 's/^APP_VERSION=//p' .env | tail -1); ref=$(git rev-parse HEAD)
  status bezig "$v" "broncode ophalen"
  git fetch -q --tags --force origin && git rev-parse -q --verify "refs/tags/v$v" > /dev/null || { status fout "$v" "versie niet gevonden op GitHub"; return; }
  status bezig "$v" "image ophalen"
  pulled=1; APP_VERSION=$v docker compose pull app || pulled=0
  git checkout -q --detach "v$v" || { status fout "$v" "lokale wijzigingen in de map op de NAS, niets veranderd"; return; }
  if [ $pulled = 0 ]; then
    status bezig "$v" "image bouwen op de NAS, dit duurt enkele minuten"
    APP_VERSION=$v docker compose build app || { git checkout -q --detach "$ref"; status fout "$v" "image ophalen en bouwen mislukt, niets veranderd"; return; }
  fi
  status bezig "$v" "herstarten"
  set_version "$v"
  if docker compose up -d app && stable; then status klaar "$v" "bijgewerkt"; return; fi
  git checkout -q --detach "$ref"
  if [ -n "$old" ]; then set_version "$old"; else sed -i '/^APP_VERSION=/d' .env; fi
  docker compose up -d app
  status fout "$v" "nieuwe versie startte niet, vorige versie teruggezet"
}

main() {
  command -v git > /dev/null || apk add --no-cache git > /dev/null
  git config --global --add safe.directory '*'
  while :; do
    touch $DATA/updater-alive
    if [ -f $DATA/update-request ]; then
      want=$(head -c 20 $DATA/update-request | tr -d '[:space:]'); rm -f $DATA/update-request
      update "$want"
      [ -n "$ONCE" ] && return
      exec sh updater.sh
    fi
    sleep "${STEP:-3}"
  done
}
main
