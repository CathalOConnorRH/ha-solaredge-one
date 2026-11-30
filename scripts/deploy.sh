#!/usr/bin/env bash
# Deploy this checkout's integration to a running Home Assistant over SSH,
# then restart HA Core so the new code loads.
#
# Requires SSH access to the HA host's /config (e.g. the "Advanced SSH &
# Web Terminal" or "Terminal & SSH" add-on with your public key added).
#
#   scripts/deploy.sh                   # copy + restart
#   scripts/deploy.sh --no-restart      # copy only
#   scripts/deploy.sh --logs            # copy + restart + follow solaredge_one logs
#
# Env overrides:
#   HA_SSH      ssh target            (default: root@hemma.nikielhard.se)
#   HA_SSH_PORT ssh port              (default: 22)
#   HA_CONFIG   HA config dir on host (default: /config)
#   HA_URL + HA_TOKEN  restart via REST API instead of the `ha` CLI
#                      (long-lived token from your HA profile page)
set -euo pipefail

HA_SSH="${HA_SSH:-root@hemma.nikielhard.se}"
HA_SSH_PORT="${HA_SSH_PORT:-22}"
HA_CONFIG="${HA_CONFIG:-/config}"
RESTART=1
LOGS=0
for arg in "$@"; do
  case "$arg" in
    --no-restart) RESTART=0 ;;
    --logs) LOGS=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/custom_components/solaredge_one"
DEST="$HA_CONFIG/custom_components/solaredge_one"
SSH=(ssh -p "$HA_SSH_PORT" -o StrictHostKeyChecking=accept-new "$HA_SSH")

echo "==> Deploying $(git -C "$ROOT" describe --always --dirty) to $HA_SSH:$DEST"
"${SSH[@]}" "mkdir -p '$DEST'"
# tar over ssh: works on HA OS add-ons that lack rsync.
COPYFILE_DISABLE=1 tar -C "$SRC" --exclude '__pycache__' -cf - . \
  | "${SSH[@]}" "rm -rf '$DEST'/* && tar -C '$DEST' -xf - && find '$DEST' -name '*.pyc' -delete"

if [[ $RESTART -eq 1 ]]; then
  if [[ -n "${HA_URL:-}" && -n "${HA_TOKEN:-}" ]]; then
    echo "==> Restarting via $HA_URL"
    curl -fsS -X POST -H "Authorization: Bearer $HA_TOKEN" \
      "$HA_URL/api/services/homeassistant/restart" >/dev/null
  else
    echo "==> Restarting HA Core (ha core restart)"
    "${SSH[@]}" "ha core restart" || {
      echo "!! 'ha core restart' failed. Set HA_URL and HA_TOKEN, or restart from the UI." >&2
      exit 1
    }
  fi
fi

if [[ $LOGS -eq 1 ]]; then
  echo "==> Following solaredge_one logs (Ctrl-C to stop)"
  "${SSH[@]}" "ha core logs --follow 2>/dev/null || tail -F '$HA_CONFIG/home-assistant.log'" \
    | grep --line-buffered -i solaredge
fi
echo "==> Done"
