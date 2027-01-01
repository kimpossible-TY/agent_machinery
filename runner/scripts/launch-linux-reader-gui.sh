#!/usr/bin/env bash
# Launch an isolated Linux browser reader session (Xvfb + Google Chrome) for CUA / GUI tests.
set -euo pipefail

URL="${1:-http://127.0.0.1:4173/}"
case "$URL" in http://*|https://*) ;; *) echo "Expected an HTTP(S) URL" >&2; exit 2 ;; esac
DISPLAY_NUM="${OMB_XVFB_DISPLAY:-:99}"
[[ "$DISPLAY_NUM" =~ ^:[0-9]+$ ]] || exit 2
umask 077
PROFILE_DIR="${OMB_CHROME_PROFILE_DIR:-$(mktemp -d)}"
mkdir -p "${PROFILE_DIR}"

if ! pgrep -f "Xvfb ${DISPLAY_NUM}" >/dev/null 2>&1; then
  Xvfb "${DISPLAY_NUM}" -screen 0 1440x900x24 -nolisten tcp >"${PROFILE_DIR}/xvfb.log" 2>&1 &
  sleep 1
fi

export DISPLAY="${DISPLAY_NUM}"
exec google-chrome \
  --disable-gpu \
  --disable-dev-shm-usage \
  --user-data-dir="${PROFILE_DIR}" \
  --window-size=1440,900 \
  --no-first-run \
  --no-default-browser-check \
  "${URL}"
