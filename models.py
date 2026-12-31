"""
데이터베이스 모델 정의
"""

from datetime import datetime, timezone
from sqlalchemy import (
    Column,
    String,
    BigInteger,
    Integer,
    Float,
    DateTime,
    Date,
    ForeignKey,
    UniqueConstraint,
    CheckConstraint,
    Index,
    Text,
)
from sqlalchemy.orm import relationship
from database import Base


def _utcnow():
    """timezone-aware UTC 현재 시각 (naive로 저장)"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    """유저 테이블"""

    __tablename__ = "users"

    # 카카오 유저 고유 ID
    kakao_id = Column(String(100), primary_key=True, index=True)

    # 닉네임 (카카오에서 제공되면 사용)
    nickname = Column(String(100), nullable=True)

    # 닉네임 변경 횟수 (초기 2회 + 한달마다 1회 추가)
    nickname_change_count = Column(Integer, default=0)
    last_nickname_change = Column(Date, nullable=True)

    # 보유 현금
    cash = Column(BigInteger, default=10_000_000)

    # 초기 자금 (수익률 계산용)
    initial_cash = Column(BigInteger, default=10_000_000)

    # 생성일
    created_at = Column(DateTime, default=_utcnow)

    # 출석 관련
    last_attendance = Column(Date, nullable=True)
    attendance_streak = Column(Integer, default=0)

    # 광고 관련
    last_ad_date = Column(Date, nullable=True)
    ad_count_today = Column(Integer, default=0)

    # 복권 관련 (1일 3회)
    last_lottery_date = Column(Date, nullable=True)
    lottery_count_today = Column(Integer, default=0)

    # 일간 미션 관련
    last_mission_date = Column(Date, nullable=True)
    daily_trade_count = Column(Integer, default=0)
    mission_completed = Column(Integer, default=0)  # 0: 미완료, 1: 완료

    # 업다운 게임 상태 (멀티라운드)
    updown_active = Column(Integer, default=0)  # 0: 비활성, 1: 진행중
    updown_bet = Column(BigInteger, default=0)  # 투자금
    updown_current_number = Column(Integer, default=0)  # 현재 표시 숫자
    updown_round = Column(Integer, default=0)  # 현재 라운드
    updown_multiplier = Column(Float, default=1.0)  # 누적 배율

    # 시장예측(역사 퀴즈) 출제 상태 - 서버가 출제한 퀴즈만 판정에 사용 (조작 방지)
    pending_quiz = Column(String(2000), nullable=True)  # 출제된 퀴즈 (JSON)
    pending_quiz_bet = Column(BigInteger, default=0)  # 출제 시점 베팅 금액

    # 각성 시스템 (투자 감각 각성)
    enhance_level = Column(Integer, default=0)  # 각성 레벨 (0~20)
    enhance_title_seed = Column(
        Integer, default=0
    )  # 칭호 후보 인덱스 (0~4, 레벨업 시 랜덤 고정)
    # 3계열(1=트레이더, 2=투자가, 3=퀀트) 시절의 유산.
    # 0002 리비전이 enhance_job으로 backfill했고 지금은 읽지도 쓰지도 않는다.
    # 운영 데이터가 잘 옮겨졌는지 확인한 뒤 별도 리비전에서 제거한다.
    enhance_class = Column(Integer, default=0)

    # 각성 도감 - 이미지 한 장의 좌표 (직군 × 종 × 성장)
    # 성장은 레벨에서 파생되므로 저장하지 않는다 (enhance_classes.growth_stage).
    enhance_job = Column(String(32), nullable=True)  # 직군 키 (예: "scalper")
    enhance_rarity = Column(String(16), nullable=True)  # 종 (normal~myth)

    # 업적 관련 (JSON 문자열로 저장)
    achievements = Column(String(1000), default="[]")
    total_profit_realized = Column(BigInteger, default=0)  # 실현 수익 누적
    total_trades = Column(Integer, default=0)  # 총 거래 횟수

    # 관계 설정
    holdings = relationship(
        "Holding", back_populates="user", cascade="all, delete-orphan"
    )
    transactions = relationship(
        "Transaction", back_populates="user", cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"<User(kakao_id={self.kakao_id}, cash={self.cash:,})>"


class Holding(Base):
    """보유 주식 테이블"""

    __tablename__ = "holdings"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 유저 ID
    kakao_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=False, index=True
    )

    # 종목 정보
    stock_code = Column(String(20), nullable=False)  # 종목 코드
    stock_name = Column(String(100), nullable=False)  # 종목명

    # 보유 수량
    quantity = Column(Integer, default=0)

    # 평균 매수가 (수수료 포함 평단가는 잔고 상한까지 커질 수 있어 BigInteger)
    avg_price = Column(BigInteger, default=0)

    # 총 매수 금액 (평균가 계산용)
    total_invested = Column(BigInteger, default=0)

    # 유니크 제약 + 복합 인덱스 (한 유저당 한 종목 하나의 레코드)
    __table_args__ = (
        UniqueConstraint("kakao_id", "stock_code", name="unique_user_stock"),
        Index("ix_holding_user_stock", "kakao_id", "stock_code"),  # 조회 성능 최적화
    )

    # 관계 설정
    user = relationship("User", back_populates="holdings")

    def __repr__(self):
        return f"<Holding(user={self.kakao_id}, stock={self.stock_name}, qty={self.quantity})>"


class Transaction(Base):
    """거래 내역 테이블"""

    __tablename__ = "transactions"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 유저 ID
    kakao_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=False, index=True
    )

    # 종목 정보
    stock_code = Column(String(20), nullable=False)
    stock_name = Column(String(100), nullable=False)

    # 거래 유형 (BUY / SELL)
    trade_type = Column(String(10), nullable=False)

    # 거래 정보
    quantity = Column(Integer, nullable=False)  # 수량
    price = Column(Integer, nullable=False)  # 체결가
    total_amount = Column(BigInteger, nullable=False)  # 총 금액
    fee = Column(BigInteger, default=0)  # 수수료 (대형 거래 시 int4 초과 가능)

    # 수익 (매도 시에만)
    profit = Column(BigInteger, nullable=True)
    profit_rate = Column(Float, nullable=True)

    # 거래 시간
    created_at = Column(DateTime, default=_utcnow)

    # 인덱스 (최근 거래 조회 최적화)
    __table_args__ = (Index("ix_transaction_user_created", "kakao_id", "created_at"),)

    # 관계 설정
    user = relationship("User", back_populates="transactions")

    def __repr__(self):
        return f"<Transaction({self.trade_type} {self.stock_name} {self.quantity}주 @ {self.price:,})>"


class Battle(Base):
    """배틀 테이블 - 2인 주가 예측 대결"""

    __tablename__ = "battles"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 도전자 (배틀 생성자)
    challenger_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=False, index=True
    )

    # 상대방 (배틀 수락자)
    opponent_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=True, index=True
    )

    # 배틀 대상 종목
    stock_code = Column(String(20), nullable=False)
    stock_name = Column(String(100), nullable=False)

    # 배틀 시작 시점 가격
    start_price = Column(Integer, nullable=True)

    # 투자 금액
    bet_amount = Column(BigInteger, default=100_000)

    # 예측 (UP / DOWN)
    challenger_prediction = Column(String(10), nullable=False)  # UP or DOWN
    opponent_prediction = Column(String(10), nullable=True)

    # 배틀 상태 (WAITING, ACTIVE, FINISHED, CANCELLED)
    status = Column(String(20), default="WAITING", index=True)

    # 최종 결과 가격
    end_price = Column(Integer, nullable=True)

    # 승자 kakao_id (무승부시 None)
    winner_id = Column(String(100), nullable=True)

    # 시간 정보
    created_at = Column(DateTime, default=_utcnow)
    started_at = Column(DateTime, nullable=True)
    ended_at = Column(DateTime, nullable=True)

    # 배틀 지속 시간 (분)
    duration_minutes = Column(Integer, default=60)

    def __repr__(self):
        return f"<Battle(id={self.id}, {self.stock_name}, status={self.status})>"


class WeeklyChallenge(Base):
    """주간 챌린지 테이블"""

    __tablename__ = "weekly_challenges"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 챌린지 주차 (예: 2024-W01)
    week_id = Column(String(20), nullable=False, unique=True)

    # 챌린지 타입 (TRADE_COUNT, PROFIT_RATE, ASSET_GROWTH, STREAK 등)
    challenge_type = Column(String(50), nullable=False)

    # 챌린지 목표 값
    target_value = Column(Integer, nullable=False)

    # 챌린지 설명
    description = Column(String(500), nullable=False)

    # 보상 금액
    reward = Column(BigInteger, default=5_000_000)

    # 챌린지 시작/종료일
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)

    def __repr__(self):
        return f"<WeeklyChallenge({self.week_id}, {self.challenge_type})>"


class UserChallenge(Base):
    """유저별 챌린지 진행 현황"""

    __tablename__ = "user_challenges"

    id = Column(Integer, primary_key=True, autoincrement=True)

    kakao_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=False, index=True
    )
    challenge_id = Column(
        Integer, ForeignKey("weekly_challenges.id"), nullable=False, index=True
    )

    # 현재 진행값
    current_value = Column(Integer, default=0)

    # 완료 여부
    completed = Column(Integer, default=0)  # 0: 미완료, 1: 완료

    # 보상 수령 여부
    reward_claimed = Column(Integer, default=0)

    __table_args__ = (
        UniqueConstraint("kakao_id", "challenge_id", name="unique_user_challenge"),
    )

    def __repr__(self):
        return f"<UserChallenge(user={self.kakao_id}, challenge={self.challenge_id})>"


class Milestone(Base):
    """마일스톤 달성 기록"""

    __tablename__ = "milestones"

    id = Column(Integer, primary_key=True, autoincrement=True)

    kakao_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=False, index=True
    )

    # 마일스톤 타입 (ASSET_10M, ASSET_50M, ASSET_100M, TRADE_100, etc.)
    milestone_type = Column(String(50), nullable=False)

    # 달성 시점 자산
    asset_at_achievement = Column(BigInteger, nullable=True)

    # 달성 시간
    achieved_at = Column(DateTime, default=_utcnow)

    # 보상 지급 여부
    reward_claimed = Column(Integer, default=0)

    __table_args__ = (
        UniqueConstraint("kakao_id", "milestone_type", name="unique_user_milestone"),
    )

    def __repr__(self):
        return f"<Milestone(user={self.kakao_id}, type={self.milestone_type})>"


class AssetHistory(Base):
    """자산 히스토리 (차트용)"""

    __tablename__ = "asset_history"

    id = Column(Integer, primary_key=True, autoincrement=True)

    kakao_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=False, index=True
    )

    # 기록 날짜
    record_date = Column(Date, nullable=False)

    # 해당 시점 총 자산
    total_asset = Column(BigInteger, nullable=False)

    # 현금
    cash = Column(BigInteger, nullable=False)

    # 주식 평가액
    stock_value = Column(BigInteger, default=0)

    __table_args__ = (
        UniqueConstraint("kakao_id", "record_date", name="unique_user_date_asset"),
    )

    def __repr__(self):
        return f"<AssetHistory(user={self.kakao_id}, date={self.record_date}, asset={self.total_asset:,})>"


class ChatRoomMember(Base):
    """채팅방별 유저 매핑 (그룹 챗봇용)"""

    __tablename__ = "chatroom_members"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 채팅방 식별키 (botGroupKey)
    group_key = Column(String(200), nullable=False, index=True)

    # 유저 ID
    kakao_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=False, index=True
    )

    # 최근 활동 시간
    last_active = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("group_key", "kakao_id", name="unique_chatroom_member"),
        Index("ix_chatroom_group_kakao", "group_key", "kakao_id"),
    )

    def __repr__(self):
        return f"<ChatRoomMember(group={self.group_key[:8]}..., user={self.kakao_id})>"


class StockCache(Base):
    """종목 코드/이름 영구 캐시"""

    __tablename__ = "stock_cache"

    # 종목 코드 (PK)
    stock_code = Column(String(20), primary_key=True)

    # 종목명
    stock_name = Column(String(100), nullable=False)

    # 마지막 업데이트
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    def __repr__(self):
        return f"<StockCache(code={self.stock_code}, name={self.stock_name})>"


class ApiToken(Base):
    """
    외부 API 접근 토큰 영속 저장

    KIS 토큰은 24시간 유효하지만 프로세스 메모리에만 두면 재배포·콜드스타트마다
    재발급을 시도하게 된다. KIS는 토큰 '발급' 자체에 유량 제한을 걸어두므로
    재기동이 잦으면 발급이 거부돼 시세 조회가 통째로 멈춘다.
    발급받은 토큰을 DB에 남겨 재기동 후에도 만료 전까지 재사용한다.
    """

    __tablename__ = "api_tokens"

    # 발급처 식별자 (예: "kis")
    provider = Column(String(30), primary_key=True)

    # 접근 토큰 (KIS 토큰은 수백 자에 달해 길이 제한을 두지 않는다)
    access_token = Column(Text, nullable=False)

    # 만료 시각 (naive UTC)
    expires_at = Column(DateTime, nullable=False)

    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    def __repr__(self):
        return f"<ApiToken(provider={self.provider}, expires_at={self.expires_at})>"


class ClassCollection(Base):
    """
    각성 도감 - 유저가 한 번이라도 도달한 (직군, 종, 성장) 조합 기록

    각성 실패로 레벨과 직군은 사라지지만 도감은 남는다. 그게 이 게임의
    영속 성장이다. 한 판의 성과가 전부 증발하면 다시 시작할 이유가 없다.

    같은 조합을 여러 번 찍어도 한 줄만 남기므로 (kakao_id, job, rarity, growth)에
    유니크 제약을 건다. 동시 요청으로 같은 조합이 두 번 들어오면 제약이 막고,
    서비스는 그 예외를 성공으로 처리한다 (이미 해금된 것이므로).
    """

    __tablename__ = "class_collections"

    id = Column(Integer, primary_key=True, autoincrement=True)

    kakao_id = Column(
        String(100), ForeignKey("users.kakao_id"), nullable=False, index=True
    )

    job = Column(String(32), nullable=False)  # 직군 키
    rarity = Column(String(16), nullable=False)  # 종
    growth = Column(Integer, nullable=False)  # 성장 단계 1~3

    # 처음 해금한 시각 (naive UTC)
    unlocked_at = Column(DateTime, default=_utcnow)

    __table_args__ = (
        UniqueConstraint(
            "kakao_id", "job", "rarity", "growth", name="unique_collection_entry"
        ),
        Index("ix_collection_user", "kakao_id"),
    )

    def __repr__(self):
        return (
            f"<ClassCollection(user={self.kakao_id}, "
            f"{self.job}/{self.rarity}/g{self.growth})>"
        )


class DungeonVisit(Base):
    """가상 시장 던전의 KST 일일 기록 (실제 주식/골드와 분리).

    하루 한 행. 완료한 행 자체가 외형 해금 진행도이므로 별도 보상 지급이나
    현금 수정이 없어 재전송되어도 중복 보상이 생길 수 없다.
    """

    __tablename__ = "dungeon_visits"

    kakao_id = Column(
        String(100), ForeignKey("users.kakao_id", ondelete="CASCADE"), primary_key=True
    )
    visit_date = Column(Date, primary_key=True)
    nonce = Column(String(32), nullable=False)
    path = Column(String(16), nullable=True)
    relic = Column(String(16), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "path IS NULL OR path IN ('veil', 'harbor')", name="ck_dungeon_path"
        ),
        CheckConstraint(
            "relic IS NULL OR (path IS NOT NULL AND ((path = 'veil' AND relic IN ('ghost', 'volatility')) OR (path = 'harbor' AND relic IN ('liquidity', 'index'))))",
            name="ck_dungeon_relic_path",
        ),
    )
