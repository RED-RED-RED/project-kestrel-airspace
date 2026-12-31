#!/usr/bin/env bash
# scripts/update.sh
# ============================================================
# Update an existing KESTREL install to the latest committed code.
#
# Usage:
#   sudo bash scripts/update.sh server    # Pull latest, rebuild UI, rebuild+restart containers
#   sudo bash scripts/update.sh node      # Pull latest, update deps, restart the node service
#   bash scripts/update.sh version        # Show current commit + API version
#
# Options (server/node):
#   --skip-ui        server only: don't rebuild the dashboard
#   --no-pull        skip the git update (rebuild from the current checkout)
#
# The server path assumes the Docker stack from deploy-kestrel-server.sh.
# The node path assumes the systemd install from deploy-kestrel-node.sh
# (repo at /opt/kestrel-node, venv at /opt/kestrel-node/venv).
# ============================================================

set -euo pipefail

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; BOLD='\033[1m'; NC='\033[0m'
ok()   { echo -e "${GREEN}  ✓${NC} $*"; }
fail() { echo -e "${RED}  ✗ $*${NC}"; exit 1; }
warn() { echo -e "${YELLOW}  !${NC} $*"; }
info() { echo -e "${BLUE}  →${NC} $*"; }
step() { echo -e "\n${BOLD}[$1]${NC} $2"; }

# Repo root = parent of this script's directory. Each machine updates its own
# checkout (server clone, or /opt/kestrel-node on a node).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
COMPOSE_FILE="$REPO_ROOT/kestrel-server/docker/docker-compose.yml"
DC="docker compose -f $COMPOSE_FILE"

MODE="${1:-}"; shift 2>/dev/null || true
SKIP_UI=false; NO_PULL=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-ui) SKIP_UI=true;;
    --no-pull) NO_PULL=true;;
    *) warn "Unknown argument: $1";;
  esac
  shift
done

usage() {
  echo "Usage: bash scripts/update.sh {server|node|version} [--skip-ui] [--no-pull]"
  exit 1
}

current_commit() { git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo "unknown"; }

# ── server ──────────────────────────────────────────────────────────────────
update_server() {
  command -v docker &>/dev/null || fail "Docker not found — is this the server?"
  [[ -f "$COMPOSE_FILE" ]] || fail "Compose file not found at $COMPOSE_FILE"

  step "1/4" "Fetching latest code"
  if [[ "$NO_PULL" == false ]]; then
    info "Was at $(current_commit)"
    # Older versions of this script ran `npm install`, which can rewrite the
    # lock file and so block the pull. It's generated: take the repo's version.
    local lock="kestrel-dashboard/package-lock.json"
    if ! git -C "$REPO_ROOT" diff --quiet HEAD -- "$lock"; then
      git -C "$REPO_ROOT" checkout HEAD -- "$lock"
      info "Discarded npm's changes to $lock"
    fi
    git -C "$REPO_ROOT" pull --ff-only || \
      fail "git pull failed (local changes or diverged history). Resolve, then re-run with --no-pull to rebuild as-is."
    ok "Now at $(current_commit)"
  else
    warn "Skipping git pull (--no-pull); rebuilding $(current_commit)"
  fi

  step "2/4" "Rebuilding dashboard (KESTREL dashboard)"
  if [[ "$SKIP_UI" == false ]]; then
    command -v npm &>/dev/null || fail "npm not found — install Node.js or re-run with --skip-ui"
    ( cd "$REPO_ROOT/kestrel-dashboard" && npm ci --no-audit --no-fund --loglevel=error && npm run build )
    [[ -f "$REPO_ROOT/kestrel-dashboard/dist/index.html" ]] || fail "UI build produced no dist/index.html"
    # nginx serves kestrel-dashboard/dist as a read-only volume, so the new build is
    # live on the next request — no container restart needed for the UI.
    ok "Dashboard rebuilt → kestrel-dashboard/dist/"
  else
    warn "Skipping UI build (--skip-ui)"
  fi

  step "3/4" "Rebuilding and restarting the API container"
  # Recreates the kestrel-server image with the new code. init_db() runs on
  # startup and creates any new tables (CREATE TABLE IF NOT EXISTS), so there
  # is no separate migration step.
  $DC up -d --build kestrel-server
  ok "kestrel-server rebuilt and restarted"

  step "4/4" "Health check"
  local args=(--core --wait 90)
  if [[ ! -f "$REPO_ROOT/kestrel-dashboard/dist/index.html" ]]; then
    warn "No dashboard build found — not checking the dashboard"
    args+=(--skip-dashboard)
  fi
  python3 "$SCRIPT_DIR/healthcheck.py" "${args[@]}" || \
    fail "Code is at $(current_commit), but the server is not fully working. Check: $DC ps, and $DC logs --tail=40"
  echo -e "\n${BOLD}Server updated to $(current_commit).${NC}"
}

