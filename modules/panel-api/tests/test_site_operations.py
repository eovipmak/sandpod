"""Safe replay and durable status for keyed PHP site writes."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import json
import subprocess
import sys
import threading

from fastapi.testclient import TestClient
import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
KEY = "c" * 32
OTHER_KEY = "d" * 32
SITE = "/v1/customers/071/sites"
DOMAIN = "pilot.test"
ROOT = "/srv/customer/public_html"
AUTH = {"Authorization": "Bearer fixture-token"}
PAYLOAD = {"domain": DOMAIN, "php": "8.5", "primary": True}
BACKEND = {"8.3": "127.0.0.1:9000", "8.5": "127.0.0.1:9085", "8.6": "127.0.0.1:9086"}


class Backend:
    def __init__(self):
        self.sites = {}
        self.apps = []
        self.writes = []
        self.failure = None
        self.entered = threading.Event()
        self.resume = None

    def run(self, name, args, *, lock_fd=None):
        if name == "list_sites":
            return 0, json.dumps({"php_sites": list(self.sites.values()), "port_apps": self.apps}), ""
        assert lock_fd is not None
        self.writes.append(name)
        self.entered.set()
        if self.resume is not None:
            assert self.resume.wait(timeout=5)
        domain = args[2]
        root = ROOT if name == "add_site" else self.sites[domain]["root"]
        if self.failure == "before":
            return 1, "", "backend interrupted before write"
        if self.failure == "partial":
            self.sites[domain] = {"domain": domain, "root": root, "backend": None}
            return 1, "", "backend interrupted before setting PHP mapping"
        minor = args[4] if name == "add_site" else args[3]
        self.sites[domain] = {"domain": domain, "root": root, "backend": BACKEND[minor]}
        return 0, "performed site mutation", ""


@pytest.fixture
def provider(tmp_path, monkeypatch):
    import app

    token = tmp_path / "token"
    token.write_text("fixture-token\n")
    token.chmod(0o600)
    registry = tmp_path / "customers.tsv"
    registry.write_text("071\tsvc-test\tcustomer-071\t18771\t22771\timage\n")
    monkeypatch.setenv("SANDPOD_TOKEN_FILE", str(token))
    monkeypatch.setenv("SANDPOD_REQUIRE_AUTH", "1")
    monkeypatch.setenv("SANDPOD_REGISTRY", str(registry))
    monkeypatch.setenv("SANDPOD_PROVISION_DB", str(tmp_path / "operations.sqlite3"))
    monkeypatch.setattr(app, "pwd", SimpleNamespace(getpwnam=lambda user: SimpleNamespace(pw_dir=tmp_path)))
    backend = Backend()
    monkeypatch.setattr(app, "run_script", backend.run)
    with TestClient(app.app, headers=AUTH) as client:
        yield client, backend


def status(client, key=KEY):
    return client.get(f"/v1/site-operations/{key}")


def add(client, key=KEY, payload=PAYLOAD):
    return client.post(SITE, headers={"Idempotency-Key": key}, json=payload)


def change(client, key=KEY, php="8.6"):
    return client.patch(f"{SITE}/{DOMAIN}", headers={"Idempotency-Key": key}, json={"php": php})


def test_authenticated_capability_and_failed_store(provider, monkeypatch, tmp_path):
    client, backend = provider
    import app

    assert status(TestClient(app.app)).status_code == 401
    assert status(client, "not-a-key").status_code == 400
    missing = status(client)
    assert missing.status_code == 404
    assert missing.json() == {"detail": {"error": "unknown site operation"}}
    preview = client.post(SITE + "?dry_run=true", headers={"Idempotency-Key": KEY}, json=PAYLOAD)
    assert preview.json()["dryRun"] and status(client).status_code == 404
    monkeypatch.delenv("SANDPOD_PROVISION_DB")
    assert status(client).status_code == add(client).status_code == 503
    monkeypatch.setenv("SANDPOD_PROVISION_DB", str(tmp_path / "absent" / "operations.sqlite3"))
    assert status(client).status_code == add(client).status_code == 503
    assert backend.writes == []


def test_add_recovers_partial_write_and_does_not_repeat_completed_mutation(provider):
    client, backend = provider
    backend.failure = "partial"
    assert add(client).status_code == 503
    assert status(client).json() == {"status": "pending"}
    assert add(client, OTHER_KEY).status_code == 409
    assert add(client, payload=dict(PAYLOAD, php="8.6")).status_code == 409
    backend.failure = None

    import app
    with TestClient(app.app, headers=AUTH) as restarted:
        assert add(restarted).status_code == 200
        assert status(restarted).json() == {"status": "done"}
        assert add(restarted).json()["ok"] is True
        assert add(restarted, OTHER_KEY).status_code == 409
    assert backend.writes == ["add_site", "add_site"]
    assert backend.sites[DOMAIN]["backend"] == BACKEND["8.5"]


def test_php_change_retries_old_mapping_and_refuses_unrelated_change(provider):
    client, backend = provider
    assert change(client).status_code == 409
    assert status(client).status_code == 404
    backend.sites[DOMAIN] = {"domain": DOMAIN, "root": ROOT, "backend": BACKEND["8.3"]}
    backend.failure = "before"
    assert change(client).status_code == 503
    assert status(client).json() == {"status": "pending"}

    backend.sites[DOMAIN]["backend"] = BACKEND["8.5"]
    assert change(client).status_code == 409
    backend.sites[DOMAIN]["backend"] = BACKEND["8.3"]
    backend.failure = None
    assert change(client).status_code == 200
    assert status(client).json() == {"status": "done"}
    assert change(client).status_code == 200
    assert add(client).status_code == 409
    assert backend.writes == ["set_php", "set_php"]
    assert backend.sites[DOMAIN]["backend"] == BACKEND["8.6"]


def test_port_app_routes_and_orphan_supervisor_files_are_never_converted(provider, tmp_path):
    client, backend = provider
    backend.apps = [{"domain": DOMAIN}]
    assert add(client).status_code == 409
    backend.apps = []
    orphan = tmp_path / "config" / "supervisor" / f"{DOMAIN}.conf"
    orphan.parent.mkdir(parents=True)
    orphan.write_text("[program:pilot]")
    assert add(client).status_code == 409
    assert orphan.read_text() == "[program:pilot]"
    assert backend.writes == []


def test_inflight_command_blocks_keyed_and_legacy_writes_for_customer(provider):
    client, backend = provider
    backend.resume = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        inflight = pool.submit(add, client)
        try:
            assert backend.entered.wait(timeout=5)
            assert status(client).json() == {"status": "pending"}
            assert add(client).status_code == 503
            assert client.post(SITE, json=dict(PAYLOAD, domain="other.test")).status_code == 503
        finally:
            backend.resume.set()
        assert inflight.result(timeout=5).status_code == 200
    assert add(client).status_code == 200
    assert backend.writes == ["add_site"]


def test_inherited_lock_survives_closing_api_descriptor(tmp_path):
    from site_ledger import site_lock

    path = str(tmp_path / "operations.sqlite3")
    with site_lock(path, "customer") as lock:
        process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                   stdin=subprocess.PIPE, pass_fds=(lock,))
    try:
        with pytest.raises(BlockingIOError), site_lock(path, "customer"):
            pytest.fail("site lock finished before its subprocess")
    finally:
        process.communicate(timeout=5)
    with site_lock(path, "customer"):
        pass
