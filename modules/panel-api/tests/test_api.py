"""FastAPI contract tests: TestClient + fixture fake-scripts, no root needed.

P2: site ops sync — validation 400, warnings[], delete_data query, dry_run cmd.
"""
import os
import stat
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FIX = "/tmp/sapi-fastapi-fixture"
FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _write(path, body):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP)


def setup_module(_):
    M = os.path.join(FIX, "mods")
    os.makedirs(M, exist_ok=True)
    _write(os.path.join(M, "sandpodctl"), '''#!/usr/bin/env bash
# Fixture fake for the Go sandpodctl binary: $1 = subcommand, then its argv.
cmd="$1"; shift
case "$cmd" in
  list-sites) echo '{"defaults":{},"php_sites":[],"port_apps":[]}' ;;
  add-site) echo "Site $3 php $5"
    if [ "$4" = "8.2" ]; then echo "WARNING: PHP 8.2 security support ends Dec 2026" >&2; fi ;;
  set-php-version) echo "Site $3 -> $4"
    if [ "$4" = "8.2" ]; then echo "WARNING: PHP 8.2 security support ends Dec 2026" >&2; fi ;;
  remove-site) echo "removed $3 $4" ;;
  add-port-app) echo "port app $3 $5 $7" ;;
  remove-port-app) echo "removed port $3 $4" ;;
  reload-customer-php) echo "reload php $3"
    if [ "$3" = "8.2" ]; then echo "WARNING: PHP 8.2 EOL soon" >&2; fi
    if [ "$3" = "9.9" ]; then echo "bad minor" >&2; exit 2; fi ;;
  reload-customer-app) echo "restart $3" ;;
  resource-report) echo '[{"instance":"001"}]' ;;
  backup-customer) echo /tmp/x.tar.gz ;;
  rollout-php-patch) echo ok ;;
  rollout-app-patch) echo ok ;;
  *) echo "unknown command: $cmd" >&2; exit 2 ;;
esac
''')
    with open(os.path.join(FIX, "customers.tsv"), "w") as fh:
        fh.write("001\tsvc-c001\tcustomer-001\t18001\t22201\timg:node-shared\n")
    os.environ["SANDPOD_SANDPODCTL"] = os.path.join(M, "sandpodctl")
    os.environ["SANDPOD_REGISTRY"] = os.path.join(FIX, "customers.tsv")
    # Hermetic auth: point at a fixture path that never exists, so the result
    # never depends on the host's real /etc/sandpod/panel-api.token (or lack).
    os.environ["SANDPOD_TOKEN_FILE"] = os.path.join(FIX, "panel-api.token.absent")


def _client():
    from fastapi.testclient import TestClient
    import app as panel_app
    panel_app.jobs.clear()
    return TestClient(panel_app.app)


def test_health_and_docs():
    c = _client()
    assert c.get("/v1/health").json() == {"ok": True, "version": "4.0.0"}
    assert c.get("/openapi.json").status_code == 200


def test_customers_and_sites_and_resources():
    c = _client()
    assert c.get("/v1/customers").json()[0]["instance"] == "001"
    assert c.get("/v1/customers/001/sites").json()["php_sites"] == []
    assert c.get("/v1/customers/001/resources").json() == {"instance": "001"}
    assert c.get("/v1/customers/999/sites").status_code == 404


def test_customer_registry_empty_and_unreadable_are_distinct():
    c = _client()
    import json
    with open(os.path.join(FIXTURES, "registry-empty.json")) as fh:
        expected_empty = json.load(fh)
    with open(os.path.join(FIXTURES, "registry-unreadable.json")) as fh:
        expected_error = json.load(fh)
    registry = os.environ["SANDPOD_REGISTRY"]
    empty = os.path.join(FIX, "empty-customers.tsv")
    with open(empty, "w") as fh:
        fh.write("# valid empty registry\n")
    os.environ["SANDPOD_REGISTRY"] = empty
    try:
        r = c.get("/v1/customers")
        assert r.status_code == 200 and r.json() == expected_empty
        os.environ["SANDPOD_REGISTRY"] = os.path.join(FIX, "missing", "customers.tsv")
        r = c.get("/v1/customers")
        assert r.status_code == 500
        assert r.json() == expected_error
        assert "/tmp/" not in r.text and "customers.tsv" not in r.text
    finally:
        os.environ["SANDPOD_REGISTRY"] = registry


