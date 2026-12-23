#!/usr/bin/env bash
# Dedicated disposable cluster for the (separate, unmerged) video-demo test suite.
# Disposable video test settings:
#   data directory ~/.local/share/chaosagent-stage1-s0verify/data, setup role chaosagent_stage1,
#   loopback-only trust auth (development only), dedicated chaosagent_video_*_test database.
#
# Safety contract (R1/F06): never deletes anything (remove manually); fixed location and port,
# no environment overrides; acts only on a directory carrying this script's marker; refuses
# symlinked roots and leaves other clusters untouched. No sudo, no package installation.
# Usage: start|identity|stop
set -euo pipefail

MARKER_NAME=".chaosagent-disposable-cluster"
PORT=55434
ADMIN=chaosagent_stage1
DB=chaosagent_video_stage0_test

refuse() {
  echo "refusing: $*" >&2
  exit 3
}

case "${HOME:-}" in
  /*) ;;
  *) refuse "HOME must be an absolute path" ;;
esac
[ "$HOME" != "/" ] || refuse "HOME must not be /"
ROOT="$HOME/.local/share/chaosagent-stage1-s0verify"
DATA="$ROOT/data"
MARKER="$ROOT/$MARKER_NAME"

safety_checks() {
  local creating="$1"
  [ ! -L "$DATA" ] || refuse "$DATA is a symlink"
  [ ! -L "$ROOT" ] || refuse "$ROOT is a symlink"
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

case "${1:-}" in
  start)
    safety_checks yes
    bin="$(pg_bin)"
    if [ ! -e "$ROOT" ]; then
      mkdir -p -m 700 "$(dirname "$ROOT")"
      mkdir -m 700 "$ROOT"
      printf 'created-by=%s\n' "docs/engineering/stage0/wsl-video-verify-postgres.sh" > "$MARKER"
    fi
    if [ ! -s "$DATA/PG_VERSION" ]; then
      [ ! -e "$DATA" ] || [ -z "$(ls -A "$DATA")" ] || refuse "$DATA is not empty and not a cluster"
      "$bin/initdb" -D "$DATA" -U "$ADMIN" --auth-local=trust --auth-host=trust -E UTF8 --locale=C.UTF-8 >/dev/null
    fi
    "$bin/pg_ctl" -D "$DATA" status >/dev/null 2>&1 ||
      "$bin/pg_ctl" -D "$DATA" -l "$ROOT/server.log" -w start \
        -o "-c listen_addresses=127.0.0.1 -c port=$PORT -c unix_socket_directories=$ROOT -c fsync=off"
    "$bin/psql" -h 127.0.0.1 -p "$PORT" -U "$ADMIN" -d postgres -tAc \
      "SELECT 1 FROM pg_database WHERE datname='$DB'" | grep -q 1 ||
      "$bin/createdb" -h 127.0.0.1 -p "$PORT" -U "$ADMIN" "$DB"
    ;;
  identity)
    safety_checks no
    bin="$(pg_bin)"
    # Independently read the system identifier from pg_control, then confirm it through SQL.
    control_id="$("$bin/pg_controldata" "$DATA" | awk -F: '/Database system identifier/ {gsub(/ /,"",$2); print $2}')"
    sql_id="$("$bin/psql" -h 127.0.0.1 -p "$PORT" -U "$ADMIN" -d "$DB" -tAc \
      "SELECT system_identifier::text FROM pg_control_system()")"
    sql_dir="$("$bin/psql" -h 127.0.0.1 -p "$PORT" -U "$ADMIN" -d "$DB" -tAc "SHOW data_directory")"
    [ "$control_id" = "$sql_id" ] && [ "$sql_dir" = "$DATA" ] || refuse "identity mismatch"
    printf '{"database":"%s","user":"%s","server":"127.0.0.1","port":%d,"data_directory":"%s","system_identifier":"%s"}\n' \
      "$DB" "$ADMIN" "$PORT" "$DATA" "$control_id"
    ;;
  stop)
    safety_checks no
    "$(pg_bin)/pg_ctl" -D "$DATA" -m fast stop
    ;;
  *)
    echo "usage: $0 start|identity|stop   (no destructive subcommands; remove manually)" >&2
    exit 2
    ;;
esac
