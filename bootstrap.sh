#!/usr/bin/env bash
# dispatch bootstrap — one command per role.
#
#   ./bootstrap.sh client     workstation: venv, CLI symlink, MCP wrapper, skill
#   ./bootstrap.sh hub        control plane: venv, env file, user systemd unit
#   ./bootstrap.sh worker     build host: venv, env file, systemd unit (root) or docker
#   ./bootstrap.sh status     show what is installed and whether it is reachable
#
# Environment (defaults in brackets):
#   PYTHON [python3]                 interpreter used to create the venv
#   DISPATCH_HOME [$HOME/dispatch]   install directory (source is copied here if not already)
#   DISPATCH_URL [http://127.0.0.1:8129]
#   DISPATCH_TOKEN                   client token (hub + client)
#   DISPATCH_HOST_TOKEN              host token (worker)
#   DISPATCH_HOST_NAME [hostname -s]
#   DISPATCH_SLOTS [2]               worker concurrency
#   DISPATCH_UID [$UID]              uid that job containers run as
#   DISPATCH_ROOT [/var/lib/dispatch when root, else $HOME/.local/state/dispatch]
#   DRY_RUN=1                        print commands instead of running them
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROLE="${1:-}"
PYTHON="${PYTHON:-python3}"
DISPATCH_HOME="${DISPATCH_HOME:-$HOME/dispatch}"
DISPATCH_URL="${DISPATCH_URL:-http://127.0.0.1:8129}"
HOST_NAME="${DISPATCH_HOST_NAME:-$(hostname -s 2>/dev/null || hostname)}"
SLOTS="${DISPATCH_SLOTS:-2}"
DISPATCH_UID="${DISPATCH_UID:-$(id -u)}"
if [ "$(id -u)" = "0" ]; then
  DEFAULT_ROOT=/var/lib/dispatch
  VENV_BIN="$DISPATCH_HOME/.venv/bin"
else
  DEFAULT_ROOT="$HOME/.local/state/dispatch"
  VENV_BIN="$DISPATCH_HOME/.venv/bin"
fi
ROOT="${DISPATCH_ROOT:-$DEFAULT_ROOT}"
CONFIG_DIR="${DISPATCH_CONFIG_DIR:-$HOME/.config/dispatch}"

say() { printf '\033[1m== %s\033[0m\n' "$*"; }
run() {
  if [ "${DRY_RUN:-0}" = "1" ]; then printf '  + %s\n' "$*"; else "$@"; fi
}
need() { command -v "$1" >/dev/null 2>&1 || { echo "missing required command: $1" >&2; exit 1; }; }

usage() { sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; }

install_source() {
  mkdir -p "$DISPATCH_HOME"
  if [ "$HERE" != "$DISPATCH_HOME" ] && [ ! -f "$DISPATCH_HOME/pyproject.toml" ]; then
    say "copying source to $DISPATCH_HOME"
    run cp -a "$HERE/." "$DISPATCH_HOME/"
  fi
  if [ ! -x "$DISPATCH_HOME/.venv/bin/python" ]; then
    say "creating venv in $DISPATCH_HOME/.venv"
    run "$PYTHON" -m venv "$DISPATCH_HOME/.venv"
  fi
  say "installing dispatch package"
  run "$DISPATCH_HOME/.venv/bin/pip" -q install -e "$DISPATCH_HOME"
}

install_env() { # file key=value...
  local file="$1"; shift
  mkdir -p "$(dirname "$file")"
  if [ "${DRY_RUN:-0}" = "1" ]; then printf '  + write %s (%s)\n' "$file" "$*"; return; fi
  ( umask 077; : > "$file" )
  for kv in "$@"; do printf '%s\n' "$kv" >> "$file"; done
  chmod 600 "$file"
}

