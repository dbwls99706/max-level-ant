"""가상 시장 던전: 두 번의 선택, 하루 한 번의 확정 수집 진척.

투자 수익률·실제 시세·KIS·현금·기존 직군 도감과 완전히 독립한다.
"""

from dataclasses import dataclass
from datetime import date, datetime
import secrets

from sqlalchemy import func, select, update, literal, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from market_calendar import KST
from models import DungeonVisit, User
from utils import get_handler_logger

logger = get_handler_logger()


@dataclass(frozen=True)
class Relic:
    name: str
    emoji: str
    threshold: int
    action: str
    path: str


# 문턱은 공개, 하루에 고른 한 외형만 진척. 실제 돈 보상/추첨 없음.
# 첫 외형은 하루 만에 열리고 나머지는 3·5·7회의 탐험으로 얻는다.
RELICS = {
    "ghost": Relic("월스트리트의 망령", "🌑", 7, "그림자 추적", "veil"),
    "volatility": Relic("변동성 연금술사", "🔮", 5, "결정 분석", "veil"),
    "liquidity": Relic("유동성 기사", "🛡️", 3, "항로 수호", "harbor"),
    "index": Relic("지수 항해사", "🧭", 1, "별지도 복원", "harbor"),
}
PATHS = {
    "veil": ("🌫 안개 골목", "망령 · 연금술사"),
    "harbor": ("⚓ 달빛 항구", "기사 · 항해사"),
}
SCENES = (
    "달빛 아래 두 길이 열렸다.",
    "오래된 거래소의 종이 울렸다.",
    "마감 뒤, 시장의 불빛이 살아난다.",
    "고요한 거리 끝에 두 표식이 보인다.",
)


def today_kst() -> date:
    return datetime.now(KST).date()


@dataclass(frozen=True)
class DungeonState:
    day: date
    nonce: str
    path: str | None
    relic: str | None
    progress: dict[str, int]
    error: str | None = None


class DungeonService:
    @staticmethod
    def _user_exists(db: Session, user_id: str) -> bool:
        return (
            db.execute(
                select(User.kakao_id).where(User.kakao_id == user_id)
            ).scalar_one_or_none()
            is not None
        )

    @staticmethod
    def progress(db: Session, user_id: str, day: date) -> dict[str, int]:
        rows = db.execute(
            select(DungeonVisit.relic, func.count())
            .where(
                DungeonVisit.kakao_id == user_id,
                DungeonVisit.visit_date <= day,
                DungeonVisit.relic.is_not(None),
            )
            .group_by(DungeonVisit.relic)
        )
        counts = dict(rows.all())
        return {
            key: min(counts.get(key, 0), spec.threshold) for key, spec in RELICS.items()
        }

    @classmethod
    def _state(cls, db: Session, user_id: str, day: date) -> DungeonState | None:
        row = db.get(DungeonVisit, (user_id, day), populate_existing=True)
        if row is None:
            return None
        return DungeonState(
            day, row.nonce, row.path, row.relic, cls.progress(db, user_id, day)
        )

    @staticmethod
    def _still_locked(user_id: str, day: date, key: str):
        history = DungeonVisit.__table__.alias("dungeon_history")
        count = (
            select(func.count())
            .where(
                history.c.kakao_id == user_id,
                history.c.visit_date < day,
                history.c.relic == key,
            )
            .scalar_subquery()
        )
        return count < RELICS[key].threshold

    @staticmethod
    def _error(day: date, code: str) -> DungeonState:
        return DungeonState(day, "", None, None, {}, code)

    @classmethod
    def enter(cls, db: Session, user_id: str) -> DungeonState:
        day = today_kst()
        try:
            # INSERT .. SELECT validates account and inserts one daily run atomically.
            # No SELECT-then-INSERT window; duplicate delivery cannot create a second row.
            dialect = db.get_bind().dialect.name
            insert = {"sqlite": sqlite_insert, "postgresql": pg_insert}.get(dialect)
            if insert is None:
                return cls._error(day, "unavailable")
            table = DungeonVisit.__table__
            statement = (
                insert(table)
                .from_select(
                    ["kakao_id", "visit_date", "nonce"],
                    select(
                        User.kakao_id, literal(day), literal(secrets.token_hex(16))
                    ).where(
                        User.kakao_id == user_id,
                        or_(*(cls._still_locked(user_id, day, key) for key in RELICS)),
                    ),
                )
                .on_conflict_do_nothing(
                    index_elements=[table.c.kakao_id, table.c.visit_date]
                )
            )
            db.execute(statement)
            db.commit()
            state = cls._state(db, user_id, day)
            if state is not None:
                return state
            if not cls._user_exists(db, user_id):
                return cls._error(day, "not_started")
            progress = cls.progress(db, user_id, day)
            if all(progress[key] >= spec.threshold for key, spec in RELICS.items()):
                # A completed collection never creates extra daily records.
                return DungeonState(day, "", None, None, progress)
            return cls._error(day, "unavailable")
        except SQLAlchemyError:
            db.rollback()
            logger.warning("던전 기록을 열지 못했습니다", exc_info=True)
            return cls._error(day, "unavailable")

    @classmethod
    def choose(
        cls,
        db: Session,
        user_id: str,
        day_value: str,
        nonce: str,
        phase: str,
        choice: str,
    ) -> DungeonState:
        day = today_kst()
        if day_value != day.isoformat():
            return cls._error(day, "stale")
        if len(nonce) != 32 or any(c not in "0123456789abcdef" for c in nonce):
            return cls._error(day, "stale")
        if (
            (phase == "path" and choice not in PATHS)
            or (phase == "relic" and choice not in RELICS)
            or phase not in {"path", "relic"}
        ):
            return cls._error(day, "invalid")
        try:
            # CAS on (user, KST day, nonce, stage). SQLite serializes writes; PG
            # rechecks WHERE after row-lock acquisition. No read-then-write race.
            guarded = update(DungeonVisit).where(
                DungeonVisit.kakao_id == user_id,
                DungeonVisit.visit_date == day,
                DungeonVisit.nonce == nonce,
                DungeonVisit.relic.is_(None),
                select(User.kakao_id).where(User.kakao_id == user_id).exists(),
            )
            if phase == "path":
                statement = guarded.where(
                    DungeonVisit.path.is_(None),
                    or_(
                        *(
                            cls._still_locked(user_id, day, key)
                            for key, spec in RELICS.items()
                            if spec.path == choice
                        )
                    ),
                ).values(path=choice)
            else:
                statement = guarded.where(
                    DungeonVisit.path == RELICS[choice].path,
                    cls._still_locked(user_id, day, choice),
                ).values(relic=choice)
            db.execute(statement.execution_options(synchronize_session=False))
            db.commit()
            state = cls._state(db, user_id, day)
            # Replayed or racing choice simply returns the actual stored stage. A
            # different account's shared group button never mutates the other run.
            if (
                state is None
                or state.nonce != nonce
                or not cls._user_exists(db, user_id)
            ):
                return cls._error(day, "stale")
            return state
        except SQLAlchemyError:
            db.rollback()
            logger.warning("던전 선택을 저장하지 못했습니다", exc_info=True)
            return cls._error(day, "unavailable")

    @classmethod
    def collection(cls, db: Session, user_id: str) -> dict[str, int] | None:
        try:
            if not cls._user_exists(db, user_id):
                return None
            return cls.progress(db, user_id, today_kst())
        except SQLAlchemyError:
            db.rollback()
            logger.warning("비밀 도감 조회 실패", exc_info=True)
            raise
