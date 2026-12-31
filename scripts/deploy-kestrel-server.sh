#!/usr/bin/env bash
# scripts/deploy-kestrel-server.sh
# ============================================================
# Automated KESTREL Server deployment wizard.
# Run on any Linux machine with internet access.
# Installs Docker (if needed), configures, builds, and starts
# the full KESTREL server stack.
#
# Usage:
#   bash deploy-kestrel-server.sh
#
# Unattended:
#   bash deploy-kestrel-server.sh \
#     --unattended \
#     --db-password your_db_pass \
#     --mqtt-password your_mqtt_pass
#
# Re-running on an existing deployment keeps kestrel-server/docker/.env
# (database + MQTT passwords, API key, notification settings) as it is.
# ============================================================

set -euo pipefail

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; BOLD='\033[1m'; NC='\033[0m'
ok()   { echo -e "${GREEN}  ✓${NC} $*"; }
fail() { echo -e "${RED}  ✗ $*${NC}"; exit 1; }
warn() { echo -e "${YELLOW}  !${NC} $*"; }
info() { echo -e "${BLUE}  →${NC} $*"; }
step() { echo -e "\n${BOLD}[$1/7]${NC} $2"; }

REPO_URL="https://github.com/RED-RED-RED/project-kestrel-airspace.git"
INSTALL_DIR="$(pwd)/project-kestrel-airspace"
# A server installed before the repo was renamed keeps its folder. A second
# clone would get new passwords that don't match the existing database.
if [[ ! -d "$INSTALL_DIR/.git" && -d "$(pwd)/project-kestrel/.git" ]]; then
  INSTALL_DIR="$(pwd)/project-kestrel"
fi
DOCKER_DIR="kestrel-server/docker"

# ── Argument parsing ─────────────────────────────────────────────────────
UNATTENDED=false
OPT_DB_PASS=""; OPT_MQTT_PASS=""; OPT_REPO=""; OPT_CARTO_KEY=""
OPT_SKIP_UI=false; OPT_SKIP_DOCKER=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --unattended)    UNATTENDED=true;;
    --db-password)   OPT_DB_PASS="$2";   shift;;
    --mqtt-password) OPT_MQTT_PASS="$2"; shift;;
    --host)          shift;;   # accepted for compatibility with old scripts; no effect
    --carto-key)     OPT_CARTO_KEY="$2"; shift;;
    --repo)          OPT_REPO="$2";      shift;;
    --skip-ui)       OPT_SKIP_UI=true;;
    --skip-docker)   OPT_SKIP_DOCKER=true;;
    *) warn "Unknown argument: $1";;
  esac
  shift 2>/dev/null || true
done

[[ -n "$OPT_REPO" ]] && REPO_URL="$OPT_REPO"

# ── Banner ───────────────────────────────────────────────────────────────
clear
echo ""
echo -e "${BOLD}╔══════════════════════════════════════════════════╗${NC}"
echo -e "${BOLD}║      KESTREL Server  —  Deployment Wizard          ║${NC}"
echo -e "${BOLD}║      Airspace Protection Platform                ║${NC}"
echo -e "${BOLD}╚══════════════════════════════════════════════════╝${NC}"
echo ""
echo "  This script will deploy:"
echo "    • KESTREL Server  (FastAPI + TimescaleDB + Mosquitto)"
echo "    • KESTREL dashboard  (React dashboard)"
echo "    • Nginx         (reverse proxy + static file serving)"
echo ""

# ── Interactive prompts ───────────────────────────────────────────────────
gen_password() {
  python3 -c "import secrets,string; \
    print(''.join(secrets.choice(string.ascii_letters+string.digits) for _ in range(24)))"
}

# An existing deployment keeps its .env. Postgres only takes its password when
# the data volume is first created, so a new DB password would lock the API
# out; a new MQTT password would disconnect every node.
EXISTING_ENV=""
for _d in "$(pwd)" "$INSTALL_DIR"; do
  if [[ -f "$_d/$DOCKER_DIR/.env" ]]; then EXISTING_ENV="$_d/$DOCKER_DIR/.env"; break; fi
done
env_get() { grep -E "^$1=" "$EXISTING_ENV" | tail -1 | cut -d= -f2-; }

