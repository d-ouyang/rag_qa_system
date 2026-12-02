"""qa_trace 加低召回重试列（retry-on-low-recall）

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-02

低召回重试的可观测缺口：重试问句与重试前最高分此前只活在
qa_flow / 溯源响应里，落库镜像丢了这两列，事后无法回答
「这轮为什么没重试 / 重试前最高分是多少」。
列注释与 core/schema.py 逐字相同（compare_metadata 守着）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "qa_trace",
        sa.Column("retry_query", sa.Text(), nullable=True,
                  comment="重试前的问句，未重试为 NULL"),
    )
    op.add_column(
        "qa_trace",
        sa.Column("retry_top1_before", mysql.DOUBLE(), nullable=True,
                  comment="重试前的最高分，未重试为 NULL"),
    )


def downgrade() -> None:
    op.drop_column("qa_trace", "retry_top1_before")
    op.drop_column("qa_trace", "retry_query")
