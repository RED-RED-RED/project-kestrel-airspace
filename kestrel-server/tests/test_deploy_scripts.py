"""
The deploy, update and health check scripts, run for real against stand-ins for
docker, npm and the services. They must not report success for a broken stack.
"""

import http.server
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not SCRIPTS.is_dir(), reason="needs bash and the whole repo")

HEALTHY = {
    "api /health": (200, '{"status": "ok", "db": "ok"}'),
    "web /": (200, "<title>KESTREL</title>"),
    "web /health": (200, '{"status": "ok", "db": "ok"}'),
}


# ── healthcheck.py ────────────────────────────────────────────────────────

@pytest.fixture
def stack():
    """Fake API, nginx and broker. Change `answers` to break one."""
    answers, servers, ports = dict(HEALTHY), [], {}

    def serve(name):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, body = answers.get(f"{name} {self.path}", (404, ""))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        ports[name] = srv.server_port

    serve("api")
    serve("web")
    broker = socket.create_server(("127.0.0.1", 0))
    ports["mqtt"] = broker.getsockname()[1]

    def check(*extra):
        return subprocess.run(
            [sys.executable, SCRIPTS / "healthcheck.py", "--server", "127.0.0.1", "--core",
             "--api-port", str(ports["api"]), "--http-port", str(ports["web"]),
             "--mqtt-port", str(ports["mqtt"]), *extra],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
            env={**os.environ, "no_proxy": "*", "PYTHONIOENCODING": "utf-8"})

    check.answers, check.ports = answers, ports
    yield check
    broker.close()
    for s in servers:
        s.shutdown()
        s.server_close()


def test_healthy_stack_passes(stack):
    r = stack()
    assert r.returncode == 0, r.stdout
    assert "5/5" in r.stdout


@pytest.mark.parametrize("what, answer, failed", [
    ("api /health", (500, ""), "API"),
    ("api /health", (200, '{"status": "ok", "db": "error"}'), "Database (via the API)"),
    ("web /", (403, ""), "Dashboard page (nginx)"),
    ("web /", (200, "Welcome to nginx!"), "Dashboard page (nginx)"),
    ("web /health", (502, ""), "API through nginx"),
])
def test_one_broken_service_fails(stack, what, answer, failed):
    stack.answers[what] = answer
    r = stack()
    assert r.returncode == 1
    assert f"✗\033[0m {failed} — " in r.stdout


def test_missing_broker_fails(stack):
    with socket.socket() as s:                  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        stack.ports["mqtt"] = s.getsockname()[1]
        assert stack().returncode == 1


def test_waits_for_a_slow_start(stack):
    stack.answers["api /health"] = (503, "")
    threading.Timer(1, stack.answers.update, [HEALTHY]).start()
    assert stack("--wait", "30").returncode == 0


def test_dashboard_can_be_left_out(stack):
    stack.answers["web /"] = (403, "")
    assert stack("--skip-dashboard").returncode == 0


# ── update.sh, deploy-kestrel-server.sh ───────────────────────────────────

LOCK = "kestrel-dashboard/package-lock.json"