if [[ -n "$EXISTING_ENV" ]]; then
  info "Existing deployment found: $EXISTING_ENV"
  info "Keeping its database and MQTT passwords and all other settings."
  DB_PASS="$(env_get DB_PASSWORD)"
  MQTT_PASS="$(env_get MQTT_PASSWORD)"
  [[ -n "$DB_PASS" && -n "$MQTT_PASS" ]] || fail "Existing .env has no DB_PASSWORD/MQTT_PASSWORD: fix or move it aside, then re-run"
  if [[ -n "$OPT_DB_PASS" && "$OPT_DB_PASS" != "$DB_PASS" ]]; then
    warn "Ignoring --db-password: the existing database was created with the password in .env"
  fi
  if [[ -n "$OPT_MQTT_PASS" && "$OPT_MQTT_PASS" != "$MQTT_PASS" ]]; then
    MQTT_PASS="$OPT_MQTT_PASS"
    warn "MQTT password changing: update every node's /etc/kestrel-node/config.yaml to match"
  fi
  CARTO_KEY="${OPT_CARTO_KEY}"
  if [[ "$UNATTENDED" == false ]]; then
    echo ""
    echo "  CARTO basemap API key (free: https://carto.com/basemaps/apikey/)"
    echo "  Leave blank to keep the existing key."
    read -rsp "    Key: " CARTO_KEY; echo
  fi
elif [[ "$UNATTENDED" == false ]]; then
  echo "  Press Enter to accept suggested secure passwords, or type your own."
  echo ""

  SUGGESTED_DB=$(gen_password)
  SUGGESTED_MQTT=$(gen_password)

  echo "  Database password"
  echo "  Used by TimescaleDB and the KESTREL Server to authenticate"
  echo "  internal database connections. Never exposed externally."
  while true; do
    read -rsp "    Password [${SUGGESTED_DB:0:8}...]: " DB_PASS; echo
    DB_PASS="${DB_PASS:-$SUGGESTED_DB}"
    read -rsp "    Confirm password: " DB_PASS_CONFIRM; echo
    DB_PASS_CONFIRM="${DB_PASS_CONFIRM:-$SUGGESTED_DB}"
    [[ "$DB_PASS" == "$DB_PASS_CONFIRM" ]] && break
    echo -e "${RED}  Passwords do not match. Try again.${NC}"
  done
  echo ""

  echo "  MQTT password"
  echo "  Used by KESTREL sensor nodes to publish detections to the"
  echo "  Mosquitto broker. You will need this when deploying nodes."
  while true; do
    read -rsp "    Password [${SUGGESTED_MQTT:0:8}...]: " MQTT_PASS; echo
    MQTT_PASS="${MQTT_PASS:-$SUGGESTED_MQTT}"
    read -rsp "    Confirm password: " MQTT_PASS_CONFIRM; echo
    MQTT_PASS_CONFIRM="${MQTT_PASS_CONFIRM:-$SUGGESTED_MQTT}"
    [[ "$MQTT_PASS" == "$MQTT_PASS_CONFIRM" ]] && break
    echo -e "${RED}  Passwords do not match. Try again.${NC}"
  done
  echo ""

  echo "  CARTO basemap API key (free: https://carto.com/basemaps/apikey/)"
  echo "  Needed for the dashboard map. Leave blank to keep an existing key."
  read -rsp "    Key: " CARTO_KEY; echo
else
  DB_PASS="${OPT_DB_PASS:-$(gen_password)}"
  MQTT_PASS="${OPT_MQTT_PASS:-$(gen_password)}"
  CARTO_KEY="${OPT_CARTO_KEY}"
fi

# ── 1/7  Check / install Docker ──────────────────────────────────────────
step 1 "Docker"
if command -v docker &>/dev/null && docker compose version &>/dev/null 2>&1; then
  ok "Docker $(docker --version | grep -oP '\d+\.\d+\.\d+' | head -1) already installed"
elif [[ "$OPT_SKIP_DOCKER" == false ]]; then
  info "Installing Docker..."
  curl -fsSL --max-time 120 https://get.docker.com | sh
  # Add current user to docker group
  [[ -n "${SUDO_USER:-}" ]] && usermod -aG docker "$SUDO_USER" || true
  ok "Docker installed"
else
  fail "Docker not found and --skip-docker specified"
fi

# ── 2/7  Fetch KESTREL code ────────────────────────────────────────────────
step 2 "KESTREL platform code"
if [[ -d "$INSTALL_DIR/.git" ]]; then
  info "Updating existing install at $INSTALL_DIR"
  git -C "$INSTALL_DIR" pull --ff-only