cmd_client() {
  need "$PYTHON"
  install_source
  mkdir -p "$CONFIG_DIR" "$HOME/.local/bin"
  if [ -n "${DISPATCH_TOKEN:-}" ]; then
    install_env "$CONFIG_DIR/client.env" "DISPATCH_URL=$DISPATCH_URL" "DISPATCH_TOKEN=$DISPATCH_TOKEN"
    say "wrote $CONFIG_DIR/client.env"
  elif [ ! -f "$CONFIG_DIR/client.env" ]; then
    echo "DISPATCH_TOKEN is not set and $CONFIG_DIR/client.env is missing" >&2
    echo "run: export DISPATCH_TOKEN=\$(dispatch host-add ... | ...) or paste the token from the dashboard" >&2
    exit 1
  fi
  if [ "${DRY_RUN:-0}" != "1" ]; then
    cat > "$HOME/.local/bin/dispatch" <<CLI
#!/bin/sh
set -a; . "\$HOME/.config/dispatch/client.env"; set +a
exec "$VENV_BIN/dispatch" "\$@"
CLI
    chmod 755 "$HOME/.local/bin/dispatch"
    cat > "$HOME/.local/bin/dispatch-mcp" <<MCP
#!/bin/sh
set -a; . "\$HOME/.config/dispatch/client.env"; set +a
exec "$VENV_BIN/python" -m dispatch.mcp "\$@"
MCP
    chmod 755 "$HOME/.local/bin/dispatch-mcp"
  else
    printf '  + write %s\n' "$HOME/.local/bin/dispatch"
  fi
  if [ -d "$HOME/.dsh/skills" ]; then
    run mkdir -p "$HOME/.dsh/skills/build-validation"
    run cp "$DISPATCH_HOME/.agents/skills/build-validation/SKILL.md" "$HOME/.dsh/skills/build-validation/SKILL.md"
  fi
  say "client ready: dispatch + dispatch-mcp in ~/.local/bin"
  cat <<NEXT
Next:
  dispatch hosts                       # is the control plane reachable?
  dispatch run --repo ~/projects/my-app --image python:3.14-slim -- 'python3 -m pytest -q'
MCP config for a harness (DSH/pi/opencode):
  { "dispatch": { "command": "$HOME/.local/bin/dispatch-mcp" } }
NEXT
}

cmd_hub() {
  need "$PYTHON"
  install_source
  [ -n "${DISPATCH_TOKEN:-}" ] || { echo "DISPATCH_TOKEN is required for the hub" >&2; exit 1; }
  install_env "$CONFIG_DIR/dispatch.env" "DISPATCH_TOKEN=$DISPATCH_TOKEN"
  mkdir -p "$ROOT"
  local unit_dir="$HOME/.config/systemd/user"
  run mkdir -p "$unit_dir"
  if [ "${DRY_RUN:-0}" != "1" ]; then
    sed -e "s|%h/dispatch|$DISPATCH_HOME|g" -e "s|%h/.local/state/dispatch|$ROOT|g" \
        -e "s|%h/.config/dispatch|$CONFIG_DIR|g" \
        "$DISPATCH_HOME/deploy/dispatch.service" > "$unit_dir/dispatch.service"
  fi
  run systemctl --user daemon-reload
  run systemctl --user enable --now dispatch.service
  say "hub ready at $DISPATCH_URL (dashboard is the same URL)"
  cat <<NEXT
Next:
  open $DISPATCH_URL and paste the client token, or:
  DISPATCH_TOKEN=<client-token> dispatch --url $DISPATCH_URL host-add worker-c --slots 3 --uid 1000
  then on the worker:  DISPATCH_HOST_TOKEN=<host-token> ./bootstrap.sh worker
NEXT
}

