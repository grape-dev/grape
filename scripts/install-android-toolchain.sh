#!/usr/bin/env bash
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${ANDROID_TOOLCHAIN_PREFIX:-/opt}"
ARCH="auto"
FORCE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --src)    SRC="$2"; shift 2 ;;
    --prefix) PREFIX="$2"; shift 2 ;;
    --arch)   ARCH="$2"; shift 2 ;;
    --force)  FORCE=1; shift ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

PREFIX="${PREFIX%/}"
GRADLE_VERSION="${GRADLE_VERSION:-8.13}"
ANDROID_COMPILE_SDK="${ANDROID_COMPILE_SDK:-35}"
ANDROID_BUILD_TOOLS="${ANDROID_BUILD_TOOLS:-35.0.0}"
HTTP_TIMEOUT="${HTTP_TIMEOUT:-120}"
HTTP_RETRY="${HTTP_RETRY:-3}"
GRADLE_USER_HOME="${GRADLE_USER_HOME:-$PREFIX/gradle-user-home}"
ANDROID_HOME="${ANDROID_HOME:-$PREFIX/android-sdk}"
ANDROID_SDK_ROOT="$ANDROID_HOME"
BIN_DIR="$PREFIX/bin"
GRADLE_DIST_URL="${GRADLE_DIST_URL:-https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-all.zip}"
ANDROID_CMDLINE_TOOLS_URL="${ANDROID_CMDLINE_TOOLS_URL:-https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip}"
FAILURE_MARKER="$ANDROID_HOME/.install-failed"

_current_component="android_sdk"
_current_expected="android-${ANDROID_COMPILE_SDK}"
_current_hint="installation failed"

write_marker() {
  local comp="${1:-$_current_component}" expect="${2:-$_current_expected}" hint="${3:-$_current_hint}"
  mkdir -p "$ANDROID_HOME" 2>/dev/null || true
  printf 'component=%s\nexpected=%s\nhint=%s\n' "$comp" "$expect" "$hint" \
    > "$FAILURE_MARKER" 2>/dev/null || true
}

warn_fail() {
  local comp="$1" expect="$2" hint="$3"
  echo "warning: android toolchain install failed ($comp $expect): $hint" >&2
  write_marker "$comp" "$expect" "$hint"
  exit 1
}

on_err() {
  local rc=$?
  echo "warning: android toolchain install failed unexpectedly (rc=$rc)" >&2
  write_marker "$_current_component" "$_current_expected" "$_current_hint"
  exit "$rc"
}
trap on_err ERR

log() { echo "[android-toolchain] $*"; }

case "$ARCH" in
  auto)
    case "$(uname -m)" in
      x86_64|amd64) ARCH="linux-x64" ;;
      aarch64|arm64) ARCH="linux-arm64" ;;
      *) warn_fail android_sdk "$_current_expected" "unsupported architecture: $(uname -m)" ;;
    esac
    ;;
  linux-x64|linux-arm64)
    case "$(uname -m)" in
      x86_64|amd64)    HOST_ARCH="linux-x64" ;;
      aarch64|arm64)   HOST_ARCH="linux-arm64" ;;
      *) echo "--arch $ARCH 无法校验：不支持的主机架构 $(uname -m)" >&2; exit 2 ;;
    esac
    if [ "$HOST_ARCH" != "$ARCH" ]; then
      echo "--arch $ARCH 与主机架构不一致（uname -m=$(uname -m)）" >&2; exit 2
    fi
    ;;
  *) echo "不支持的 --arch: ${ARCH}（可用 auto/linux-x64/linux-arm64）" >&2; exit 2 ;;
esac

JAVA_BIN=""
if [ -n "${JAVA_HOME:-}" ]; then
  [ -x "$JAVA_HOME/bin/java" ] && JAVA_BIN="$JAVA_HOME/bin/java"
else
  JAVA_BIN="$(command -v java 2>/dev/null || true)"
