#!/usr/bin/env bash
# PostgreSQL 16 et Redis jetables pour les tests d'intégration, sans Docker.
#   scripts/test-services.sh start   → démarre, crée rôles et base, écrit .test-services.env
#   source .test-services.env && uv run pytest
#   scripts/test-services.sh resume  → relance après un redémarrage de la machine
#   scripts/test-services.sh stop    → arrête et supprime tout
# Prérequis : binaires PostgreSQL 16 (initdb, pg_ctl, psql) et redis-server.
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$HERE/.test-services.env"
PGBIN="${PGBIN:-$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1)}"
PG_PORT="${MZ_TEST_PG_PORT:-54330}"
REDIS_PORT="${MZ_TEST_REDIS_PORT:-63790}"

as_pg() {  # PostgreSQL refuse de démarrer en root.
  if [ "$(id -u)" = 0 ]; then runuser -u postgres -- "$@"; else "$@"; fi
}

start() {
  if [ -f "$ENV_FILE" ]; then echo "Déjà démarré ($ENV_FILE)."; exit 0; fi
  local work
  if [ "$(id -u)" = 0 ]; then
    work="$(as_pg mktemp -d -p "$(getent passwd postgres | cut -d: -f6)")"
  else
    work="$(mktemp -d)"
  fi
  as_pg "$PGBIN/initdb" -D "$work/data" -U postgres -A trust --locale=C.UTF-8 >/dev/null
  as_pg "$PGBIN/pg_ctl" -D "$work/data" -l "$work/postgres.log" -w \
    -o "-p $PG_PORT -k $work -c listen_addresses=127.0.0.1" start >/dev/null
  psql -h 127.0.0.1 -p "$PG_PORT" -U postgres -X -q -v ON_ERROR_STOP=1 -d postgres \
    -v db=mikrozone_test -v migrator_password=mz_migrator -v app_password=mz_app \
    -v system_password=mz_system -f "$HERE/deploy/postgres/roles.sql"
  redis-server --port "$REDIS_PORT" --bind 127.0.0.1 --save '' --appendonly no \
    --daemonize yes --pidfile "$work/redis.pid" --logfile "$work/redis.log"
  local base="postgresql+asyncpg://%s:%s@127.0.0.1:$PG_PORT/mikrozone_test"
  cat >"$ENV_FILE" <<EOV
export MZ_TEST_WORKDIR=$work
export MZ_TEST_DATABASE_URL=$(printf "$base" mz_app mz_app)
export MZ_TEST_SYSTEM_URL=$(printf "$base" mz_system mz_system)
export MZ_TEST_MIGRATOR_URL=$(printf "$base" mz_migrator mz_migrator)
export MZ_TEST_ADMIN_URL=postgresql+asyncpg://postgres@127.0.0.1:$PG_PORT/postgres
export MZ_TEST_REDIS_URL=redis://127.0.0.1:$REDIS_PORT/0
EOV
  echo "PostgreSQL :$PG_PORT et Redis :$REDIS_PORT démarrés. Variables : source $ENV_FILE"
}

resume() {  # après un redémarrage de la machine : relance sur les données existantes
  if [ ! -f "$ENV_FILE" ]; then echo "Rien à reprendre : utilisez start."; exit 1; fi
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  as_pg "$PGBIN/pg_ctl" -D "$MZ_TEST_WORKDIR/data" -l "$MZ_TEST_WORKDIR/postgres.log" -w \
    -o "-p $PG_PORT -k $MZ_TEST_WORKDIR -c listen_addresses=127.0.0.1" start >/dev/null
  redis-server --port "$REDIS_PORT" --bind 127.0.0.1 --save '' --appendonly no \
    --daemonize yes --pidfile "$MZ_TEST_WORKDIR/redis.pid" --logfile "$MZ_TEST_WORKDIR/redis.log"
  echo "Repris : PostgreSQL :$PG_PORT et Redis :$REDIS_PORT."
}

stop() {
  if [ ! -f "$ENV_FILE" ]; then echo "Rien à arrêter."; exit 0; fi
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  as_pg "$PGBIN/pg_ctl" -D "$MZ_TEST_WORKDIR/data" -m fast stop >/dev/null || true
  if [ -f "$MZ_TEST_WORKDIR/redis.pid" ]; then kill "$(cat "$MZ_TEST_WORKDIR/redis.pid")" || true; fi
  rm -rf "$MZ_TEST_WORKDIR" "$ENV_FILE"
  echo "Arrêté."
}

case "${1:-}" in
  start) start ;;
  resume) resume ;;
  stop) stop ;;
  *) echo "Usage : $0 start|resume|stop" >&2; exit 2 ;;
esac
