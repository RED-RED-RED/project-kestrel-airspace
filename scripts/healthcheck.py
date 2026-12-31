#!/usr/bin/env python3
"""
scripts/healthcheck.py
======================
Quick deployment verification. Run from anywhere on your network
to check that all components are reachable and functioning.

Usage:
    python healthcheck.py --server 192.168.1.100

Output is colour-coded: green ✓ passing, red ✗ failing.
Exits 1 if a core service fails. The deploy and update scripts run it with
--core --wait 90: only the core services, retried for up to 90 s.
"""

import argparse
import json
import os
import socket
import sys
import time
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError


RESET  = "\033[0m"
GREEN  = "\033[32m"
RED    = "\033[31m"
YELLOW = "\033[33m"
BOLD   = "\033[1m"


def ok(msg):   print(f"  {GREEN}✓{RESET} {msg}")
def fail(msg): print(f"  {RED}✗{RESET} {msg}")
def warn(msg): print(f"  {YELLOW}!{RESET} {msg}")
def head(msg): print(f"\n{BOLD}{msg}{RESET}")


API_KEY = None   # set from --api-key / KESTREL_API_KEY in main()


def check_http(url, label, expected_key=None, timeout=5):
    try:
        headers = {"Accept": "application/json"}
        if API_KEY:
            headers["X-Api-Key"] = API_KEY
        with urlopen(Request(url, headers=headers), timeout=timeout) as r:
            body = json.loads(r.read())
        if expected_key and expected_key not in body:
            fail(f"{label} — response missing '{expected_key}'")
            return False
        ok(f"{label}")
        return body
    except URLError as e:
        reason = getattr(e, "reason", e)
        if getattr(e, "code", None) == 401:
            reason = "401 Unauthorized: pass --api-key (or set KESTREL_API_KEY)"
        fail(f"{label} — {reason}")
        return False
    except (ValueError, OSError) as e:
        fail(f"{label} — {e}")
        return False


def get(url, timeout=5):
    with urlopen(url, timeout=timeout) as r:
        return r.read().decode()


def probe_core(h, args):
    """
    Try every service the stack needs. Returns [(label, error or None)].
    An open port isn't enough: the API answers while its database is down, and
    nginx while the dashboard is missing or the API is out of its reach.
    """
    def mqtt():
        socket.create_connection((h, args.mqtt_port), timeout=3).close()

    def api():
        json.loads(get(f"http://{h}:{args.api_port}/health"))

    def database():
        if json.loads(get(f"http://{h}:{args.api_port}/health")).get("db") != "ok":
            raise ValueError("the API can't reach it")

    def dashboard():
        if "kestrel" not in get(f"http://{h}:{args.http_port}/").lower():
            raise ValueError("another page is served there")

    def proxy():
        json.loads(get(f"http://{h}:{args.http_port}/health"))

    checks = [("MQTT broker (Mosquitto)", mqtt), ("API", api), ("Database (via the API)", database)]
    if not args.skip_dashboard:
        checks.append(("Dashboard page (nginx)", dashboard))
    checks.append(("API through nginx", proxy))

    results = []
    for label, check in checks:
        try:
            check()
            results.append((label, None))
        except Exception as e:
            reason = e if isinstance(e, HTTPError) else getattr(e, "reason", e)
            results.append((label, str(reason) or type(e).__name__))
    return results


def _pct(v):
    return "—" if v is None else f"{v:.0f}%"


def radio_problems(node):
    """Down/degraded radios from a node's live per-radio status."""
    out = []
    for r in node.get("radio_status") or []:
        if r.get("state") in ("down", "degraded"):
            out.append((r["state"], r.get("label", r.get("id")), r.get("error", "")))
    return out


