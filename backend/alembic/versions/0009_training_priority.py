"""Add durable training queue priority with a normal default for existing jobs."""

import sqlalchemy as sa

from alembic import op

revision = "0009_training_priority"
down_revision = "0008_training_project_capacity"


def upgrade() -> None:
    op.add_column(
        "training_jobs",
        sa.Column(
            "priority",
            sa.Integer(),
            sa.CheckConstraint("priority BETWEEN 0 AND 2", name=op.f("ck_training_jobs_priority_range")),
            server_default="1",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("training_jobs", "priority")
