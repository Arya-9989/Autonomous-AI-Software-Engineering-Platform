"""stage checkpoints: answers saved inside a stage, and the tokens a stage has spent

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-16 16:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("stage_runs", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("spent_tokens", sa.BigInteger(), server_default="0", nullable=False)
        )
    op.create_table(
        "stage_answers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_id", sa.String(length=36), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("request_sha256", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("output", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_stage_answers_job_id_jobs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stage_answers")),
    )
    with op.batch_alter_table("stage_answers", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_stage_answers_job_id"), ["job_id"], unique=False)


def downgrade() -> None:
    op.drop_table("stage_answers")
    with op.batch_alter_table("stage_runs", schema=None) as batch_op:
        batch_op.drop_column("spent_tokens")
