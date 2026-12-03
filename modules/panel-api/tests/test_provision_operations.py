"""Provisioning deduplication and durable, output-free outcomes."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import threading
import time

from fastapi.testclient import TestClient
import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
KEY = "a" * 32
OTHER_KEY = "b" * 32
AUTH = {"Authorization": "Bearer fixture-token"}
PAYLOAD = {"instance": "102", "webPort": 18102, "sshPort": 22102}


@pytest.fixture
def provider(tmp_path, monkeypatch):
    import app

    token = tmp_path / "token"
    token.write_text("fixture-token\n")
    token.chmod(0o600)
    registry = tmp_path / "customers.tsv"
    registry.touch()
    monkeypatch.setenv("SANDPOD_TOKEN_FILE", str(token))
    monkeypatch.setenv("SANDPOD_REQUIRE_AUTH", "1")
    monkeypatch.setenv("SANDPOD_REGISTRY", str(registry))
    monkeypatch.setenv("SANDPOD_PROVISION_DB", str(tmp_path / "operations.sqlite3"))
    app.jobs.clear()
    with TestClient(app.app, headers=AUTH) as client:
        yield client, app
    app.jobs.clear()


def submit(client, key=KEY, payload=PAYLOAD):
    return client.post("/v1/customers", headers={"Idempotency-Key": key}, json=payload)


def outcome(client, key=KEY):
    return client.get(f"/v1/provision-operations/{key}")


def wait_job(client, job_id):
    for _ in range(100):
        result = client.get(f"/v1/jobs/{job_id}").json()
        if result.get("status") in ("done", "failed"):
            return result
        time.sleep(0.01)
    pytest.fail("script did not finish")


def test_concurrent_replays_and_durable_completion(provider, monkeypatch, tmp_path):
    client, app = provider
    calls = []

    def run(script, args, *, timeout):
        calls.append((script, args))
        return 0, "private stdout", "private stderr"

    monkeypatch.setattr(app.jobs, "run_script", run)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: submit(client), range(4)))
    assert {response.status_code for response in responses} == {202}
    job_ids = {response.json()["jobId"] for response in responses}
    assert len(job_ids) == 1
    job_id = job_ids.pop()
    assert wait_job(client, job_id)["status"] == "done"
    assert len(calls) == 1

    app.jobs.clear()
    import provision_ledger
    monkeypatch.setattr(provision_ledger, "PROCESS_ID", "restarted-process")
    assert client.get(f"/v1/jobs/{job_id}").status_code == 404
    assert outcome(client).json() == {"status": "done", "jobId": job_id}
    assert submit(client).json()["jobId"] == job_id
    assert submit(client, payload=dict(PAYLOAD, webPort=18103)).status_code == 409
    assert len(calls) == 1
    assert (tmp_path / "operations.sqlite3").stat().st_mode & 0o777 == 0o600
    assert b"private stdout" not in (tmp_path / "operations.sqlite3").read_bytes()


def test_interrupted_operation_is_unknown_and_retains_allocations(provider, monkeypatch):
    client, app = provider
    release = threading.Event()

    def run(script, args, *, timeout):
        release.wait(timeout=2)
        return 0, "", ""

    monkeypatch.setattr(app.jobs, "run_script", run)
    job_id = submit(client).json()["jobId"]
    try:
        assert outcome(client).json() == {"status": "pending", "jobId": job_id}
        assert submit(client, OTHER_KEY, dict(PAYLOAD, instance="103")).status_code == 409
        assert outcome(client, OTHER_KEY).json() == {"detail": {"error": "unknown provision operation"}}

        import provision_ledger
        monkeypatch.setattr(provision_ledger, "PROCESS_ID", "restarted-process")
        assert outcome(client).json() == {"status": "unknown", "jobId": job_id}
        assert submit(client).status_code == 409
    finally:
        release.set()
        wait_job(client, job_id)
    # Even after its daemon-local job entry is gone, a different key cannot
    # take over the failed or indeterminate allocation.
    app.jobs.clear()
    assert submit(client, OTHER_KEY, dict(PAYLOAD, instance="103")).status_code == 409


def test_failed_operation_and_admission_rejection_are_distinct(provider, monkeypatch):
    client, app = provider
    monkeypatch.setattr(app.jobs, "run_script", lambda *args, **kwargs: (2, "", "failed"))
    monkeypatch.setattr(app.jobs, "_MAX_CONCURRENT", 0)
    assert submit(client).status_code == 409
    missing = outcome(client)
    assert missing.status_code == 404
    assert missing.json() == {"detail": {"error": "unknown provision operation"}}
    monkeypatch.setattr(app.jobs, "_MAX_CONCURRENT", 10)
    accepted = submit(client)
    assert accepted.status_code == 202
    job_id = accepted.json()["jobId"]
    assert wait_job(client, job_id)["status"] == "failed"
    assert outcome(client).json() == {"status": "failed", "jobId": job_id}


def test_get_requires_auth_and_unavailable_ledger_never_looks_empty(provider, monkeypatch, tmp_path):
    client, app = provider
    assert outcome(TestClient(app.app)).status_code == 401
    assert outcome(client, "malformed").status_code == 400
    assert submit(client, "malformed").status_code == 400
    preview = client.post("/v1/customers?dry_run=true", headers={"Idempotency-Key": KEY}, json=PAYLOAD)
    assert preview.status_code == 202 and preview.json()["dryRun"]
    assert outcome(client).status_code == 404
    monkeypatch.delenv("SANDPOD_PROVISION_DB")
    assert outcome(client).status_code == 503
    assert submit(client).status_code == 503
    monkeypatch.setenv("SANDPOD_PROVISION_DB", str(tmp_path / "missing-directory" / "operations.sqlite3"))
    assert outcome(client).status_code == 503
    assert submit(client).status_code == 503