# ── node ────────────────────────────────────────────────────────────────────
update_node() {
  local venv="$REPO_ROOT/venv"
  local reqs="$REPO_ROOT/kestrel-node/requirements.txt"
  [[ -f "$reqs" ]] || fail "Node requirements not found at $reqs — is this an KESTREL node?"
  [[ $EUID -eq 0 ]] || fail "Run as root: sudo bash scripts/update.sh node"

  step "1/4" "Fetching latest code"
  if [[ "$NO_PULL" == false ]]; then
    info "Was at $(current_commit)"
    git -C "$REPO_ROOT" fetch origin
    git -C "$REPO_ROOT" reset --hard origin/main
    ok "Now at $(current_commit)"
  else
    warn "Skipping git update (--no-pull); reinstalling $(current_commit)"
  fi

  # Keep the startup hook executable and the installed systemd unit in step
  # with the repo (deploy-kestrel-node.sh copies it once; changes would
  # otherwise never reach a deployed node). The installed config path is kept.
  chmod +x "$REPO_ROOT/kestrel-node/systemd/setup_interfaces.sh" 2>/dev/null || true
  local unit_src="$REPO_ROOT/kestrel-node/systemd/kestrel-node.service"
  local unit_dst="/etc/systemd/system/kestrel-node.service"
  if [[ -f "$unit_src" && -f "$unit_dst" ]]; then
    local tmp cfg
    tmp="$(mktemp)"
    sed "s|/opt/kestrel-node|$REPO_ROOT|g" "$unit_src" > "$tmp"
    cfg="$(grep -o 'KESTREL_CONFIG=[^"]*' "$unit_dst" | head -1 || true)"
    [[ -n "$cfg" ]] && sed -i "s|KESTREL_CONFIG=[^\"]*|$cfg|" "$tmp"
    if ! cmp -s "$tmp" "$unit_dst"; then
      cp "$tmp" "$unit_dst"
      systemctl daemon-reload
      ok "systemd unit updated from the repo"
    fi
    rm -f "$tmp"
  fi

  step "2/4" "Updating Python dependencies"
  [[ -x "$venv/bin/pip" ]] || fail "venv not found at $venv — run deploy-kestrel-node.sh first"
  "$venv/bin/pip" install --upgrade pip -q
  "$venv/bin/pip" install -r "$reqs" -q
  ok "Dependencies up to date"

  step "3/4" "Re-applying pyrtlsdr patch (Python 3.13)"
  # Idempotent; keeps the RTL-SDR / HackRF import working on 3.13 venvs.
  if [[ -f "$SCRIPT_DIR/patch-pyrtlsdr.sh" ]]; then
    bash "$SCRIPT_DIR/patch-pyrtlsdr.sh" "$venv" || warn "pyrtlsdr patch step reported an issue"
    ok "pyrtlsdr patch applied"
  else
    warn "patch-pyrtlsdr.sh not found — skipping"
  fi

  step "4/4" "Restarting the node service"
  systemctl restart kestrel-node.service
  # Long enough for a node that crashes on startup to have done so
  sleep 8
  systemctl is-active --quiet kestrel-node.service || \
    fail "Code is at $(current_commit), but kestrel-node.service is not running. Check: journalctl -u kestrel-node -n 40"
  ok "kestrel-node.service is running"
  echo -e "\n${BOLD}Node updated to $(current_commit).${NC}"
}

# ── version ───────────────────────────────────────────────────────────────────
show_version() {
  echo -e "${BOLD}KESTREL — version${NC}"
  echo "  commit : $(current_commit)"
  echo "  branch : $(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
  echo "  date   : $(git -C "$REPO_ROOT" log -1 --format=%cd --date=short 2>/dev/null || echo unknown)"
  local api
  api=$(curl -s --max-time 3 http://localhost:8000/health 2>/dev/null || true)
  if [[ -n "$api" ]]; then
    local ver
    ver=$(printf '%s' "$api" | python3 -c "import sys,json; print(json.load(sys.stdin).get('version','?'))" 2>/dev/null || echo "?")
    echo "  API    : v$ver (http://localhost:8000 reachable)"
  else
    echo "  API    : not reachable on localhost:8000 (fine on a node, or server is down)"
  fi
}

case "$MODE" in
  server)  update_server;;
  node)    update_node;;
  version) show_version;;
  *)       usage;;
esac