def main():
    parser = argparse.ArgumentParser(description="KESTREL health check")
    parser.add_argument("--server", default="localhost", help="Server IP/hostname (http:// optional)")
    parser.add_argument("--api-key", default=os.environ.get("KESTREL_API_KEY"),
                        help="API key, if KESTREL_API_KEY is set on the server")
    parser.add_argument("--api-port",   type=int, default=8000)
    parser.add_argument("--http-port",  type=int, default=80)
    parser.add_argument("--mqtt-port",  type=int, default=1883)
    # No effect: the database is checked through the API. Kept for old commands.
    parser.add_argument("--db-port",    type=int, help=argparse.SUPPRESS)
    parser.add_argument("--core", action="store_true",
                        help="only check the core services, not nodes and alerts")
    parser.add_argument("--wait", type=int, default=0, metavar="SECONDS",
                        help="keep retrying the core services for this long")
    parser.add_argument("--skip-dashboard", action="store_true",
                        help="the dashboard was not built")
    args = parser.parse_args()

    global API_KEY
    API_KEY = args.api_key
    # Accept "http://1.2.3.4" or "1.2.3.4:80" as well as a bare host
    h = args.server.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0] \
        if args.server.count(":") <= 1 or "://" in args.server else args.server
    print(f"\n{BOLD}KESTREL Deployment Health Check{RESET}")
    print(f"Target server: {BOLD}{h}{RESET}")
    print("─" * 44)

    # ── Core services ──────────────────────────────────────────────────────
    head("Core services")
    deadline = time.monotonic() + args.wait
    core = probe_core(h, args)
    while any(err for _, err in core) and time.monotonic() < deadline:
        time.sleep(2)
        core = probe_core(h, args)
    for label, err in core:
        fail(f"{label} — {err}") if err else ok(label)

    if not args.core:
        check_details(f"http://{h}:{args.api_port}")

    # ── Summary ────────────────────────────────────────────────────────────
    head("Summary")
    passed = sum(1 for _, err in core if not err)
    color  = GREEN if passed == len(core) else RED
    print(f"  {color}{passed}/{len(core)} core checks passed{RESET}\n")

    if passed < len(core):
        print(f"  {YELLOW}Tip: run 'make server-logs' to check for errors{RESET}\n")
        sys.exit(1)


def check_details(base):
    """Nodes, drones and alerts, for reading. None of it decides the exit code."""
    head("API Endpoints")
    nodes_resp = check_http(f"{base}/api/nodes", "GET /api/nodes")
    if isinstance(nodes_resp, list):
        online = [n for n in nodes_resp if n.get("status") == "online"]
        ok(f"  {len(online)}/{len(nodes_resp)} nodes online")
        for node in nodes_resp:
            status = node.get("status", "unknown")
            color = GREEN if status == "online" else RED
            print(f"    {color}{'●' if status=='online' else '○'}{RESET} "
                  f"{node['node_id']} — {status} "
                  f"(CPU {_pct(node.get('cpu_pct'))} MEM {_pct(node.get('mem_pct'))})")
            if status != "online":
                continue
            probs = radio_problems(node)
            if node.get("radio_status") and not probs:
                print(f"        {GREEN}all radios running{RESET}")
            for state, label, err in probs:
                c = RED if state == "down" else YELLOW
                print(f"        {c}{state:8}{RESET} {label}{': ' + err if err else ''}")

    drones_resp = check_http(f"{base}/api/detections/tracks", "GET /api/detections/tracks")
    if isinstance(drones_resp, list):
        no_rid = [d for d in drones_resp if not d.get("has_valid_rid")]
        ok(f"  {len(drones_resp)} active drones ({len(no_rid)} with no RID)")

    alerts_resp = check_http(f"{base}/api/alerts?acknowledged=false&limit=10",
                              "GET /api/alerts (unacknowledged)")
    if isinstance(alerts_resp, list) and len(alerts_resp) > 0:
        high = [a for a in alerts_resp if a.get("level") == "high"]
        if high:
            warn(f"  {len(high)} HIGH alerts outstanding:")
            for a in high[:3]:
                print(f"    {RED}!{RESET} {a['title']}")

    check_http(f"{base}/api/analysis/stats", "GET /api/analysis/stats")


if __name__ == "__main__":
    main()
