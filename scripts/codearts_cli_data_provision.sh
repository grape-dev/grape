#!/usr/bin/env bash

CODEARTS_PER_TASK_DATA_ENV="CODEARTS_PER_TASK_DATA"

_codearts_provision_log() {
  echo "[codearts-provision] $*"
}

_codearts_wrapper_path() {
  if [ -n "${CODEARTS_WRAPPER:-}" ]; then
    printf '%s\n' "$CODEARTS_WRAPPER"
  else
    printf '%s\n' "$HOME/.codeartsdoer/installers/codearts"
  fi
}

_codearts_default_cli_data() {
  if [ -n "${CODEARTS_DEFAULT_CLI_DATA:-}" ]; then
    printf '%s\n' "$CODEARTS_DEFAULT_CLI_DATA"
  else
    printf '%s\n' "$HOME/.codeartsdoer/cli-data"
  fi
}

_codearts_per_task_enabled() {
  case "${CODEARTS_PER_TASK_DATA:-1}" in
    0|false|FALSE|off|OFF|no|NO) return 1 ;;
    *) return 0 ;;
  esac
}

_codearts_default_cli_data_literal() {
  if [ -n "${CODEARTS_DEFAULT_CLI_DATA:-}" ]; then
    printf '%s\n' "$CODEARTS_DEFAULT_CLI_DATA"
  else
    printf '%s\n' '$HOME/.codeartsdoer/cli-data'
  fi
}

_codearts_wrapper_state() {
  local _cws_path="$1"
  local _cws_state="no-line"
  local _cws_line=""
  local _cws_value=""
  if [ ! -f "$_cws_path" ]; then
    echo "missing"
    return 0
  fi
  while IFS= read -r _cws_line || [ -n "$_cws_line" ]; do
    if [[ "$_cws_line" =~ ^[[:space:]]*(export[[:space:]]+)?KERNEL_DATA_DIR=(.*)$ ]]; then
      _cws_value="${BASH_REMATCH[2]}"
      if [[ "$_cws_value" == *'${KERNEL_DATA_DIR:-'* ]]; then
        [ "$_cws_state" = "unconditional" ] || _cws_state="default"
      else
        _cws_state="unconditional"
      fi
    fi
  done < "$_cws_path"
  echo "$_cws_state"
}

