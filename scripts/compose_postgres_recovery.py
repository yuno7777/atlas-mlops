"""Interrupt two active training stages in the disposable Linux Compose stack."""

from __future__ import annotations

import os
import selectors
import subprocess
import time
from contextlib import contextmanager
from functools import partial

from compose_recovery import (
    COMPOSE,
    ROOT,
    assert_single_recovered_model,
    compose,
    dependency_readiness,
    require_ci_project,
    wait_for,
)
from compose_smoke import API, prepare_training, request_json

PAUSE_FIT = r"""
import os
import signal
import time
from pathlib import Path

print("armed", flush=True)
until = time.monotonic() + 60
while time.monotonic() < until:
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            argv = (proc / "cmdline").read_bytes().split(b"\x00")
            if argv[1:3] != [b"-m", b"app.workers.fit_worker"]:
                continue
            pid = int(proc.name)
            os.kill(pid, signal.SIGSTOP)
        except (FileNotFoundError, ProcessLookupError):
            continue
        print(pid, flush=True)
        # The stdin pipe stays open until the host finishes the outage check.
        # Resume any surviving child when the probe is cleaned up.
        try:
            os.read(0, 1)
        finally:
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        raise SystemExit(0)
    time.sleep(0.05)
raise RuntimeError("No live fit subprocess observed")
"""

WAIT_FOR_FIT_EXIT = """
import sys
import time
from pathlib import Path

stat = Path("/proc") / sys.argv[1] / "stat"
until = time.monotonic() + 12
while time.monotonic() < until:
    try:
        if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            break
    except FileNotFoundError:
        break
    time.sleep(0.1)
else:
    raise RuntimeError("Fit child kept running after PostgreSQL stopped")
"""

BLOCK_REGISTRATION = """
import os
import sys
import time

from sqlalchemy import create_engine, text

engine = create_engine(os.environ["DATABASE_URL"])
with engine.connect() as gate, engine.connect().execution_options(isolation_level="AUTOCOMMIT") as monitor:
    gate.exec_driver_sql("LOCK TABLE model_versions IN SHARE MODE")
    holder = gate.scalar(text("SELECT pg_backend_pid()"))
    print("armed", flush=True)
    until = time.monotonic() + 60
    while time.monotonic() < until:
        blocked = monitor.scalar(text(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
            "WHERE datname = current_database() AND :holder = ANY(pg_blocking_pids(pid)) "
            "AND query LIKE 'INSERT INTO model_versions%')"
        ), {"holder": holder})
        if blocked:
            print("registration blocked", flush=True)
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("No model version insert waited on the registration lock")
    sys.stdin.buffer.read(1)
    # The host may have stopped PostgreSQL. Discard this connection without
    # sending a rollback to a server that may already have closed the socket.
    gate.invalidate()
"""


@contextmanager
def worker_probe(script: str):
    with subprocess.Popen(  # noqa: S603 - runs a fixed probe in the CI worker
        [*COMPOSE, "exec", "-T", "worker", "python", "-c", script],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        try:
            yield process
        finally:
            if process.stdin is not None:
                process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def read_probe_line(process: subprocess.Popen, *, timeout: int) -> str:
    assert process.stdout is not None
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        if not selector.select(timeout):
            raise TimeoutError("Timed out waiting for the Compose worker probe")
        line = process.stdout.readline().decode().strip()
        if not line:
            raise RuntimeError("Compose worker probe exited without signaling progress")
        return line


def exercise_postgres_outage(*, registration: bool) -> None:
    request = partial(request_json, 3000)
    headers, training = prepare_training(3000)
    stage = "registration" if registration else "fitting"
    with worker_probe(BLOCK_REGISTRATION if registration else PAUSE_FIT) as probe:
        assert read_probe_line(probe, timeout=15) == "armed"
        job = request(
            f"{API}/training-jobs",
            headers=headers,
            data={
                **training,
                "register_model_name": "Recovered churn model",
                "execution_policy": {"max_attempts": 2, "timeout_seconds": 120},
            },
            expected_status=202,
        )
        marker = read_probe_line(probe, timeout=60)
        completed_experiment = None
        if registration:
            assert marker == "registration blocked", marker
            state = request(f"{API}/training-jobs/{job['id']}", headers=headers)
            assert state["status"] == "running" and state["execution_attempt"] == 1, state
            (experiment,) = state["experiments"]
            assert experiment["status"] == "completed", experiment
            completed_experiment = experiment["id"]
        else:
            assert marker.isdecimal(), marker
        print(f"Interrupting PostgreSQL during {stage}", flush=True)
        try:
            compose("stop", "--timeout", "5", "postgres")
            wait_for(
                lambda: dependency_readiness("database", "failed"),
                timeout=25,
                description=f"PostgreSQL outage during {stage}",
            )
            if not registration:
                compose("exec", "-T", "worker", "python", "-c", WAIT_FOR_FIT_EXIT, marker)
                print("The fit subprocess exited during the outage", flush=True)
            time.sleep(int(os.environ.get("TRAINING_LEASE_SECONDS", "15")) + 2)
        finally:
            compose("start", "postgres")
    wait_for(
        lambda: dependency_readiness("database", "ok"),
        timeout=45,
        description=f"PostgreSQL recovery after {stage}",
    )
    recovered = assert_single_recovered_model(
        headers,
        training["project_id"],
        job["id"],
        ["completed"] if registration else ["completed", "failed"],
    )
    if completed_experiment is not None:
        assert recovered["experiments"][0]["id"] == completed_experiment, recovered
    print(
        f"Recovered from PostgreSQL loss during {stage} and registered one model version",
        flush=True,
    )


if __name__ == "__main__":
    require_ci_project()
    exercise_postgres_outage(registration=False)
    exercise_postgres_outage(registration=True)