fi
if [ -z "$JAVA_BIN" ]; then
  warn_fail jdk "17" "java not found (set JAVA_HOME or install OpenJDK 17 before sdkmanager)"
fi
JAVA_MAJOR="$("$JAVA_BIN" -version 2>&1 | sed -nE 's/.*version "([0-9]+).*/\1/p' | head -1 || true)"
if [ -z "$JAVA_MAJOR" ] || [ "$JAVA_MAJOR" -lt 17 ]; then
  warn_fail jdk "17" "java at $JAVA_BIN reported major ${JAVA_MAJOR:-unknown}; OpenJDK 17+ required"
fi
JAVA_HOME_EFF="$(cd "$(dirname "$JAVA_BIN")/.." && pwd)"
log "Using Java: $JAVA_BIN (major $JAVA_MAJOR)"

find_offline_zip() {
  local p found=""
  for p in "$@"; do
    found="$(compgen -G "$p" | head -1 || true)"
    if [ -n "$found" ]; then printf '%s' "$found"; return 0; fi
  done
  return 0
}

download_file() {
  local url="$1" dest="$2"
  command -v curl >/dev/null 2>&1 || return 1
  mkdir -p "$(dirname "$dest")"
  log "Downloading $url (timeout ${HTTP_TIMEOUT}s, retry ${HTTP_RETRY})"
  if curl -fSL --connect-timeout 15 --max-time "$HTTP_TIMEOUT" \
      --retry "$HTTP_RETRY" --retry-delay 2 -o "$dest.part" "$url"; then
    mv "$dest.part" "$dest"
    return 0
  fi
  rm -f "$dest.part"
  return 1
}

extract_zip() {
  local zip="$1" dest="$2"
  mkdir -p "$dest"
  if command -v unzip >/dev/null 2>&1; then
    unzip -q -o "$zip" -d "$dest"
  elif command -v python3 >/dev/null 2>&1; then
    python3 -m zipfile -e "$zip" "$dest"
  else
    return 1
  fi
}

gradle_url_hash() {
  local url="$1"
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$url" <<'PY'
import hashlib, sys
n = int.from_bytes(hashlib.md5(sys.argv[1].encode()).digest(), "big")
digits = "0123456789abcdefghijklmnopqrstuvwxyz"
out = ""
while n:
    n, r = divmod(n, 36)
    out = digits[r] + out
print(out or "0")
PY
  else
    return 1
  fi
}

GRADLE_BIN="$(ls "$GRADLE_USER_HOME"/wrapper/dists/gradle-"${GRADLE_VERSION}"-*/*/gradle-"${GRADLE_VERSION}"/bin/gradle 2>/dev/null | head -1 || true)"
GRADLE_HASH_DIR=""
if [ -n "$GRADLE_BIN" ]; then
  GRADLE_HASH_DIR="$(dirname "$(dirname "$(dirname "$GRADLE_BIN")")")"
