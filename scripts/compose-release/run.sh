#!/bin/sh
set -eu
cd "$(dirname "$0")"
mode=${1:?install or update required}
edition=${2:-}
case "$mode" in install|update) ;; *) echo 'Invalid operation.' >&2; exit 1;; esac
case "$edition" in ''|full|backend) ;; *) echo 'Choose full or backend.' >&2; exit 1;; esac
if ! command -v docker >/dev/null 2>&1; then
  echo 'Docker is missing. Install Docker Desktop or Docker Engine with Compose, then retry.' >&2; exit 1
fi
echo "Checking files and Docker..."
checksums() {
  if [ "$mode" = update ]; then grep -v '  postgres.dump$' SHA256SUMS
  else cat SHA256SUMS; fi
}
if command -v sha256sum >/dev/null 2>&1; then checksums | sha256sum -c -
else checksums | shasum -a 256 -c -; fi
unset COMPOSE_PROFILES
compose() { docker compose --project-name smaug-compose -f compose.yaml "$@"; }
if ! docker info >/dev/null 2>&1; then
  echo 'Docker is not running or inaccessible. Start Docker and retry.' >&2; exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo 'Docker Compose is missing. Install the Compose plugin and retry.' >&2; exit 1
fi
echo "Checking images and installation..."
image=$(compose config --images prepare)
status_run() { docker run --rm -e SMAUG_RUNTIME_CONTEXT=installation --mount type=volume,src=smaug-compose_installation,dst=/data/installation --mount "type=bind,src=$PWD,dst=/input,readonly" "$image" smaug installation-status "$@"; }
existing=$(docker volume ls -q --filter 'name=^smaug-compose_')
if [ -z "$existing" ]; then
  if [ "$mode" = update ]; then echo 'No installation found. Run install first.' >&2; exit 1; fi
  docker volume create --label com.docker.compose.project=smaug-compose --label com.docker.compose.volume=installation smaug-compose_installation >/dev/null
  set -- --reserve
  if [ -n "$edition" ]; then set -- "$@" --edition "$edition"; fi
  status=$(status_run "$@")
elif [ "$existing" = smaug-compose_installation ]; then
  owner=$(docker volume inspect --format '{{ index .Labels "com.docker.compose.project" }}:{{ index .Labels "com.docker.compose.volume" }}' smaug-compose_installation)
  if [ "$owner" != smaug-compose:installation ]; then
    echo 'Unrecognized installation volume. Preserve it and resolve ownership before retrying.' >&2; exit 1
  fi
  set -- --reserve
  if [ -n "$edition" ]; then set -- "$@" --edition "$edition"; fi
  status=$(status_run "$@") || {
    echo 'Could not inspect installation state. Preserve the volume and check the error above.' >&2; exit 1;
  }
  if [ "$status" != reserved ]; then
    echo 'Installation databases are missing. Preserve the volume and restore the missing data before retrying.' >&2; exit 1
  fi
else
  if ! docker volume inspect smaug-compose_installation >/dev/null 2>&1; then
    echo 'Unrecognized installation volumes. Preserve them and resolve ownership before retrying.' >&2; exit 1
  fi
  set --
  if [ -n "$edition" ]; then set -- "$@" --edition "$edition"; fi
  status=$(status_run "$@") || {
    echo 'Could not inspect installation state. Check the error above; if another installation is running, wait and retry. Preserve the volumes.' >&2; exit 1;
  }
fi
case "$status" in full|backend|runtime) ;; reserved|pending)
  if [ "$mode" = update ]; then echo 'Installation is incomplete. Run install to resume.' >&2; exit 1; fi;;
  *) echo 'Unrecognized installation state.' >&2; exit 1;;
esac
if [ "$status" != reserved ]; then
  if ! docker volume inspect smaug-compose_mongo-data smaug-compose_postgres-data >/dev/null 2>&1; then
    echo 'Installation databases are missing. Preserve the volumes and restore the missing data before retrying.' >&2; exit 1
  fi
