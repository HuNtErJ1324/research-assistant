#!/usr/bin/env bash
# Build and (re)deploy Research Assist on this Linux machine as a systemd user service on 127.0.0.1.
#
#   deploy/install.sh              build + install/restart (reachable on this machine only: RA_AUTH=local)
#   deploy/install.sh --tailscale  also publish it to your tailnet with `tailscale serve` (HTTPS, tailnet
#                                  only; Funnel stays off) so your other devices can use it (RA_AUTH=tailscale:
#                                  the node's owner and the logins allowed in Settings)
#
# Idempotent: safe to re-run after pulling changes.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${RA_PORT:-8484}"
UNIT_NAME="research-assist.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVE=0
for arg in "$@"; do
  case "$arg" in
    --tailscale) SERVE=1 ;;
    --no-serve) SERVE=0 ;;          # the default; accepted for older instructions
    *) echo "unknown option: $arg (see the top of $0)" >&2; exit 2 ;;
  esac
done

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

step "Backend dependencies (uv)"
(cd "$REPO/backend" && uv sync --frozen)

step "Frontend build (npm)"
(cd "$REPO/frontend" && npm ci --no-audit --no-fund && npm run build)

ts_name=""
if [[ $SERVE == 1 ]]; then
  ts_name="$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)"
  [[ -n "$ts_name" ]] || { echo "--tailscale: could not read this node's name from \`tailscale status\`" >&2; exit 1; }
fi

step "Environment file"
if [[ ! -f "$REPO/.env" ]]; then
  cat > "$REPO/.env" <<EOF
# Research Assist runtime configuration (see backend/research_assist/config.py for all options).
RA_HOST=127.0.0.1
RA_PORT=$PORT
# Who may use it: local (this machine), token (an access token), tailscale (behind tailscale serve).
RA_AUTH=$([[ $SERVE == 1 ]] && echo tailscale || echo local)
# Timezone for "today" and the brief time. Default: this machine's zone; until one is chosen here or in
# Settings, the web app adopts your browser's.
# RA_TIMEZONE=Europe/Berlin
${ts_name:+RA_PUBLIC_URL=https://$ts_name:$PORT}
# Optional: enable "Sign in with GitHub" (device flow) with your own GitHub OAuth app's client id.
# RA_GITHUB_CLIENT_ID=
EOF
  chmod 600 "$REPO/.env"
  echo "wrote $REPO/.env"
else
  echo "keeping existing $REPO/.env"
  if [[ -n "$ts_name" ]] && ! grep -q '^RA_PUBLIC_URL=' "$REPO/.env"; then
    echo "RA_PUBLIC_URL=https://$ts_name:$PORT" >> "$REPO/.env"
    echo "added RA_PUBLIC_URL=https://$ts_name:$PORT"
  fi
  if [[ $SERVE == 1 ]] && ! grep -q '^RA_AUTH=' "$REPO/.env"; then
    echo "RA_AUTH=tailscale" >> "$REPO/.env"
    echo "added RA_AUTH=tailscale"
  elif [[ $SERVE == 1 ]] && ! grep -q '^RA_AUTH=tailscale' "$REPO/.env"; then
    echo "note: $REPO/.env sets another RA_AUTH; tailnet requests need RA_AUTH=tailscale" >&2
  fi
fi
mkdir -p "$REPO/data"

step "systemd user unit"
# A unit started at boot (lingering) has no login PATH: give it the directories where the tools the app runs
# (claude, gh, git, pdftotext, tailscale) are found now, then the usual ones.
unit_path=""
for tool in claude gh git pdftotext tailscale; do
  if dir="$(dirname "$(command -v "$tool" 2>/dev/null)" 2>/dev/null)" && [[ "$dir" != "." ]]; then
    case ":$unit_path:" in *":$dir:"*) ;; *) unit_path="${unit_path:+$unit_path:}$dir" ;; esac
  fi
done
for dir in "$HOME/.local/bin" /usr/local/bin /usr/bin /bin; do
  case ":$unit_path:" in *":$dir:"*) ;; *) unit_path="${unit_path:+$unit_path:}$dir" ;; esac
done
sed_escape() { printf '%s' "$1" | sed -e 's/[\\|&]/\\&/g'; }
mkdir -p "$UNIT_DIR"
sed -e "s|@REPO@|$(sed_escape "$REPO")|g" -e "s|@PATH@|$(sed_escape "${unit_path//%/%%}")|g" \
  "$REPO/deploy/research-assist.service.in" > "$UNIT_DIR/$UNIT_NAME"
systemctl --user daemon-reload
systemctl --user enable "$UNIT_NAME" >/dev/null
systemctl --user restart "$UNIT_NAME"
if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]]; then
  echo "note: lingering is off — the service only runs while you're logged in (enable: loginctl enable-linger $USER)"
fi

step "Waiting for the server"
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    echo "healthy on 127.0.0.1:$PORT"
    break
  fi
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null || {
  echo "server did not come up; recent logs:"; journalctl --user -u "$UNIT_NAME" -n 40 --no-pager; exit 1;
}

if [[ $SERVE == 1 ]]; then
  step "Publishing to the tailnet (tailscale serve, HTTPS :$PORT)"
  tailscale serve --bg --https="$PORT" "http://127.0.0.1:$PORT"
  tailscale serve status | sed -n "/:$PORT/,/^$/p"
  echo "Open https://$ts_name:$PORT from any device on your tailnet."
else
  echo "Open http://127.0.0.1:$PORT on this machine (re-run with --tailscale to reach it from your other devices)."
fi

step "Done"
echo "Logs:    journalctl --user -u $UNIT_NAME -f"
echo "Restart: systemctl --user restart $UNIT_NAME"
