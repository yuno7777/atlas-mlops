"""Exercise recovery in the disposable atlas-ci Docker Compose project."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

from compose_smoke import API, prepare_training, request_json

PROJECT = "atlas-ci"
ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ["docker", "compose", "--project-name", PROJECT]

# The probe runs inside the worker container. With a one-job pool and no other
# submissions, the fit child belongs to the only active Celery task.
KILL_FIT_SUPERVISOR = r"""
import os
import signal
import time
from pathlib import Path

print("Watching for a model fit", flush=True)
until = time.monotonic() + 160
while time.monotonic() < until:
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            argv = (proc / "cmdline").read_bytes().split(b"\x00")
            if argv[1:3] != [b"-m", b"app.workers.fit_worker"]:
                continue
            stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            parent = int(stat[1])
            if parent <= 1:
                continue
            os.kill(parent, signal.SIGKILL)
        except (FileNotFoundError, ProcessLookupError):
            continue
        for _ in range(60):
            try:
                if (proc / "stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            except FileNotFoundError:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Fit child kept running after its supervisor died")
        print("Killed a Celery task process and observed its fit child exit", flush=True)
        raise SystemExit(0)
    time.sleep(0.05)
raise RuntimeError("No live fit subprocess observed")
"""


def compose(*args: str) -> None:
    subprocess.run([*COMPOSE, *args], cwd=ROOT, check=True, timeout=40)  # noqa: S603


def wait_for[T](check: Callable[[], T | None], *, timeout: int, description: str) -> T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result is not None:
            return result
        time.sleep(1)
    raise AssertionError(f"Timed out waiting for {description}")


def require_ci_project() -> None:
    if os.environ.get("COMPOSE_PROJECT_NAME") != PROJECT:
        raise RuntimeError("Run only against the disposable atlas-ci Compose project")


def dependency_readiness(dependency: str, status: str) -> dict | None:
    try:
        result = request_json(3000, "/ready", expected_status=200 if status == "ok" else 503)
    except (OSError, RuntimeError):
        return None
    if any(check["name"] == dependency and check["status"] == status for check in result["checks"]):
        return result
    return None


def assert_single_recovered_model(
    headers: dict[str, str], project_id: str, job_id: str, expected_experiments: list[str]
) -> dict:
    request = partial(request_json, 3000)

    def completed_job() -> dict | None:
        state = request(f"{API}/training-jobs/{job_id}", headers=headers)
        assert state["status"] not in {"failed", "cancelled"}, state
        return state if state["status"] == "completed" else None

    recovered = wait_for(completed_job, timeout=125, description="training retry and registration")
    assert recovered["execution_attempt"] == 2, recovered
    assert (
        sorted(experiment["status"] for experiment in recovered["experiments"])
        == expected_experiments
    ), recovered
    models = request(f"{API}/models?project_id={project_id}", headers=headers)
    assert models["total"] == 1, models
    versions = request(f"{API}/models/{models['items'][0]['id']}/versions", headers=headers)
    assert len(versions) == 1, versions
    assert versions[0]["experiment_id"] in {
        experiment["id"]
        for experiment in recovered["experiments"]
        if experiment["status"] == "completed"
    }, versions
    return recovered


def main() -> None:
    require_ci_project()
    request = partial(request_json, 3000)
    assert request("/ready")["status"] == "ready"
    headers, training = prepare_training(3000)

    compose("stop", "--timeout", "5", "postgres")
    try:
        wait_for(
            lambda: dependency_readiness("database", "failed"),
            timeout=30,
            description="PostgreSQL outage",
        )
    finally:
        compose("start", "postgres")
    wait_for(
        lambda: dependency_readiness("database", "ok"),
        timeout=45,
        description="PostgreSQL recovery",
    )
    print("Atlas readiness followed the PostgreSQL outage and recovery", flush=True)

    compose("stop", "--timeout", "5", "redis")
    watcher = None
    try:
        wait_for(
            lambda: dependency_readiness("redis", "failed"), timeout=30, description="Redis outage"
        )
        payload = {
            **training,
            "register_model_name": "Recovered churn model",
            "execution_policy": {"max_attempts": 2, "timeout_seconds": 90},
        }
        job = request(
            f"{API}/training-jobs", data=payload, headers=headers, expected_status=202, timeout=75
        )
        assert job["status"] == "queued", job
        assert job["execution_attempt"] == 0, job
        print("Atlas accepted a queued job while Redis was unavailable", flush=True)
        watcher = subprocess.Popen(  # noqa: S603
            [*COMPOSE, "exec", "-T", "worker", "python", "-c", KILL_FIT_SUPERVISOR],
            cwd=ROOT,
        )
    finally:
        compose("start", "redis")
    try:
        wait_for(
            lambda: dependency_readiness("redis", "ok"), timeout=45, description="Redis recovery"
        )
        assert watcher is not None
        assert watcher.wait(timeout=170) == 0
    finally:
        if watcher is not None and watcher.poll() is None:
            watcher.kill()
            watcher.wait(timeout=10)

    assert_single_recovered_model(
        headers, training["project_id"], job["id"], ["completed", "failed"]
    )
    print("Recovered the job on attempt two and registered exactly one model version", flush=True)
    compose(
        "exec",
        "-T",
        "backend",
        "python",
        "-c",
        """
from urllib.request import urlopen
from prometheus_client.parser import text_string_to_metric_families

def samples(url):
    with urlopen(url, timeout=5) as response:
        return [
            sample
            for family in text_string_to_metric_families(response.read().decode())
            for sample in family.samples
        ]

api = samples("http://localhost:8000/metrics")
worker = samples("http://worker:9101/metrics")
assert any(
    sample.name == "atlas_training_queue_snapshot_success" and sample.value == 1
    for sample in api
)
assert sum(
    sample.value
    for sample in api + worker
    if sample.name == "atlas_training_recovery_total"
    and sample.labels == {"reason": "lease_expired", "outcome": "retry_queued"}
) == 1
print("Scraped exactly one committed lease recovery from the API and worker exporters")
""",
    )


if __name__ == "__main__":
    main()
