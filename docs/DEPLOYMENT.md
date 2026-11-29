# Deployment runbook

## Local Compose

Use Docker Engine or Desktop with Compose v2.24.4 or newer. Allow roughly 5 GB of container memory for the full stack. For a low-resource workstation, use the SQLite quickstart in the [README](../README.md).

```bash
cp .env.example .env
# Set a different random hex value for SECRET_KEY and POSTGRES_PASSWORD.
CODE_REVISION=$(git rev-parse HEAD) docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8000/ready
python3 scripts/compose_smoke.py
```

Compose binds the UI, API, MLflow, PostgreSQL, and Redis host ports to loopback. The smoke check uses the UI proxy on port 3000 and creates a test account. The production overlay unpublishes those ports and exposes Caddy on TCP 80 and 443, plus UDP 443.

## Public single-node installation

1. Point DNS at the host and set `DOMAIN`, `SECRET_KEY`, and `POSTGRES_PASSWORD` in `.env`. Use a separate random value for each secret. Use URL-safe characters for the database password because Compose embeds it in a connection URL.
2. For the initial account, temporarily set `ATLAS_PRODUCTION_ALLOW_REGISTRATION=true`. If the host is publicly reachable, restrict inbound access to the bootstrap operator during this window.
3. Build and start the overlay, register through the UI, then set `ATLAS_PRODUCTION_ALLOW_REGISTRATION=false` and recreate the backend with the same two Compose files.
4. Scrape telemetry only on the private network. Set `ATLAS_PRODUCTION_DOCS_ENABLED=true` explicitly if this host should expose interactive API docs.

```bash
CODE_REVISION=$(git rev-parse HEAD) docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build --wait
```

The API trusts the forwarded client address in this overlay. Keep the API and frontend private behind Caddy and allow only trusted services on the Compose network. The application rate limiter and model cache are process-local. Plan shared rate limiting, a separate migration job, scoped database accounts, and a tested backup and restore process before moving to multiple nodes or accepting high-risk workloads.

## Upgrading an existing installation

Back up PostgreSQL metadata and the artifact volume together. Inventory any existing MLflow data before switching the tracking server to its separate database, `atlas_mlflow` by default. A one-shot Compose service creates that database on both new and existing PostgreSQL volumes. Preserve prior tracking artifacts and their original location until you have migrated and verified the tracking data. Set a distinct database name for MLflow and Atlas.

The application images run as UID/GID 10001. Fresh managed volumes inherit the artifact directory ownership. For an existing root-owned volume, stop the stack, confirm the volume name, and back it up before giving the new application user ownership. Use the name reported by `docker volume ls` in place of the example below.

```bash
make docker-build
docker run --rm --user 0:0 --entrypoint chown \
  -v atlas-mlops_artifacts_data:/data/artifacts \
  atlas-backend:local -R 10001:10001 /data/artifacts
```

The API container runs `alembic upgrade head` before starting Uvicorn. Confirm the applied revision with `docker compose exec backend alembic current`. Back up before downgrading. Plain `docker compose down` preserves volumes. The `--volumes` option deletes them.

## Alert destinations

In production, set `ALERT_WEBHOOK_ALLOWED_HOSTS` to the exact hostnames approved by the
operator, for example `hooks.slack.com`. The API and worker deliver to HTTPS on port
443 and reject redirects. Existing channels remain visible and delivery reports a
configuration error if their host is missing from the allowlist.

## Training dispatch recovery

Migration `0005_training_dispatch` backfills dispatch records for jobs already queued.
The API saves each new job and its dispatch record in one transaction. A dispatcher
reserves the record for two minutes before publishing. It makes a failed publish
eligible again after 30 seconds. It gives a successful publish 15 minutes for a
worker to claim it before trying another delivery. Actual retry time also depends on
the reconciliation interval and worker availability. Celery beat requests a reconciliation every two minutes by default.
Set `TRAINING_RECONCILE_INTERVAL_SECONDS` to change that cadence. A dispatcher can send more than one message over
a job's lifetime, and the atomic worker claim allows one to start training.
Queued cancellation clears the dispatch record in the same transaction.

Migration `0006_training_leases` adds execution ownership. Drain workers and stop
the previous API before applying this upgrade so all workers use the same ownership
protocol. Jobs already running without a lease use the legacy stale-job timeout.

Workers renew their lease every quarter of the configured duration, including during
model fitting. The default `TRAINING_LEASE_SECONDS=120` gives a 30-second heartbeat.
The API checks for lost workers every 15 seconds, and Celery beat also runs recovery.
`TRAINING_MAX_ATTEMPTS=2` allows one replacement after the initial attempt. A
replacement reuses completed algorithm runs and trains the remaining algorithms.
A cancellation request or exhausted attempt budget ends the job instead.

