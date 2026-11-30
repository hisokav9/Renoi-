#!/bin/sh
# Script d'initialisation de l'image postgres officielle (/docker-entrypoint-initdb.d).
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v db="${MZ_DB_NAME:-mikrozone}" \
  -v migrator_password="${MZ_DB_MIGRATOR_PASSWORD:?}" \
  -v app_password="${MZ_DB_APP_PASSWORD:?}" \
  -v system_password="${MZ_DB_SYSTEM_PASSWORD:?}" \
  -f /docker-entrypoint-initdb.d/roles.sql.inc