elif [[ -f "kestrel-server/main.py" ]]; then
  info "Running from within repository — using current directory"
  INSTALL_DIR="$(pwd)"
else
  info "Cloning from $REPO_URL"
  git clone "$REPO_URL" "$INSTALL_DIR" --depth 1
  cd "$INSTALL_DIR"
fi
ok "Code at $INSTALL_DIR"

# ── 3/7  Configure environment ───────────────────────────────────────────
step 3 "Environment configuration"
cd "$INSTALL_DIR"

ENV_FILE="$DOCKER_DIR/.env"
if [[ -f "$ENV_FILE" ]]; then
  cp -p "$ENV_FILE" "$ENV_FILE.bak-$(date +%Y%m%d-%H%M%S)"
  # Only the MQTT password can change on a re-run; everything else stays.
  ENV_FILE="$ENV_FILE" NEW_MQTT="$MQTT_PASS" python3 - << 'PY'
import os
p, new = os.environ["ENV_FILE"], os.environ["NEW_MQTT"]
lines = open(p).read().splitlines()
lines = [f"MQTT_PASSWORD={new}" if l.startswith("MQTT_PASSWORD=") else l for l in lines]
open(p, "w").write("\n".join(lines) + "\n")
PY
  ok "Kept existing $ENV_FILE (backup saved next to it)"
else
cat > "$ENV_FILE" << ENV
# KESTREL Server — Environment
# Generated: $(date -u +"%Y-%m-%dT%H:%M:%SZ")

DB_NAME=ridmesh
DB_USER=ridmesh
DB_PASSWORD=${DB_PASS}

MQTT_USER=rid
MQTT_PASSWORD=${MQTT_PASS}
ENV
ok "Environment written to $ENV_FILE"
fi
chmod 600 "$ENV_FILE"

# Mosquitto password file
info "Creating Mosquitto password file..."
if command -v mosquitto_passwd &>/dev/null; then
  mosquitto_passwd -c -b "$DOCKER_DIR/mosquitto_passwd" rid "$MQTT_PASS"
else
  # Generate it via Docker if mosquitto tools not installed locally
  docker run --rm eclipse-mosquitto:2 \
    sh -c "mosquitto_passwd -c -b /tmp/mqpasswd rid '$MQTT_PASS' && cat /tmp/mqpasswd" \
    > "$DOCKER_DIR/mosquitto_passwd"
fi
[[ -s "$DOCKER_DIR/mosquitto_passwd" ]] || fail "Mosquitto password file is empty or missing"
chmod 644 "$DOCKER_DIR/mosquitto_passwd"
ok "Mosquitto password file created"

# ── 4/7  Build KESTREL dashboard (UI) ─────────────────────────────────────────
step 4 "Building KESTREL dashboard (React dashboard)"
if [[ "$OPT_SKIP_UI" == false ]]; then
  if command -v node &>/dev/null; then
    NODE_VER=$(node --version)
    info "Node.js $NODE_VER found"
  else
    info "Installing Node.js LTS..."
    curl -fsSL --max-time 120 https://deb.nodesource.com/setup_lts.x | bash -
    apt-get install -y nodejs
    ok "Node.js installed"
  fi

  cd kestrel-dashboard
  # Build-time settings for Vite.  Only overwrite when a new key was entered,
  # so re-running the deploy keeps the existing key.
  if [[ -n "${CARTO_KEY:-}" ]]; then
    printf 'VITE_CARTO_API_KEY=%s\n' "$CARTO_KEY" > .env.local
    chmod 600 .env.local
    ok "CARTO key saved to kestrel-dashboard/.env.local"
  elif [[ -f .env.local ]] && grep -q '^VITE_CARTO_API_KEY=.' .env.local; then
    info "Using existing CARTO key from kestrel-dashboard/.env.local"
  else
    warn "No CARTO key set: the map will show \"API KEY REQUIRED\" until you add one"
  fi
  npm ci --no-audit --no-fund --loglevel=error
  npm run build
  cd ..
  [[ -f "kestrel-dashboard/dist/index.html" ]] || fail "UI build failed — kestrel-dashboard/dist/index.html not found"
  chmod -R 755 kestrel-dashboard/dist
  ok "KESTREL dashboard built → kestrel-dashboard/dist/"
else
  warn "Skipping UI build (--skip-ui)"
