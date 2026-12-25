#!/bin/sh
set -eu
cd "$(dirname "$0")"
mode=${1:?install or update required}
edition=${2:-full}
case "$edition" in full|backend) ;; *) echo 'Choose full or backend.' >&2; exit 1;; esac
if command -v sha256sum >/dev/null 2>&1; then sha256sum -c SHA256SUMS
else shasum -a 256 -c SHA256SUMS; fi
unset COMPOSE_PROFILES
compose() { docker compose --project-name smaug-compose -f compose.yaml "$@"; }
docker info >/dev/null
if [ "$mode" = install ]; then
  existing=$(docker volume ls -q --filter 'name=^smaug-compose_')
  if [ -n "$existing" ]; then
    echo 'Installation volumes already exist. Use update for an existing installation.' >&2; exit 1
  fi
  compose up -d --wait mongo postgres
  compose run --rm --no-deps -T restore
  compose run --rm --no-deps -T seed
elif [ "$mode" = update ]; then
  docker volume inspect smaug-compose_mongo-data smaug-compose_postgres-data >/dev/null
  compose up -d --wait mongo postgres
  compose run --rm --no-deps -T check-schema
else echo 'Invalid operation.' >&2; exit 1
fi
if [ "$edition" = full ]; then compose --profile full up -d --wait api frontend
else compose up -d --wait api; fi
echo 'Smaug is ready at http://localhost:8000 (Full: http://localhost:3000).'
