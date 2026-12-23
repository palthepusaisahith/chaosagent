#!/usr/bin/env bash
# Disposable, user-owned PostgreSQL cluster inside WSL for ChaosAgent integration tests.
#
# Safety contract (R1/F06):
# - No destructive automation: this script never deletes anything. Remove the cluster
#   manually (see docs/engineering/stage0/STAGE0_PROGRESS_LOG.md, "Teardown").
# - Fixed location and port; no environment overrides (no root/port/binary injection).
# - It only acts on a directory it created itself, identified by a marker file; an existing
#   directory without the marker, or a symlinked root, is refused before anything runs.
# - No sudo, no package installation, no system service changes; binds to 127.0.0.1 only;
#   never touches a system cluster (it uses its own data directory and port).
# Usage (from Windows): wsl.exe -d Ubuntu-22.04 -- bash <path-to-this-file> start|stop|status
# Development-only credentials (same as deploy/compose/postgres.yml); never use for anything real.
set -euo pipefail

MARKER_NAME=".chaosagent-disposable-cluster"
PORT=55433
USER_NAME=chaosagent
PASSWORD=chaosagent
DATABASES=(chaosagent_test chaosagent_video_test)

refuse() {
  echo "refusing: $*" >&2
  exit 3
}

case "${HOME:-}" in
  /*) ;;
  *) refuse "HOME must be an absolute path" ;;
esac
[ "$HOME" != "/" ] || refuse "HOME must not be /"
ROOT="$HOME/.chaosagent-stage0-pg"
DATA="$ROOT/data"
MARKER="$ROOT/$MARKER_NAME"

safety_checks() {
  local creating="$1"
  [ ! -L "$DATA" ] || refuse "$DATA is a symlink"
  if [ -L "$ROOT" ]; then
    refuse "$ROOT is a symlink"
  fi
  if [ -e "$ROOT" ]; then
    [ -d "$ROOT" ] || refuse "$ROOT exists and is not a directory"
    [ -f "$MARKER" ] || refuse "$ROOT exists but was not created by this script (no marker)"
  elif [ "$creating" != "yes" ]; then
    refuse "no disposable cluster exists at $ROOT"
  fi
}

pg_bin() {
  local found
  found="$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1 || true)"
  [ -n "$found" ] && [ -x "$found/pg_ctl" ] || refuse "no PostgreSQL binaries under /usr/lib/postgresql"
  echo "$found"
}

case "${1:-status}" in
  start)
    safety_checks yes
    bin="$(pg_bin)"
    if [ ! -e "$ROOT" ]; then
      mkdir -m 700 "$ROOT"
      printf 'created-by=%s\n' "docs/engineering/stage0/wsl-disposable-postgres.sh" > "$MARKER"
    fi
    if [ ! -s "$DATA/PG_VERSION" ]; then
      [ ! -e "$DATA" ] || [ -z "$(ls -A "$DATA")" ] || refuse "$DATA is not empty and not a cluster"
      pwfile="$(mktemp)"
      printf '%s\n' "$PASSWORD" > "$pwfile"
      "$bin/initdb" -D "$DATA" -U "$USER_NAME" --pwfile="$pwfile" \
        --auth-local=scram-sha-256 --auth-host=scram-sha-256 -E UTF8 --locale=C.UTF-8 >/dev/null
      rm -f "$pwfile"
    fi
    if ! "$bin/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then
      "$bin/pg_ctl" -D "$DATA" -l "$ROOT/server.log" -w start \
        -o "-c listen_addresses=127.0.0.1 -c port=$PORT -c unix_socket_directories=$ROOT -c fsync=off -c max_connections=200"
    fi
    for db in "${DATABASES[@]}"; do
      PGPASSWORD="$PASSWORD" "$bin/psql" -h 127.0.0.1 -p "$PORT" -U "$USER_NAME" -d postgres -tAc \
        "SELECT 1 FROM pg_database WHERE datname='$db'" | grep -q 1 ||
        PGPASSWORD="$PASSWORD" "$bin/createdb" -h 127.0.0.1 -p "$PORT" -U "$USER_NAME" "$db"
    done
    PGPASSWORD="$PASSWORD" "$bin/psql" -h 127.0.0.1 -p "$PORT" -U "$USER_NAME" -d postgres -tAc "SELECT version()"
    ;;
  stop)
    safety_checks no
    "$(pg_bin)/pg_ctl" -D "$DATA" -m fast stop
    ;;
  status)
    safety_checks no
    "$(pg_bin)/pg_ctl" -D "$DATA" status || true
    ;;
  *)
    echo "usage: $0 start|stop|status   (no destructive subcommands; remove manually)" >&2
    exit 2
    ;;
esac