fi

# ── 5/7  Start Docker stack ───────────────────────────────────────────────
step 5 "Starting Docker stack"
cd "$DOCKER_DIR"
docker compose pull --quiet
docker compose up -d --build
ok "Docker stack started"
cd "$INSTALL_DIR"

# ── 6/7  Verify ───────────────────────────────────────────────────────────
step 6 "Verification"
info "Waiting for every service to answer (up to 90 s)..."
VERIFY_ARGS=(--core --wait 90)
[[ -f "kestrel-dashboard/dist/index.html" ]] || VERIFY_ARGS+=(--skip-dashboard)
VERIFIED=true
python3 scripts/healthcheck.py "${VERIFY_ARGS[@]}" || VERIFIED=false

# ── 7/7  Save credentials ─────────────────────────────────────────────────
step 7 "Saving deployment summary"
SERVER_IP=$(hostname -I | awk '{print $1}')
SUMMARY_FILE="$INSTALL_DIR/DEPLOYMENT.md"

cat > "$SUMMARY_FILE" << SUMMARY
# KESTREL Deployment Summary
Generated: $(date -u +"%Y-%m-%dT%H:%M:%SZ")

## Access

| Service | URL |
|---|---|
| KESTREL dashboard (dashboard) | http://${SERVER_IP} |
| KESTREL Server (API) | http://${SERVER_IP}:8000 |
| API health | http://${SERVER_IP}:8000/health |
| MQTT broker | ${SERVER_IP}:1883 |

## Credentials

| Service | Username | Password |
|---|---|---|
| Database | ridmesh | ${DB_PASS} |
| MQTT | rid | ${MQTT_PASS} |

## KESTREL Node Configuration

Use these values in each node's \`/etc/kestrel-node/config.yaml\`:

\`\`\`yaml
mqtt:
  host: "${SERVER_IP}"
  port: 1883
  user: "rid"
  password: "${MQTT_PASS}"
\`\`\`

Or deploy automatically:
\`\`\`bash
sudo bash scripts/deploy-kestrel-node.sh \\
  --server-ip ${SERVER_IP} \\
  --mqtt-password "${MQTT_PASS}"
\`\`\`

## Management

\`\`\`bash
# View logs
docker compose -f kestrel-server/docker/docker-compose.yml logs -f

# Restart API
docker compose -f kestrel-server/docker/docker-compose.yml restart kestrel-server

# Stop everything
docker compose -f kestrel-server/docker/docker-compose.yml down

# Update to latest
bash scripts/update.sh server
\`\`\`
SUMMARY
chmod 600 "$SUMMARY_FILE"
ok "Deployment summary saved to $SUMMARY_FILE"

# ── Done ───────────────────────────────────────────────────────────────────
echo ""
if [[ "$VERIFIED" == false ]]; then
  warn "The passwords are saved in DEPLOYMENT.md, but not every service is working (see step 6)."
  warn "Look at: docker compose -f $DOCKER_DIR/docker-compose.yml ps"
  warn "    and: docker compose -f $DOCKER_DIR/docker-compose.yml logs --tail=40"
  fail "Deployment incomplete. Fix the cause and run this script again: it keeps the passwords and settings."
fi
echo -e "${BOLD}╔══════════════════════════════════════════════════╗${NC}"
echo -e "${BOLD}║           Deployment Complete!                   ║${NC}"
echo -e "${BOLD}╚══════════════════════════════════════════════════╝${NC}"
echo ""
echo -e "  ${GREEN}KESTREL dashboard${NC}  : http://${SERVER_IP}"
echo -e "  ${GREEN}KESTREL Server${NC}  : http://${SERVER_IP}:8000"
echo -e "  ${GREEN}MQTT${NC}          : ${SERVER_IP}:1883 (user: rid)"
echo ""
echo -e "  ${YELLOW}Credentials saved to:${NC} DEPLOYMENT.md"
echo ""
echo "  Next: deploy KESTREL nodes with:"
echo -e "  ${BLUE}  sudo bash scripts/deploy-kestrel-node.sh \\${NC}"
echo -e "  ${BLUE}    --server-ip ${SERVER_IP} \\${NC}"
echo -e "  ${BLUE}    --mqtt-password '${MQTT_PASS:0:4}...'${NC}"
echo ""
echo "  Health check:"
echo "    python3 scripts/healthcheck.py --server ${SERVER_IP}"
echo ""
