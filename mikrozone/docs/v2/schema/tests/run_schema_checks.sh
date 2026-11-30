#!/usr/bin/env bash
# Vérifie le schéma cible sur une instance PostgreSQL jetable.
#   ./run_schema_checks.sh [répertoire de travail]
# Prérequis : binaires PostgreSQL 16 (initdb, pg_ctl) et psql. Aucune base existante n'est touchée.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SCHEMA="$HERE/../schema_v2.sql"
PGBIN="${PGBIN:-$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1)}"
PORT="${MZ_CHECKS_PORT:-54329}"

as_pg() {  # PostgreSQL refuse de démarrer en root : on passe alors par l'utilisateur postgres.
  if [ "$(id -u)" = 0 ]; then runuser -u postgres -- "$@"; else "$@"; fi
}
# Répertoire jetable accessible au serveur (en root : dans le répertoire de l'utilisateur postgres).
CREATED=0
if [ -n "${1:-}" ]; then WORK="$1"; mkdir -p "$WORK"; if [ "$(id -u)" = 0 ]; then chown postgres "$WORK"; fi
elif [ "$(id -u)" = 0 ]; then WORK="$(as_pg mktemp -d -p "$(getent passwd postgres | cut -d: -f6)")"; CREATED=1
else WORK="$(mktemp -d)"; CREATED=1; fi

as_pg "$PGBIN/initdb" -D "$WORK/data" -U postgres -A trust --locale=C.UTF-8 >/dev/null
as_pg "$PGBIN/pg_ctl" -D "$WORK/data" -l "$WORK/postgres.log" -w \
  -o "-p $PORT -k $WORK -c listen_addresses=''" start >/dev/null
stop() {
  as_pg "$PGBIN/pg_ctl" -D "$WORK/data" -m fast stop >/dev/null || true
  if [ "$CREATED" = 1 ]; then rm -rf "$WORK"; fi   # ne supprime que ce que le script a créé
}
trap stop EXIT

PSQL=(psql -h "$WORK" -p "$PORT" -U postgres -X -q -v ON_ERROR_STOP=1)
"${PSQL[@]}" -d postgres -c "CREATE DATABASE mz_checks"

echo "== Chargement du schéma"
"${PSQL[@]}" -d mz_checks -f "$SCHEMA"
echo "   $("${PSQL[@]}" -d mz_checks -tAc "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'") tables,"\
     "$("${PSQL[@]}" -d mz_checks -tAc "SELECT count(*) FROM pg_policies") politiques RLS"

# Les résultats des requêtes sont ignorés ; les contrôles s'affichent par messages (NOTICE).
RUN=("${PSQL[@]}" -o /dev/null)
"${RUN[@]}" -d mz_checks -f "$HERE/schema_checks.sql" 2>&1 | sed -e 's/^psql:[^ ]* NOTICE:  //'
test "${PIPESTATUS[0]}" -eq 0

echo "== Deux achats de lot simultanés sur un portefeuille de 1000 XOF (800 chacun)"
"${PSQL[@]}" -d mz_checks -v tx=a0000000-0000-0000-0000-0000000000d8 -f "$HERE/concurrent_reserve.sql" \
  >"$WORK/s1.log" 2>&1 & P1=$!
sleep 0.5
"${PSQL[@]}" -d mz_checks -v tx=a0000000-0000-0000-0000-0000000000d9 -f "$HERE/concurrent_reserve.sql" \
  >"$WORK/s2.log" 2>&1 & P2=$!
S1=0; S2=0
wait "$P1" || S1=$?
wait "$P2" || S2=$?
if [ "$S1" -eq 0 ] && [ "$S2" -ne 0 ] && grep -q "violates check constraint" "$WORK/s2.log"; then
  echo "OK   1re session validée ; 2e session bloquée puis refusée : $(grep -m1 ERROR "$WORK/s2.log")"
else
  echo "ÉCHEC double dépense (session 1 : $S1, session 2 : $S2)"; cat "$WORK/s1.log" "$WORK/s2.log"; exit 1
fi

"${RUN[@]}" -d mz_checks -f "$HERE/schema_checks_isolation.sql" 2>&1 | sed -e 's/^psql:[^ ]* NOTICE:  //'
test "${PIPESTATUS[0]}" -eq 0