cmd_worker() {
  need "$PYTHON"
  install_source
  [ -n "${DISPATCH_HOST_TOKEN:-}" ] || { echo "DISPATCH_HOST_TOKEN is required for a worker" >&2; exit 1; }
  local env_file="/etc/dispatch/agent.env"
  if [ "$(id -u)" != "0" ]; then
    if command -v docker >/dev/null 2>&1; then
      say "non-root host: installing as a docker container"
      install_env "$ROOT/agent.env" "DISPATCH_URL=$DISPATCH_URL" \
        "DISPATCH_HOST_TOKEN=$DISPATCH_HOST_TOKEN"
      run docker build -q -f "$DISPATCH_HOME/Dockerfile.agent" -t dispatch-agent:local "$DISPATCH_HOME"
      run docker rm -f dispatch-agent >/dev/null 2>&1 || true
      run docker run -d --name dispatch-agent --restart unless-stopped \
        -v /var/run/docker.sock:/var/run/docker.sock \
        -v "$ROOT/ws:$ROOT/ws" -v "$ROOT/cache:$ROOT/cache" \
        --env-file "$ROOT/agent.env" \
        dispatch-agent:local --name "$HOST_NAME" --server "$DISPATCH_URL" \
        --slots "$SLOTS" --uid "$DISPATCH_UID" \
        --cache-root "$ROOT/cache" --workspace-root "$ROOT/ws"
      say "worker container started (docker logs dispatch-agent)"
      cat <<NEXT
Next:
  from the client:  dispatch hosts                    # $HOST_NAME should read "ready"
  first job:        dispatch run --repo <dir> --image python:3.14-slim -- 'true'
NEXT
      return
    fi
    echo "non-root without docker: install a user unit manually or run the agent in the foreground" >&2
    exit 1
  fi
  install_env "$env_file" "DISPATCH_URL=$DISPATCH_URL" \
    "DISPATCH_HOST_TOKEN=$DISPATCH_HOST_TOKEN" "DISPATCH_SLOTS=$SLOTS"
  mkdir -p "$ROOT/cache" "$ROOT/ws"
  if [ "${DRY_RUN:-0}" != "1" ]; then
    sed -e "s|/opt/dispatch|$DISPATCH_HOME|g" -e "s|/var/lib/dispatch|$ROOT|g" \
        -e "s|--slots \${DISPATCH_SLOTS}|--slots $SLOTS|" \
        -e "s|--uid 0|--uid $DISPATCH_UID|" \
        "$DISPATCH_HOME/deploy/dispatch-agent.service" > /etc/systemd/system/dispatch-agent.service
  fi
  run systemctl daemon-reload
  run systemctl enable --now dispatch-agent
  say "worker ready ($HOST_NAME, $SLOTS slots)"
  cat <<NEXT
Next:
  from the client:  dispatch hosts                    # $HOST_NAME should read "ready"
  first job:        dispatch run --repo <dir> --image python:3.14-slim -- 'true'
NEXT
}

cmd_status() {
  say "layout"
  printf '  install: %s\n  venv:    %s\n  root:    %s\n  url:     %s\n' \
    "$DISPATCH_HOME" "$DISPATCH_HOME/.venv" "$ROOT" "$DISPATCH_URL"
  command -v dispatch >/dev/null 2>&1 && printf '  cli:     %s\n' "$(command -v dispatch)"
  command -v dispatch-mcp >/dev/null 2>&1 && printf '  mcp:     %s\n' "$(command -v dispatch-mcp)"
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user is-active dispatch.service >/dev/null 2>&1 && echo "  hub unit: active"
    systemctl is-active dispatch-agent >/dev/null 2>&1 && echo "  worker unit: active"
  fi
  command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}} {{.Status}}' 2>/dev/null | grep dispatch-agent || true
  say "reachability"
  if curl -fsS -m3 "$DISPATCH_URL/healthz" 2>/dev/null; then echo; else echo "  $DISPATCH_URL unreachable"; fi
}

case "$ROLE" in
  client) cmd_client ;;
  hub) cmd_hub ;;
  worker) cmd_worker ;;
  status) cmd_status ;;
  *) usage; exit 2 ;;
esac
