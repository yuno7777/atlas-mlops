from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime

from prometheus_client import CollectorRegistry
from prometheus_client.core import GaugeMetricFamily
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models.enums import JobStatus
from app.models.training import TrainingDispatch, TrainingJob
from app.repositories.training import running_jobs_for_project

logger = logging.getLogger(__name__)


class TrainingQueueCollector:
    def collect(self) -> Iterator[GaugeMetricFamily]:
        now = datetime.now(UTC)
        queued = select(func.min(TrainingJob.created_at)).where(
            TrainingJob.status == JobStatus.QUEUED
        )
        due = (
            select(func.count())
            .select_from(TrainingDispatch)
            .join(TrainingJob, TrainingJob.id == TrainingDispatch.job_id)
            .where(TrainingJob.status == JobStatus.QUEUED, TrainingDispatch.available_at <= now)
        )
        waiting = due.where(
            running_jobs_for_project() >= get_settings().training_project_concurrency
        )
        expired = (
            select(func.count())
            .select_from(TrainingJob)
            .where(TrainingJob.status == JobStatus.RUNNING, TrainingJob.lease_expires_at <= now)
        )
        try:
            with SessionLocal() as db:
                oldest, due_count, waiting_count, expired_count = db.execute(
                    select(
                        queued.scalar_subquery(),
                        due.scalar_subquery(),
                        waiting.scalar_subquery(),
                        expired.scalar_subquery(),
                    )
                ).one()
        except SQLAlchemyError as exc:
            logger.warning(
                "Could not collect training queue metrics", extra={"error_type": type(exc).__name__}
            )
            yield GaugeMetricFamily(
                "atlas_training_queue_snapshot_success", "Whether the queue snapshot succeeded.", 0
            )
            return

        yield GaugeMetricFamily(
            "atlas_training_queue_snapshot_success", "Whether the queue snapshot succeeded.", 1
        )
        if oldest is not None and oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=UTC)
        yield GaugeMetricFamily(
            "atlas_training_oldest_queued_seconds",
            "Age since submission of the oldest queued training job.",
            max(0, (now - oldest).total_seconds()) if oldest is not None else 0,
        )
        yield GaugeMetricFamily(
            "atlas_training_dispatch_due_jobs", "Queued jobs eligible for dispatch.", due_count
        )
        yield GaugeMetricFamily(
            "atlas_training_capacity_waiting_jobs",
            "Due training jobs waiting for a slot in their project.",
            waiting_count,
        )
        yield GaugeMetricFamily(
            "atlas_training_expired_lease_jobs",
            "Running jobs with an expired lease.",
            expired_count,
        )


TRAINING_QUEUE_REGISTRY = CollectorRegistry()
TRAINING_QUEUE_REGISTRY.register(TrainingQueueCollector())