fi
if [ -n "$GRADLE_BIN" ] && [ -x "$GRADLE_BIN" ] \
   && ls "$GRADLE_HASH_DIR"/*.ok >/dev/null 2>&1 && [ "$FORCE" != "1" ]; then
  log "Gradle ${GRADLE_VERSION} 已安装（${GRADLE_BIN}），跳过"
else
  _current_component="gradle"
  _current_expected="$GRADLE_VERSION"
  _current_hint="gradle distribution installation failed"

  ZIP_SRC="$(find_offline_zip "$SRC/gradle-${GRADLE_VERSION}-all.zip" "$SRC/gradle-${GRADLE_VERSION}-bin.zip")"
  TMP_ZIP=""
  if [ -n "$ZIP_SRC" ] && [ -f "$ZIP_SRC" ]; then
    log "Using offline Gradle archive: $ZIP_SRC"
    ZIP_NAME="$(basename "$ZIP_SRC")"
    WORK_ZIP="$ZIP_SRC"
  else
    ZIP_NAME="$(basename "$GRADLE_DIST_URL")"
    TMP_ZIP="$GRADLE_USER_HOME/.download-gradle-$$.zip"
    if ! download_file "$GRADLE_DIST_URL" "$TMP_ZIP"; then
      warn_fail gradle "$GRADLE_VERSION" "cannot obtain $GRADLE_DIST_URL (place archive under --src or set GRADLE_DIST_URL)"
    fi
    WORK_ZIP="$TMP_ZIP"
  fi

  DIST_URL="$GRADLE_DIST_URL"
  if [ "$(basename "$DIST_URL")" != "$ZIP_NAME" ]; then
    _dist_dir="$(dirname "$DIST_URL")"
    case "$_dist_dir" in
      ""|".")
        warn_fail gradle "$GRADLE_VERSION" \
          "offline archive $ZIP_NAME does not match GRADLE_DIST_URL ($GRADLE_DIST_URL); set GRADLE_DIST_URL to the URL the wrapper expects for that archive" ;;
    esac
    DIST_URL="$_dist_dir/$ZIP_NAME"
  fi
  HASH="$(gradle_url_hash "$DIST_URL" || true)"
  if [ -z "$HASH" ]; then
    warn_fail gradle "$GRADLE_VERSION" "cannot compute distribution hash for $DIST_URL (python3 missing)"
  fi
  DIST_BASE="${ZIP_NAME%.zip}"
  HASH_DIR="$GRADLE_USER_HOME/wrapper/dists/$DIST_BASE/$HASH"
  mkdir -p "$HASH_DIR"
  cp -f "$WORK_ZIP" "$HASH_DIR/$ZIP_NAME"
  if ! extract_zip "$HASH_DIR/$ZIP_NAME" "$HASH_DIR"; then
    warn_fail gradle "$GRADLE_VERSION" "failed to extract $ZIP_NAME (unzip/python zipfile unavailable or corrupt archive)"
  fi
  if [ ! -x "$HASH_DIR/gradle-${GRADLE_VERSION}/bin/gradle" ]; then
    warn_fail gradle "$GRADLE_VERSION" "extracted archive does not contain gradle-${GRADLE_VERSION}/bin/gradle"
  fi
  : > "$HASH_DIR/$ZIP_NAME.ok"
  if [ -n "$TMP_ZIP" ]; then rm -f "$TMP_ZIP"; fi
  GRADLE_BIN="$HASH_DIR/gradle-${GRADLE_VERSION}/bin/gradle"
  log "Gradle ${GRADLE_VERSION} installed at $HASH_DIR ($DIST_URL)"
fi
_current_component="android_sdk"
_current_expected="android-${ANDROID_COMPILE_SDK}"
_current_hint="android sdk installation failed"

mkdir -p "$BIN_DIR"
ln -sf "$GRADLE_BIN" "$BIN_DIR/gradle"

SDKMANAGER="$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager"
build_tools_present() {
  [ -d "$ANDROID_HOME/build-tools" ] && {
    [ -d "$ANDROID_HOME/build-tools/$ANDROID_BUILD_TOOLS" ] \
      || ls -d "$ANDROID_HOME"/build-tools/"${ANDROID_BUILD_TOOLS%%.*}".* >/dev/null 2>&1
  }
}
if [ "$FORCE" != "1" ] && [ -x "$SDKMANAGER" ] \
   && [ -d "$ANDROID_HOME/platforms/android-${ANDROID_COMPILE_SDK}" ] \
   && build_tools_present; then
  log "Android SDK ${ANDROID_COMPILE_SDK} (build-tools ${ANDROID_BUILD_TOOLS}) 已安装（${ANDROID_HOME}），跳过"
else
  if [ ! -x "$SDKMANAGER" ] || [ "$FORCE" = "1" ]; then
    CMDLINE_ZIP="$(find_offline_zip "$SRC/commandlinetools-linux-*.zip")"
    TMP_CMDLINE=""
    if [ -n "$CMDLINE_ZIP" ] && [ -f "$CMDLINE_ZIP" ]; then
      log "Using offline commandline-tools archive: $CMDLINE_ZIP"
      WORK_CMDLINE="$CMDLINE_ZIP"
    else
      TMP_CMDLINE="$ANDROID_HOME/.download-cmdline-tools-$$.zip"
      if ! download_file "$ANDROID_CMDLINE_TOOLS_URL" "$TMP_CMDLINE"; then
        warn_fail android_sdk "android-${ANDROID_COMPILE_SDK}" \
          "cannot obtain cmdline-tools from $ANDROID_CMDLINE_TOOLS_URL"
      fi
      WORK_CMDLINE="$TMP_CMDLINE"
    fi
    EXTRACT_DIR="$ANDROID_HOME/.cmdline-extract-$$"
    mkdir -p "$EXTRACT_DIR"
    if ! extract_zip "$WORK_CMDLINE" "$EXTRACT_DIR"; then
      warn_fail android_sdk "android-${ANDROID_COMPILE_SDK}" "failed to extract cmdline-tools archive"
    fi
    SRC_CMDLINE="$EXTRACT_DIR/cmdline-tools"
    if [ ! -d "$SRC_CMDLINE" ]; then
      SRC_CMDLINE="$EXTRACT_DIR"
    fi
    mkdir -p "$ANDROID_HOME/cmdline-tools/latest"
    if [ -d "$SRC_CMDLINE/bin" ]; then
      cp -a "$SRC_CMDLINE"/. "$ANDROID_HOME/cmdline-tools/latest/"
    else
      warn_fail android_sdk "android-${ANDROID_COMPILE_SDK}" "cmdline-tools archive missing bin/"
    fi
    chmod +x "$SDKMANAGER" 2>/dev/null || true
    rm -rf "$EXTRACT_DIR"
    if [ -n "$TMP_CMDLINE" ]; then rm -f "$TMP_CMDLINE"; fi
  fi
  if [ ! -x "$SDKMANAGER" ]; then
    warn_fail android_sdk "android-${ANDROID_COMPILE_SDK}" "sdkmanager missing at $SDKMANAGER"
  fi
  export ANDROID_HOME ANDROID_SDK_ROOT JAVA_HOME="$JAVA_HOME_EFF"

  if ! { { yes || true; } | "$SDKMANAGER" --sdk_root="$ANDROID_HOME" --licenses >/dev/null 2>&1; }; then
    warn_fail android_sdk "android-${ANDROID_COMPILE_SDK}" "sdkmanager --licenses failed"
  fi
  log "Android SDK licenses accepted"
  SDK_LOG="$ANDROID_HOME/.sdkmanager-install.log"
  if ! { { yes || true; } | "$SDKMANAGER" --sdk_root="$ANDROID_HOME" \
        "platforms;android-${ANDROID_COMPILE_SDK}" "build-tools;${ANDROID_BUILD_TOOLS}" >"$SDK_LOG" 2>&1; }; then
    warn_fail android_sdk "android-${ANDROID_COMPILE_SDK}" \
      "sdkmanager install failed (platforms;android-${ANDROID_COMPILE_SDK}, build-tools;${ANDROID_BUILD_TOOLS}); see $SDK_LOG"
  fi
  if [ ! -d "$ANDROID_HOME/platforms/android-${ANDROID_COMPILE_SDK}" ] || ! build_tools_present; then
    warn_fail android_sdk "android-${ANDROID_COMPILE_SDK}" \
      "sdkmanager completed but platforms/android-${ANDROID_COMPILE_SDK} or build-tools ${ANDROID_BUILD_TOOLS}.* missing"
  fi
  log "Android SDK ${ANDROID_COMPILE_SDK} installed at $ANDROID_HOME"
fi

ln -sf "$SDKMANAGER" "$BIN_DIR/sdkmanager"
rm -f "$FAILURE_MARKER" 2>/dev/null || true
trap - ERR
log "Toolchain ready: gradle=$GRADLE_BIN android_home=$ANDROID_HOME gradle_user_home=$GRADLE_USER_HOME arch=$ARCH"
