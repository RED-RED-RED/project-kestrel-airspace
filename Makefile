# Makefile — KESTREL Platform development shortcuts
.PHONY: test test-node test-server test-cal ui-build ui-dev \
        server-up server-down server-logs server-rebuild \
        node-deploy node-start node-logs node-status \
        healthcheck calibrate lint clean help \
		update update-node version

# ── Testing ────────────────────────────────────────────────────────────────

test: test-node test-server test-cal
	@echo ""
	@echo "  ✓ All tests passed"

test-node:
	@echo "── KESTREL Node — parser tests (11) ──"
	cd kestrel-node && python3 -m pytest tests/ -q

test-server:
	@echo "── KESTREL Server — alert engine + analysis + integrations ──"
	pip install -q -r kestrel-server/requirements-dev.txt
	cd kestrel-server && python3 -m pytest tests/ -q

test-cal:
	@echo "── Calibration — engine + collector + writer (31) ──"
	cd calibration && python3 -m pytest -q

# ── KESTREL dashboard (UI) ──────────────────────────────────────────────────────

ui-build:
	cd kestrel-dashboard && npm install && npm run build
	@echo "  ✓ KESTREL dashboard built → kestrel-dashboard/dist/"

ui-dev:
	cd kestrel-dashboard && npm install && npm run dev

# ── KESTREL Server (Docker Compose) ─────────────────────────────────────────

server-up:
	@test -f kestrel-server/docker/.env || \
	  (cp kestrel-server/docker/.env.example kestrel-server/docker/.env && \
	   echo "  Created kestrel-server/docker/.env — set passwords before starting" && exit 1)
	cd kestrel-server/docker && docker compose up -d
	@echo "  ✓ KESTREL Server stack running"
	@echo "    KESTREL dashboard : http://localhost"
	@echo "    API          : http://localhost:8000"
	@echo "    MQTT         : localhost:1883"

server-down:
	cd kestrel-server/docker && docker compose down

server-logs:
	cd kestrel-server/docker && docker compose logs -f kestrel-server

server-rebuild:
	cd kestrel-server/docker && docker compose up -d --build kestrel-server

server-status:
	cd kestrel-server/docker && docker compose ps

# ── KESTREL Node ─────────────────────────────────────────────────────────────

node-deploy:
	@echo "  Deploy to a Pi with:"
	@echo "  scp scripts/deploy-kestrel-node.sh pi@<PI_IP>:~"
	@echo "  ssh pi@<PI_IP> 'sudo bash ~/deploy-kestrel-node.sh'"

node-start:
	sudo systemctl start kestrel-node

node-stop:
	sudo systemctl stop kestrel-node

node-logs:
	sudo journalctl -fu kestrel-node

node-status:
	sudo systemctl status kestrel-node

# ── Calibration ────────────────────────────────────────────────────────────

calibrate:
	@echo "  Usage:"
	@echo "  python calibration/calibrate.py \\"
	@echo "    --server http://localhost:8000 \\"
	@echo "    --drone-id YOUR_DRONE_SERIAL \\"
	@echo "    --gpx my_flight.gpx \\"
	@echo "    --plots"

# ── Health check ───────────────────────────────────────────────────────────

healthcheck:
	python scripts/healthcheck.py --server http://localhost

# ── Update ─────────────────────────────────────────────────────────────────

update:          ## Update the server stack (pull, rebuild UI, rebuild API container)
	sudo bash scripts/update.sh server

update-node:     ## Update this KESTREL node (pull, update deps, restart service)
	sudo bash scripts/update.sh node

version:         ## Show current commit + API version
	@bash scripts/update.sh version

# ── Linting ────────────────────────────────────────────────────────────────

lint:
	@find kestrel-node kestrel-server calibration -name "*.py" \
	  -not -path "*/__pycache__/*" | xargs python3 -m py_compile
	@echo "  ✓ Python syntax OK"
	@command -v shellcheck >/dev/null 2>&1 && \
	  shellcheck scripts/*.sh kestrel-node/systemd/*.sh --severity=warning && \
	  echo "  ✓ Shell scripts OK" || echo "  (shellcheck not installed — skipping)"

# ── Cleanup ────────────────────────────────────────────────────────────────

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -name "*.pyc" -delete 2>/dev/null || true
	find . -name "*.bak_*" -delete 2>/dev/null || true
	rm -rf kestrel-dashboard/dist kestrel-dashboard/node_modules 2>/dev/null || true
	@echo "  ✓ Cleaned"

# ── Help ───────────────────────────────────────────────────────────────────

help:
	@echo ""
	@echo "  KESTREL Platform — Make targets"
	@echo "  ════════════════════════════════════════════════"
	@echo ""
	@echo "  Testing"
	@echo "    make test           Run all tests"
	@echo "    make test-node      KESTREL Node parser (11)"
	@echo "    make test-server    KESTREL Server — alerts + analysis + integrations"
	@echo "    make test-cal       Calibration engine (31)"
	@echo ""
	@echo "  KESTREL dashboard (UI)"
	@echo "    make ui-build       Production build → kestrel-dashboard/dist/"
	@echo "    make ui-dev         Dev server on :5173 (hot reload)"
	@echo ""
	@echo "  KESTREL Server"
	@echo "    make server-up      Start Docker stack"
	@echo "    make server-down    Stop Docker stack"
	@echo "    make server-logs    Follow kestrel-server logs"
	@echo "    make server-rebuild Rebuild API container"
	@echo "    make server-status  Show container status"
	@echo ""
	@echo "  KESTREL Nodes"
	@echo "    make node-deploy    Print deployment instructions"
	@echo "    make node-start     Start kestrel-node service (local)"
	@echo "    make node-logs      Follow kestrel-node journal"
	@echo "    make node-status    Service status"
	@echo ""
	@echo "  Operations"
	@echo "    make healthcheck    Verify full deployment"
	@echo "    make calibrate      Print calibration usage"
	@echo "    make update         Pull + rebuild dashboard and API + restart"
	@echo "    make lint           Syntax check Python + shell"
	@echo "    make clean          Remove build artefacts"
	@echo ""