The job, experiment, workflow, and registry writes require a valid lease. Interrupted
attempts may leave unreferenced files or MLflow runs if they lose ownership during an
external write. Those files cannot be selected through an uncommitted experiment or
registry version.

## Compose recovery drill

The Atlas CI Compose job runs `scripts/compose_recovery.py` against the disposable
`atlas-ci` project. The drill restarts PostgreSQL and checks readiness, then
accepts a training job while Redis is stopped. After Redis restarts, it kills
the Celery task process supervising the first fit and checks that the fit exits.
The retry must finish on attempt two and register exactly one model version.
In the same isolated stack, `scripts/compose_postgres_recovery.py` stops
PostgreSQL while a fit child is live and while a separate job is blocked on a
version insert. It verifies that the first fit child exits during the outage,
that both jobs finish on attempt two with one registered version each, and
that the registration retry reuses the original completed experiment.

CI uses a 15-second execution lease and five-second Beat cadence. Run the drill
only against an isolated stack with synthetic data.

## Per-job execution policy

A training submission can set an optional `execution_policy` object. Atlas stores the
resolved policy with the job and returns the attempt number and active deadlines in job
detail. Migration `0007_training_deadlines` adds nullable deadlines. Drain old workers
before deploying it so all active executions use the new policy.

| Field | Default | Behavior |
| --- | --- | --- |
| `timeout_seconds` | 6900 | Maximum time for one attempt, measured from claim. Queue and backoff time are excluded. A timeout ends the job. |
| `cancel_grace_seconds` | 30 | Time for a running worker to stop cooperatively. Subsequent cancellation requests keep the original deadline. |
| `max_attempts` | `TRAINING_MAX_ATTEMPTS` (2) | Total attempts for worker losses and transient execution failures. Training and validation errors are terminal. |
| `retry_backoff_seconds` | 5 | Delay before the first execution retry. Later retries double that delay up to 300 seconds. Reconciliation can add scheduling latency. |

Windows, Linux, and Celery workers run each fit in a subprocess. The supervisor
checks the execution lease and cancellation flag twice a second while the database
is responsive. It terminates a cancelled or expired fit, escalates to a kill if
the process is still alive after two seconds, and waits for the process to exit.
It rechecks the lease before publishing a result. The fit process exits when its
supervisor's control pipe closes.

Fit subprocesses receive a private dataset snapshot and the estimator configuration.
Database, Redis, tracking, and artifact storage access stay in the supervisor.
If the worker dies before cleanup, the temporary snapshot and unpublished fit files
can remain on disk. Include the worker's temporary directory in cleanup procedures.

## Storage and model trust

For S3, pass `STORAGE_BACKEND=s3`, `S3_BUCKET`, optional `S3_REGION` and `S3_ENDPOINT_URL`, and credentials or workload identity to both the API and worker through a deployment override. Use a private bucket with workload-scoped access and object versioning. To move MLflow artifacts separately, set its `--artifacts-destination` and grant the tracking process access.

Atlas loads joblib models created by its own workers. Limit write access to the artifact store and registry database to trusted processes. A digest verifies that the stored artifact matches the registry record. A checksum provides no isolation from a compromised registry, storage writer, or training worker. Previously registered models retain their stored artifact locations and digests.

## Failure response

| Symptom | Check |
| --- | --- |
| `/ready` returns 503 | Inspect the named lifecycle, database, storage, or Redis check. Use `docker compose logs backend postgres redis` for context. |
| Training remains queued | Inspect `docker compose logs worker beat`. Beat retries due database dispatch records. Native thread mode checks those records every 15 seconds. Workers clear the record when claiming the job. Check the job log for an expired lease and replacement attempt. A second loss exhausts the default attempt budget. |
| Tracking warning in a completed run | Check `docker compose logs mlflow mlflow-db-init`, tracking URI, and MLflow artifact permissions. The Atlas experiment and registry remain available independently. |
| Prediction returns 503 or 504 | Check deployment status, verified model bytes, and inference worker saturation. A timed-out scoring thread holds its slot until it exits. Use the response's `X-Request-ID` to find its log. |
| Drift metrics are empty | Check `ENABLE_MONITORING_SCHEDULER`, beat logs, the deployment sample threshold, and availability of labels. Scrape `backend:8000/metrics` and `worker:9101/metrics` from the internal network. |
| Client tokens fail after rotation | A new `SECRET_KEY` invalidates existing JWTs. Sign in again after rolling the API to the new key. Deployment API keys have independent rotation. |

MLflow usage telemetry defaults to disabled in Atlas and its images.

