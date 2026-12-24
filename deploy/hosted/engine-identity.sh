#!/usr/bin/env bash

derive_engine_identity() {
  : "${DATA:=/app/data}"
  if [ -n "${GRAPE_HOSTNAME:-}" ]; then
    echo "[entrypoint] engine identity -> GRAPE_HOSTNAME=$GRAPE_HOSTNAME (from env)"
    return 0
  fi
  local _idf="$DATA/instance-id"
  if [ -s "$_idf" ]; then
    GRAPE_HOSTNAME="$(cat "$_idf")"
    export GRAPE_HOSTNAME
    echo "[entrypoint] engine identity -> GRAPE_HOSTNAME=$GRAPE_HOSTNAME (persisted in $_idf)"
    return 0
  fi
  if [ -n "${RAILWAY_SERVICE_NAME:-}" ]; then
    GRAPE_HOSTNAME="${RAILWAY_SERVICE_NAME}"
    export GRAPE_HOSTNAME
    echo "[entrypoint] engine identity -> GRAPE_HOSTNAME=$GRAPE_HOSTNAME (RAILWAY_SERVICE_NAME; assumes single replica)"
    return 0
  fi
  local _gen=""
  if [ -r /dev/urandom ]; then
    _gen="$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n' || true)"
  fi
  [ -n "$_gen" ] || _gen="$(date +%s)"
  if ! printf 'inst-%s\n' "$_gen" >"$_idf" 2>/dev/null; then
    echo "[entrypoint] WARN: cannot persist instance id under $DATA; generated identity will not survive redeploys (set GRAPE_HOSTNAME or mount a volume)" >&2
  fi
  GRAPE_HOSTNAME="inst-${_gen}"
  export GRAPE_HOSTNAME
  echo "[entrypoint] engine identity -> GRAPE_HOSTNAME=$GRAPE_HOSTNAME (generated)"
}