provision_codearts_cli_data_default() {
  local _pcpd_wrapper _pcpd_default_dir _pcpd_literal _pcpd_state _pcpd_tmp _pcpd_changed _pcpd_line _pcpd_after
  _pcpd_wrapper="$(_codearts_wrapper_path)"
  _pcpd_default_dir="$(_codearts_default_cli_data)"
  _pcpd_literal="$(_codearts_default_cli_data_literal)"
  if ! _codearts_per_task_enabled; then
    _codearts_provision_log "skip: ${CODEARTS_PER_TASK_DATA_ENV}=${CODEARTS_PER_TASK_DATA:-} (rollback switch on, host cli-data unchanged)"
    return 0
  fi
  _pcpd_state="$(_codearts_wrapper_state "$_pcpd_wrapper")"
  case "$_pcpd_state" in
    missing)
      _codearts_provision_log "skip: codearts installer wrapper not found ($_pcpd_wrapper); engine not installed on this node"
      return 0
      ;;
    no-line)
      _codearts_provision_log "skip: wrapper has no KERNEL_DATA_DIR assignment ($_pcpd_wrapper)"
      return 0
      ;;
    default)
      _codearts_provision_log "ok: wrapper already uses default-value semantics (KERNEL_DATA_DIR=${_pcpd_default_dir:-<env>})"
      return 0
      ;;
  esac

  _pcpd_tmp="$(mktemp "$(dirname "$_pcpd_wrapper")/.codearts-wrapper.XXXXXX")" || {
    _codearts_provision_log "error: cannot create temp file for wrapper rewrite"
    return 1
  }
  _pcpd_changed=0
  while IFS= read -r _pcpd_line || [ -n "$_pcpd_line" ]; do
    if [[ "$_pcpd_line" =~ ^([[:space:]]*(export[[:space:]]+)?)KERNEL_DATA_DIR=(.*)$ ]]; then
      _pcpd_prefix="${BASH_REMATCH[1]}"
      _pcpd_rhs="${BASH_REMATCH[3]}"
      if [[ "$_pcpd_rhs" == *'${KERNEL_DATA_DIR:-'* ]]; then
        printf '%s\n' "$_pcpd_line" >> "$_pcpd_tmp"
      else
        _pcpd_val=""
        _pcpd_tail=""
        if [[ "$_pcpd_rhs" =~ ^\"([^\"]*)\"([[:space:]]+\#.*)?$ ]]; then
          _pcpd_val="${BASH_REMATCH[1]}"
          _pcpd_tail="${BASH_REMATCH[2]}"
        elif [[ "$_pcpd_rhs" =~ ^\'([^\']*)\'([[:space:]]+\#.*)?$ ]]; then
          _pcpd_val="${BASH_REMATCH[1]}"
          _pcpd_tail="${BASH_REMATCH[2]}"
        elif [[ "$_pcpd_rhs" =~ ^([^[:space:]]*)([[:space:]]+\#.*)?$ ]]; then
          _pcpd_val="${BASH_REMATCH[1]}"
          _pcpd_tail="${BASH_REMATCH[2]}"
        fi
        if [ -z "$_pcpd_val" ] || [[ "$_pcpd_val" == *'"'* || "$_pcpd_val" == *"'"* ]]; then
          _codearts_provision_log "warning: non-standard KERNEL_DATA_DIR value '$_pcpd_rhs' -> falling back to default '$_pcpd_literal'"
          _pcpd_val="$_pcpd_literal"
        elif [ "$_pcpd_val" != "$_pcpd_literal" ]; then
          _codearts_provision_log "note: preserving wrapper's own default '$_pcpd_val' (differs from standard '$_pcpd_literal')"
        fi
        printf '%sKERNEL_DATA_DIR="${KERNEL_DATA_DIR:-%s}"%s\n' \
          "$_pcpd_prefix" "$_pcpd_val" "$_pcpd_tail" >> "$_pcpd_tmp"
        _pcpd_changed=1
      fi
    else
      printf '%s\n' "$_pcpd_line" >> "$_pcpd_tmp"
    fi
  done < "$_pcpd_wrapper"

  if [ "$_pcpd_changed" -eq 0 ]; then
    rm -f "$_pcpd_tmp"
    _codearts_provision_log "ok: no unconditional KERNEL_DATA_DIR line to rewrite ($_pcpd_wrapper)"
    return 0
  fi
  if [ ! -f "${_pcpd_wrapper}.pre-5370.bak" ]; then
    cp -p "$_pcpd_wrapper" "${_pcpd_wrapper}.pre-5370.bak" 2>/dev/null || true
  fi
  if ! { chmod --reference="$_pcpd_wrapper" "$_pcpd_tmp" 2>/dev/null || chmod 755 "$_pcpd_tmp"; } \
     || ! mv -f "$_pcpd_tmp" "$_pcpd_wrapper" 2>/dev/null; then
    rm -f "$_pcpd_tmp"
    _codearts_provision_log "error: failed to replace wrapper atomically ($_pcpd_wrapper); check file ownership/permissions"
    return 1
  fi
  _pcpd_tmp=""

  _pcpd_after="$(_codearts_wrapper_state "$_pcpd_wrapper")"
  if [ "$_pcpd_after" = "default" ]; then
    _codearts_provision_log "patched: wrapper KERNEL_DATA_DIR now defaults to $_pcpd_default_dir when unset (injected value wins)"
    return 0
  fi
  if [ -f "${_pcpd_wrapper}.pre-5370.bak" ]; then
    if cp -p "${_pcpd_wrapper}.pre-5370.bak" "$_pcpd_wrapper" 2>/dev/null; then
      _codearts_provision_log "error: wrapper rewrite self-check failed (state=$_pcpd_after, $_pcpd_wrapper); restored pre-5370 backup"
      return 1
    fi
  fi
  _codearts_provision_log "error: wrapper rewrite self-check failed (state=$_pcpd_after, $_pcpd_wrapper)"
  return 1
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -u
  provision_codearts_cli_data_default
  exit $?
fi
