#!/usr/bin/env bash
set -euo pipefail

# Optional external helper to expose a MediaServe root over Tailscale Serve
# (and optionally register a http://go/<slug> golink).
# MediaServe itself is completely network/proxy-agnostic and only binds to 127.0.0.1.
#
# Usage:
#   ./contrib/tailscale-expose.sh <slug> [--port 8770] [--path /<slug>] [--golink <name>]
#   ./contrib/tailscale-expose.sh --off <slug> [--path /<slug>]

TS_BIN="/Applications/Tailscale.app/Contents/MacOS/Tailscale"
if [[ ! -x "$TS_BIN" ]]; then
  TS_BIN="$(command -v tailscale || true)"
fi
if [[ -z "$TS_BIN" ]]; then
  echo "Error: Tailscale CLI not found." >&2
  exit 1
fi

OFF=0
if [[ "${1:-}" == "--off" ]]; then
  OFF=1
  shift
fi

SLUG="${1:-}"
if [[ -z "$SLUG" ]]; then
  echo "Usage: $0 [--off] <slug> [--port 8770] [--path /<slug>] [--golink <name>]" >&2
  exit 1
fi
shift

PORT="8770"
TS_PATH="/$SLUG"
GOLINK=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --path) TS_PATH="$2"; shift 2 ;;
    --golink) GOLINK="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

if [[ "$OFF" -eq 1 ]]; then
  "$TS_BIN" serve "--set-path=$TS_PATH" off
  echo "Removed Tailscale Serve mapping for $TS_PATH"
  exit 0
fi

TARGET="http://127.0.0.1:${PORT}/${SLUG}"
"$TS_BIN" serve --bg "--set-path=$TS_PATH" "$TARGET"
echo "Mapped $TS_PATH -> $TARGET"

if [[ -n "$GOLINK" ]]; then
  DNS="$("$TS_BIN" status --json | /usr/bin/python3 -c 'import sys,json; print((json.load(sys.stdin).get("Self") or {}).get("DNSName","").rstrip("."))')"
  if [[ -n "$DNS" ]]; then
    URL="https://${DNS}${TS_PATH%/}/"
    TAILNET="${DNS#*.}"
    curl --noproxy '*' -fsS -X POST -H "Sec-Golink: 1" \
      --data-urlencode "short=$GOLINK" \
      --data-urlencode "long=$URL" \
      "https://go.${TAILNET}/" >/dev/null
    echo "Registered http://go/${GOLINK} -> ${URL}"
  else
    echo "Warning: could not detect Tailscale DNS name for golink." >&2
  fi
fi
