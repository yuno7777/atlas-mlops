"""Index active training jobs by project for capacity checks."""

from alembic import op

revision = "0008_training_project_capacity"
down_revision = "0007_training_deadlines"


def upgrade() -> None:
    op.create_index(
        "ix_training_jobs_project_status", "training_jobs", ["project_id", "status"]
    )


def downgrade() -> None:
    op.drop_index("ix_training_jobs_project_status", table_name="training_jobs")