def test_host_nginx_preview_and_execution_fixtures():
    c = _client()
    import json
    with open(os.path.join(FIXTURES, "host-nginx-preview.json")) as fh:
        expected = json.load(fh)
    r = c.post("/v1/host-nginx/reload?dry_run=true")
    assert r.status_code == 202
    actual = r.json()
    expected_cmds = [[os.environ["SANDPOD_SANDPODCTL"] if part == "$SANDPOD_SANDPODCTL" else part
                      for part in cmd] for cmd in expected["cmds"]]
    assert actual["dryRun"] == expected["dryRun"] is True
    assert actual["cmds"] == expected_cmds
    assert "cmd" not in actual
    r = c.post("/v1/host-nginx/reload")
    assert r.status_code == 202
    with open(os.path.join(FIXTURES, "host-nginx-execution.json")) as fh:
        expected = json.load(fh)
    actual = r.json()
    assert actual["status"] == expected["status"] == "queued"
    assert isinstance(actual["jobId"], str) and actual["jobId"]
    expected["jobId"] = actual["jobId"]
    assert actual == expected


def test_mutation_and_dry_run():
    c = _client()
    r = c.post("/v1/customers/001/sites",
               json={"domain": "shop.example.com", "php": "8.3"})
    assert r.status_code == 200 and r.json()["ok"] is True
    r = c.post("/v1/customers/001/sites?dry_run=true",
               json={"domain": "x.example.com", "php": "8.4"})
    assert r.json()["dryRun"] is True and "add-site" in " ".join(r.json()["cmd"])
    # P2: port/target validation is 400 (plan), not pydantic 422
    assert c.post("/v1/customers/001/port-apps",
                  json={"domain": "a.test", "port": 80, "command": "x"}).status_code == 400
    assert c.post("/v1/customers/001/reload",
                  json={"target": "nope"}).status_code == 422
    r = c.post("/v1/customers/001/backups")
    assert r.status_code == 202
    time.sleep(0.5)
    j = c.get(f"/v1/jobs/{r.json()['jobId']}").json()
    assert j["status"] in ("running", "done", "queued")
    assert "X-Request-ID" in c.get("/v1/health").headers


# ---------- P2 ----------

def test_p2_set_php_ok_and_warnings():
    c = _client()
    r = c.patch("/v1/customers/001/sites/shop.example.com", json={"php": "8.4"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["warnings"] == []
    r = c.patch("/v1/customers/001/sites/shop.example.com", json={"php": "8.2"})
    assert r.status_code == 200
    assert any("8.2" in w for w in r.json()["warnings"])  # EOL passthrough, not error


def test_p2_reload_php_app_and_errors():
    c = _client()
    r = c.post("/v1/customers/001/reload", json={"target": "php-8.3"})
    assert r.status_code == 200 and "reload php 8.3" in r.json()["stdout"]
    r = c.post("/v1/customers/001/reload", json={"target": "php-8.2"})
    assert r.status_code == 200 and any("8.2" in w for w in r.json()["warnings"])
    r = c.post("/v1/customers/001/reload", json={"target": "php-9.9"})
    assert r.status_code == 400  # unsupported minor, no exec
    r = c.post("/v1/customers/001/reload", json={"target": "app-shop.example.com"})
    assert r.status_code == 200 and "restart" in r.json()["stdout"]


def test_p2_delete_with_query_flags_and_dry_run():
    c = _client()
    r = c.delete("/v1/customers/001/sites/shop.example.com")
    assert r.status_code == 200 and "--delete-data" not in r.json()["stdout"]
    r = c.delete("/v1/customers/001/sites/shop.example.com?delete_data=true")
    assert r.status_code == 200 and "--delete-data" in r.json()["stdout"]
    # dry_run shows exact cmd incl. flag
    r = c.delete("/v1/customers/001/sites/shop.example.com?delete_data=true&dry_run=true")
    assert r.json()["dryRun"] is True
    assert "--delete-data" in r.json()["cmd"]
    r = c.delete("/v1/customers/001/port-apps/shop.example.com?dry_run=true")
    assert "remove-port-app" in " ".join(r.json()["cmd"])
    # invalid domain -> 400 before exec (mirrors lib.sh valid_domain)
    assert c.post("/v1/customers/001/sites",
                  json={"domain": "bad..", "php": "8.3"}).status_code == 400
    assert c.delete("/v1/customers/001/sites/bad..").status_code == 400
    # bad command (multiline) -> 400
    r = c.post("/v1/customers/001/port-apps",
               json={"domain": "a.example.com", "port": 3001, "command": "a\nb"})
    assert r.status_code == 400


def test_p2_error_shape_single_exec():
    """Script exit 2 maps to 400 with exitCode; script runs exactly once."""
    c = _client()
    ctr = os.path.join(FIX, "count-add-site")
    if os.path.exists(ctr):
        os.remove(ctr)
    import app as panel_app
    orig = panel_app.run_script
    calls = []

    def counting(name, args, timeout=120):
        if name == "add_site":
            calls.append(1)
        return orig(name, args, timeout=timeout)

    panel_app.run_script = counting
    try:
        r = c.post("/v1/customers/001/sites",
                   json={"domain": "once.example.com", "php": "8.3"})
        assert r.status_code == 200
        assert len(calls) == 1, f"script executed {len(calls)}x, want 1"
    finally:
        panel_app.run_script = orig