fi
runtime_action() {
  case "$1" in active|candidate|trial) ;; *) return 1;; esac
  case "$3" in full|backend) ;; *) return 1;; esac
  file=".smaug/$1.yaml"
  action=$2
  if [ "$3" = full ]; then set -- api frontend; else set -- api; fi
  case "$action" in
    validate)
      runtime_compose config --quiet &&
      runtime_compose pull --policy missing mongo postgres "$@" ;;
    databases) runtime_compose up -d --wait mongo postgres ;;
    stop) runtime_compose stop "$@" ;;
    start) runtime_compose up -d --wait "$@" ;;
    migrate) runtime_compose run --rm --no-deps -T migrate ;;
    check) runtime_compose run --rm --no-deps -T --entrypoint python prepare -m smaug.entrypoints.runtime_upgrade check ;;
    probe)
      runtime_compose run --rm --no-deps -T cli check-installation &&
      runtime_compose exec -T api python -m smaug.entrypoints.runtime_upgrade probe ;;
    *) return 1 ;;
  esac
}
runtime_compose() { docker compose --project-name smaug-compose -f "$file" --profile full "$@"; }
run_runtime() {
  docker volume inspect smaug-compose_sources smaug-compose_cache >/dev/null
  scratch=$(mktemp -d)
  trap 'rm -f "$scratch/reply"; rmdir "$scratch"' EXIT
  mkfifo "$scratch/reply"
  compose run --rm --no-deps -T --entrypoint python prepare -m smaug.entrypoints.runtime_upgrade "$mode" "$edition" <"$scratch/reply" |
  (
    exec 3>"$scratch/reply"
    while read -r name step selected; do
      if [ "$name" = done ]; then exit 0; fi
      if runtime_action "$name" "$step" "$selected" </dev/null; then
        echo ok >&3
      else
        echo failed >&3
      fi
    done
    echo 'Upgrade interrupted. Preserve the volumes and rerun update.' >&2
    exit 1
  )
  echo 'Smaug is ready.'
}
if [ "$mode" = update ] || [ "$status" = runtime ]; then
  run_runtime
  exit 0
fi
echo "Starting MongoDB and PostgreSQL..."
if ! compose up -d --wait mongo postgres; then
  echo 'Could not start the databases. Check Docker and retry; existing data was preserved.' >&2; exit 1
fi
set --
if [ -n "$edition" ]; then set -- "$@" --edition "$edition"; fi
echo "Preparing and validating saved data..."
edition=$(compose run --rm --no-deps -T prepare "$@") || {
  echo 'Preparation failed. Check the error above and run install again to resume; do not delete existing volumes.' >&2; exit 1;
}
case "$edition" in full|backend) ;; *) echo 'Invalid edition returned by preparation.' >&2; exit 1;; esac
echo "Starting Smaug and waiting for the API..."
if [ "$edition" = full ]; then
  if ! compose --profile full up -d --wait api frontend; then
    echo 'Could not start Smaug. Check Docker and free the configured API and web ports (8000 and 3000 by default), then retry.' >&2; exit 1
  fi
else
  if ! compose up -d --wait api; then
    echo 'Could not start Smaug. Check Docker and free the configured API port (8000 by default), then retry.' >&2; exit 1
  fi
fi
compose run --rm --no-deps -T cli check-installation
if [ "$edition" = full ]; then
  url="http://localhost:${WEB_PORT:-3000}"
  echo "Smaug is ready at $url"
  if [ "$(uname -s)" = Darwin ]; then open "$url" || true
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$url" >/dev/null 2>&1 || true; fi
else
  echo "Smaug API is ready at http://localhost:${API_PORT:-8000}"
fi
echo "Follow updates with docker compose --project-name smaug-compose -f compose.yaml run --rm --no-deps cli refresh-status --watch"
