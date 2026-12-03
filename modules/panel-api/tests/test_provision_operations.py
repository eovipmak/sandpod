"""Provisioning deduplication and durable, output-free outcomes."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sqlite3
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
RESUMABLE_PAYLOAD = dict(PAYLOAD, serviceUser="customer102", image="localhost/sandpod:test")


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
    monkeypatch.delenv("SANDPOD_RESUMABLE_PROVISION", raising=False)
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


def test_resumable_provision_retries_transient_failure_under_the_same_key(provider, monkeypatch, tmp_path):
    client, app = provider
    monkeypatch.setenv("SANDPOD_RESUMABLE_PROVISION", "1")
    calls = []

    def run(script, args, *, timeout, lock_fd):
        os.fstat(lock_fd)
        calls.append((script, args))
        return (1 if len(calls) == 1 else 0), "", ""

    monkeypatch.setattr(app.jobs, "run_script", run)
    first = submit(client, payload=RESUMABLE_PAYLOAD).json()["jobId"]
    assert wait_job(client, first)["status"] == "failed"
    assert outcome(client).json() == {"status": "retryable", "jobId": first}
    assert submit(client, payload=dict(RESUMABLE_PAYLOAD, image="localhost/other:test")).status_code == 409
    assert submit(client, OTHER_KEY, dict(RESUMABLE_PAYLOAD, instance="103", webPort=18103,
                                          sshPort=22103)).status_code == 409

    with ThreadPoolExecutor(max_workers=4) as pool:
        response = list(pool.map(lambda _: submit(client, payload=RESUMABLE_PAYLOAD), range(4)))
    assert {attempt.status_code for attempt in response} == {202}
    job_ids = {attempt.json()["jobId"] for attempt in response}
    assert len(job_ids) == 1
    second = job_ids.pop()
    assert second != first and wait_job(client, second)["status"] == "done"
    assert outcome(client).json() == {"status": "done", "jobId": second}
    assert submit(client, payload=RESUMABLE_PAYLOAD).json()["jobId"] == second
    assert calls[0] == calls[1]
    assert len(calls) == 2
    assert calls[0][1][-4:] == ["--operation-key", KEY, "--registry", str(tmp_path / "customers.tsv")]


def test_interrupted_resumable_record_waits_for_inherited_lock(provider, monkeypatch, tmp_path):
    client, app = provider
    monkeypatch.setenv("SANDPOD_RESUMABLE_PROVISION", "1")
    import provision_ledger

    ledger = app.provision_ledger()
    argv = ["102", "--service-user", "customer102", "--web-port", "18102", "--ssh-port", "22102",
            "--image", "localhost/sandpod:test", "--operation-key", KEY, "--registry", str(tmp_path / "customers.tsv")]
    fingerprint = hashlib.sha256(json.dumps(argv, separators=(",", ":")).encode()).hexdigest()
    first = "ab" * 6
    with ledger.execution_lock("102") as lock:
        assert ledger.claim(KEY, fingerprint, "102", 18102, 22102, first,
                            service_user="customer102", resumable=True)
        child_lock = os.dup(lock)
    monkeypatch.setattr(provision_ledger, "PROCESS_ID", "restarted-process")
    try:
        assert outcome(client).json() == {"status": "pending", "jobId": first}
        assert submit(client, payload=RESUMABLE_PAYLOAD).json()["jobId"] == first
    finally:
        os.close(child_lock)
    assert outcome(client).json() == {"status": "retryable", "jobId": first}

    def run(script, args, *, timeout, lock_fd):
        assert args == argv
        return 0, "", ""

    monkeypatch.setattr(app.jobs, "run_script", run)
    # A registry entry emitted before the old provider exited is validated by
    # the CLI's own ownership check instead of initial API admission checks.
    (tmp_path / "customers.tsv").write_text("102\tcustomer102\tcustomer102\t18102\t22102\tlocalhost/sandpod:test\n")
    second = submit(client, payload=RESUMABLE_PAYLOAD).json()["jobId"]
    assert second != first and wait_job(client, second)["status"] == "done"
    ledger.finish(KEY, first, 0, resumable=True)
    assert outcome(client).json() == {"status": "done", "jobId": second}


def test_resumable_ownership_conflict_is_terminal(provider, monkeypatch):
    client, app = provider
    monkeypatch.setenv("SANDPOD_RESUMABLE_PROVISION", "1")
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return 2, "", "ownership conflict"

    monkeypatch.setattr(app.jobs, "run_script", run)
    first = submit(client, payload=RESUMABLE_PAYLOAD).json()["jobId"]
    assert wait_job(client, first)["status"] == "failed"
    assert outcome(client).json() == {"status": "conflict", "jobId": first}
    assert submit(client, payload=RESUMABLE_PAYLOAD).json()["jobId"] == first
    assert len(calls) == 1


def test_old_ledger_migration_never_replays_an_unsafe_interruption(provider, monkeypatch, tmp_path):
    client, _ = provider
    monkeypatch.setenv("SANDPOD_RESUMABLE_PROVISION", "1")
    argv = ["102", "--service-user", "customer102", "--web-port", "18102", "--ssh-port", "22102",
            "--image", "localhost/sandpod:test"]
    fingerprint = hashlib.sha256(json.dumps(argv, separators=(",", ":")).encode()).hexdigest()
    with sqlite3.connect(tmp_path / "operations.sqlite3") as db:
        db.execute("""CREATE TABLE provision_operations (
            operation_id TEXT PRIMARY KEY, request_hash TEXT NOT NULL, instance TEXT NOT NULL,
            web_port INTEGER, ssh_port INTEGER, job_id TEXT NOT NULL UNIQUE, process_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'done', 'failed', 'unknown'))
        )""")
        db.execute("INSERT INTO provision_operations VALUES (?, ?, '102', 18102, 22102, ?, 'old-process', 'pending')",
                   (KEY, fingerprint, "ab" * 6))
    assert outcome(client).json() == {"status": "unknown", "jobId": "ab" * 6}
    assert submit(client, payload=RESUMABLE_PAYLOAD).status_code == 409
