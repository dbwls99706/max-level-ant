"""가상 시장 던전 일일 기록 (기존 각성/거래 데이터와 분리)

Revision ID: 0004_daily_dungeon
Revises: 0003_growth_six_stages
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_daily_dungeon"
down_revision: Union[str, None] = "0003_growth_six_stages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("dungeon_visits"):
        return  # startup create_all 또는 기존 스키마가 먼저 생성한 경우
    op.create_table(
        "dungeon_visits",
        sa.Column("kakao_id", sa.String(100), nullable=False),
        sa.Column("visit_date", sa.Date(), nullable=False),
        sa.Column("nonce", sa.String(32), nullable=False),
        sa.Column("path", sa.String(16)),
        sa.Column("relic", sa.String(16)),
        sa.ForeignKeyConstraint(["kakao_id"], ["users.kakao_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("kakao_id", "visit_date"),
        sa.CheckConstraint(
            "path IS NULL OR path IN ('veil', 'harbor')", name="ck_dungeon_path"
        ),
        sa.CheckConstraint(
            "relic IS NULL OR (path IS NOT NULL AND ((path = 'veil' AND relic IN ('ghost', 'volatility')) OR (path = 'harbor' AND relic IN ('liquidity', 'index'))))",
            name="ck_dungeon_relic_path",
        ),
    )


def downgrade() -> None:
    # 기능 이전 코드로 롤백해도 이 테이블은 무시된다. 기록 삭제는 하지 않는다.
    raise RuntimeError("던전 수집 기록을 잃지 않도록 downgrade할 수 없습니다")