The worker exporter aggregates Celery child-process counters. The API's SLO view is process-local, and its metrics reset on restart. Set `OTEL_EXPORTER_OTLP_ENDPOINT` for traces and collect JSON logs from both processes. Request logs carry `request_id`. Training logs carry `run_id` and the request ID when training came from an HTTP call.

### Training capacity

`TRAINING_PROJECT_CONCURRENCY` defaults to one running job per project. Set the
same value in every API, beat and worker process. The limit covers all worker
replicas and applies to native SQLite and Compose PostgreSQL. PostgreSQL uses
the default READ COMMITTED isolation for training claims. Run database
migrations before deploying workers.

Saturated projects keep their jobs queued without spending execution attempts.
Dispatch skips their pending work, so another project can use an available
worker. A crash retains the slot until recovery moves the abandoned job out of
the running state. Lowering the limit leaves existing jobs running and blocks
new claims until the running count falls below the new limit. Worker pool size
and host resources still determine total capacity.

### Per-fit resource budgets

`TRAINING_FIT_THREADS` defaults to two joblib threads per model fit. Atlas
limits the fit process's BLAS and OpenMP pools and Arrow CPU and I/O pools to
one thread each to avoid multiplying parallelism inside estimators.

`TRAINING_FIT_MEMORY_MB` defaults to 1024 MiB per fit subprocess on Windows
and Linux. The supervisor samples resident memory about every 100 ms and
stops a subprocess that exceeds the budget. The experiment records the
memory failure and Atlas skips transient-error retries for that failure.
Successful experiment profiles record the budget used.

A sampled budget can miss very short spikes. It covers the fit subprocess,
including dataset parsing, but excludes the API, worker supervisor, and
artifact upload. Leave headroom for those processes and simultaneous fits
when selecting the budget. Compose also applies container-level limits.

A due job at a project concurrency limit shows its wait reason on the job
page. Scrape `atlas_training_capacity_waiting_jobs` for the current count and
`atlas_training_fit_memory_limit_total` for memory stops.

### Training queue priority

Submit `priority` as an integer in `POST /api/v1/training-jobs`, or choose
Queue priority in the training form. Existing jobs and requests with no
priority use normal priority.

| Value | Priority |
| --- | --- |
| 0 | Low |
| 1 | Normal |
| 2 | High |

Atlas selects from due jobs in projects with available capacity. A job gains
one priority level per `TRAINING_PRIORITY_AGING_SECONDS` since submission
(default 300 seconds), up to high. Ties go to the oldest job, then job ID.
Retry backoff still determines when a job is eligible. This ordering applies
when Atlas publishes work. Running fits continue, and published work follows
the worker pool's queue.

### Training recovery alerts

Load [training-alerts.yml](../deploy/training-alerts.yml) through Prometheus
`rule_files` and scrape the private API and worker endpoints. The rules assume
one Atlas deployment per rule group. Keep separate deployments isolated in
Prometheus or filter each rule by a deployment label. Use the usual Prometheus
`up` alert for unreachable scrape targets.

| Signal | Response |
| --- | --- |
| `atlas_training_queue_snapshot_success` is zero | Check PostgreSQL (or the native SQLite database) and migrations. Queue gauges are absent until the snapshot succeeds. |
| `atlas_training_oldest_queued_seconds` stays high | Compare it with `atlas_training_dispatch_due_jobs`. Inspect beat, worker capacity and Redis. An old queued job may be waiting for capacity, a delayed retry, or delivery. Age is measured from submission, including time spent in prior attempts. |
| `atlas_training_expired_lease_jobs` stays above zero | Check API recovery and Celery beat logs, database connectivity and locks. Allow for the configured reconciliation interval. |
| `atlas_training_recovery_total{outcome="retry_exhausted"}` increases | Inspect the failed job's logs and its execution policy. Resolve the underlying dependency or worker failure before submitting again. |
| `atlas_training_lease_rejections_total` increases | Correlate worker logs with deadlines and recovery. A rejection shows the guard blocked the old attempt. Treat repeated rejections as a signal to investigate leases and worker health. |

The API gauges read persisted queue state. Recovery events can come from the API
or Celery and are counted after commit. Scrape both in Compose. With native
Windows or Linux execution, scrape the API alone.

## Reproducing the build

`backend/requirements.txt` contains direct pins. `backend/requirements.lock` contains Python 3.12 runtime pins and hashes. After changing requirements, regenerate it with the following command. Use `npm ci` to install exactly the frontend lockfile. Update Docker image tags and manifest digests together.

```bash
uv pip compile backend/requirements.txt --python-version 3.12 --universal --generate-hashes --output-file backend/requirements.lock
make setup
make lint typecheck test train-smoke audit
make docker-build
```