def git(where, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=where, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def machine(tmp_path):
    """A clone of a small repo, one commit behind, with the tools stubbed."""
    origin, clone, bin_ = tmp_path / "origin", tmp_path / "clone", tmp_path / "bin"
    shutil.copytree(SCRIPTS, origin / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    for path, text in {
        LOCK: "lock 1\n", "kestrel-dashboard/package.json": "{}\n",
        "kestrel-server/main.py": "", "kestrel-server/docker/docker-compose.yml": "",
        "kestrel-node/requirements.txt": "",
        ".gitignore": "dist/\n.env*\nDEPLOYMENT.md\nmosquitto_passwd\n/venv/\n",
    }.items():
        (origin / path).parent.mkdir(parents=True, exist_ok=True)
        (origin / path).write_text(text)
    git(origin, "init", "-q", "-b", "main")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "one")
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    (origin / LOCK).write_text("lock 2\n")
    git(origin, "commit", "-qam", "two")

    bin_.mkdir()
    calls = tmp_path / "calls"
    def stub(path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'#!/bin/bash\necho "$(basename "$0") $*" >> "{calls}"\n{body}\n')
        path.chmod(0o755)
    stub(bin_ / "docker", 'case "$1" in run) echo rid:hash;; --version) echo "Docker version 27.0.0";; esac')
    stub(bin_ / "npm", '[[ "$1" == install ]] && echo rewritten >> package-lock.json\n'
                       '[[ "$*" == "run build" ]] && { mkdir -p dist; touch dist/index.html; }\nexit 0')
    stub(bin_ / "python3", f'[[ "$1" == *healthcheck.py ]] && exit "${{HEALTH_RC:-0}}"\nexec "{sys.executable}" "$@"')
    stub(bin_ / "systemctl", '[[ "$1" == is-active ]] && exit "${ACTIVE_RC:-0}"\nexit 0')
    for name in ("sleep", "clear", "node", "mosquitto_passwd"):
        stub(bin_ / name, '[[ "$(basename "$0")" == mosquitto_passwd ]] && echo rid:hash > "$3"\nexit 0')
    stub(clone / "venv/bin/pip", "exit 0")

    def run(*args, **env):
        r = subprocess.run(["bash", *args], cwd=clone, capture_output=True, text=True,
                           encoding="utf-8", timeout=60,
                           env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", **env})
        r.out = r.stdout + r.stderr
        return r

    run.clone, run.origin, run.calls = clone, origin, calls
    return run


def test_update_succeeds_and_leaves_the_checkout_clean(machine):
    r = machine("scripts/update.sh", "server")
    assert r.returncode == 0, r.out
    assert "Server updated to" in r.out
    assert "npm ci" in machine.calls.read_text()
    assert git(machine.clone, "status", "--porcelain") == ""


def test_update_gets_past_a_lock_file_npm_rewrote(machine):
    (machine.clone / LOCK).write_text("rewritten by npm install\n")
    r = machine("scripts/update.sh", "server")
    assert r.returncode == 0, r.out
    assert (machine.clone / LOCK).read_text() == "lock 2\n"


def test_update_still_stops_at_other_local_changes(machine):
    (machine.origin / "kestrel-server/main.py").write_text("new\n")
    git(machine.origin, "commit", "-qam", "three")
    (machine.clone / "kestrel-server/main.py").write_text("mine\n")
    r = machine("scripts/update.sh", "server")
    assert r.returncode == 1
    assert (machine.clone / "kestrel-server/main.py").read_text() == "mine\n"


def test_update_fails_when_the_stack_does(machine):
    r = machine("scripts/update.sh", "server", HEALTH_RC="1")
    assert r.returncode == 1
    assert "not fully working" in r.out
    assert "Server updated to" not in r.out


@pytest.mark.parametrize("active_rc, ok", [("0", True), ("3", False)])
def test_node_update_reports_whether_the_service_runs(machine, active_rc, ok):
    if os.geteuid() != 0:
        pytest.skip("update.sh node needs root")
    r = machine("scripts/update.sh", "node", ACTIVE_RC=active_rc)
    assert (r.returncode == 0) is ok, r.out
    assert ("Node updated to" in r.out) is ok


@pytest.mark.parametrize("health_rc, ok", [("0", True), ("1", False)])
def test_deploy_only_claims_success_for_a_working_stack(machine, health_rc, ok):
    r = machine("scripts/deploy-kestrel-server.sh", "--unattended", "--skip-docker",
                "--db-password", "db", "--mqtt-password", "mq", HEALTH_RC=health_rc)
    assert (r.returncode == 0) is ok, r.out
    assert ("Deployment Complete!" in r.out) is ok
    assert "| Database | ridmesh | db |" in (machine.clone / "DEPLOYMENT.md").read_text()
    assert git(machine.clone, "status", "--porcelain") == ""
