"""
만렙개미 카카오톡 챗봇 - 메인 서버
"""

import asyncio
import os
import uuid
import secrets
import time
import threading
from collections import defaultdict
from pathlib import Path
from fastapi import FastAPI, Request, HTTPException, Header, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
import uvicorn
from contextlib import asynccontextmanager
from typing import Optional, Callable

from database import init_db, reset_db, check_db_health, SessionLocal
from handlers import CommandHandler
from utils import KakaoResponse, configure_root_logger, get_main_logger
from services.stock_service import KISAPIClient, StockService
from services.battle_service import BattleService
from security import SecurityConfig
from market_calendar import is_market_open
from settings import AssetConfig, KISConfig, SkillConfig, validate_config
from utils import budget

# 로깅 설정
configure_root_logger()
logger = get_main_logger()


# ===========================================
# 간단한 인메모리 Rate Limiter
# ===========================================
class RateLimiter:
    """
    간단한 인메모리 Rate Limiter (스레드 안전)
    - 유저별 요청 횟수 제한
    - 주기적으로 오래된 데이터 정리
    - 최대 유저 수 제한으로 메모리 폭증 방지
    """

    MAX_TRACKED_USERS = SecurityConfig.RATE_LIMIT_MAX_TRACKED_USERS

    def __init__(self, max_requests: int = 30, window_seconds: int = 60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests: dict = defaultdict(list)
        self.last_cleanup = time.time()
        self._lock = threading.Lock()

    def is_allowed(self, user_id: str) -> bool:
        """요청 허용 여부 확인"""
        now = time.time()

        with self._lock:
            # 설정된 간격마다 오래된 데이터 정리
            if now - self.last_cleanup > SecurityConfig.RATE_LIMIT_CLEANUP_INTERVAL:
                self._cleanup()
                self.last_cleanup = now

            # 최대 추적 유저 수 초과 시 강제 정리
            if len(self.requests) > self.MAX_TRACKED_USERS:
                self._cleanup()

            # 해당 유저의 윈도우 내 요청 기록
            user_requests = self.requests[user_id]
            cutoff = now - self.window_seconds

            # 윈도우 밖의 오래된 요청 제거
            self.requests[user_id] = [ts for ts in user_requests if ts > cutoff]

            # 제한 확인
            if len(self.requests[user_id]) >= self.max_requests:
                return False

            # 현재 요청 기록
            self.requests[user_id].append(now)
            return True

    def _cleanup(self):
        """오래된 데이터 정리 (lock 보유 상태에서 호출됨)"""
        now = time.time()
        cutoff = now - self.window_seconds
        expired_users = []

        for user_id, timestamps in list(self.requests.items()):
            self.requests[user_id] = [ts for ts in timestamps if ts > cutoff]
            if not self.requests[user_id]:
                expired_users.append(user_id)

        for user_id in expired_users:
            del self.requests[user_id]


# Rate limiter 인스턴스 (설정값 사용)
rate_limiter = RateLimiter(
    max_requests=SecurityConfig.RATE_LIMIT_MAX_REQUESTS,
    window_seconds=SecurityConfig.RATE_LIMIT_WINDOW_SECONDS,
)

# 카카오 botUserKey(userRequest.user.id) 최대 길이 (공식 문서 기준)
#
# botUserKey는 내용에 의미를 부여하지 않는 opaque identifier다. 카카오는 값의
# 문자 구성을 어디에도 보장하지 않으므로 형식(정규식)으로 거르지 않는다.
# 예전에는 [A-Za-z0-9_-]+ 로 제한했는데, 이는 문서에 없는 가정이라
# 카카오가 표현을 바꾸면 멀쩡한 유저가 통째로 차단된다.
KAKAO_USER_KEY_MAX_LENGTH = 70
GROUP_KEY_MAX_LENGTH = 200  # chatroom_members.group_key 저장 한도


# ===========================================
# 앱 생명주기 관리
# ===========================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    """앱 시작/종료 시 실행"""
    # 시작 시
    logger.info("만렙개미 봇 서버 시작!")

    # 설정 검증
    is_valid, errors = validate_config()
    if not is_valid:
        logger.error(f"설정 검증 실패: {errors}")
        # 중요: 대부분의 설정 오류는 경고만 하고 서버를 시작한다.

    # 스킬 키는 예외 - 없으면 /skill이 사실상 무인증 공개 엔드포인트가 되므로
    # 운영 환경에서는 기동 자체를 막는다.
    if not SecurityConfig.is_skill_key_configured() and not SecurityConfig.DEV_MODE:
        raise RuntimeError(
            "SKILL_API_KEY가 설정되지 않았습니다. "
            "설정하지 않으면 /skill이 무인증으로 공개됩니다. "
            "(로컬 개발은 DEV_MODE=true)"
        )
    if not SecurityConfig.is_skill_key_configured():
        logger.warning("SKILL_API_KEY 미설정 (DEV_MODE): /skill 인증이 비활성화됨")

    init_db()  # DB 테이블 생성

    # 종목 캐시 로드 (DB에서 메모리로)
    StockService.load_stock_cache()

    # 만료된 대기 배틀 정리 (서버 재시작 시)
    cleanup_db = None
    try:
        cleanup_db = SessionLocal()
        cleaned = BattleService.cleanup_stale_battles(cleanup_db)
        if cleaned > 0:
            logger.info(f"서버 시작 시 만료 배틀 {cleaned}건 정리")
    except Exception as e:
        logger.warning(f"만료 배틀 정리 실패: {e}")
    finally:
        if cleanup_db:
            cleanup_db.close()

    # 개발 모드 알림
    if SecurityConfig.DEV_MODE:
        logger.warning("개발 모드 활성화됨 - CORS 제한 해제")

    # DB와 게임 상태 초기화까지만 readiness의 필수 조건이다. KIS 토큰
    # 발급/순위 API는 느려도 첫 웰컴·도움말·게임 명령을 막아선 안 된다.
    # rank API는 필요하면 자체적으로 토큰을 복구/발급하므로 별도 발급도 없다.
    stop_refresh = threading.Event()
    refresh_task = None
    if KISConfig.REFRESH_INTERVAL > 0 and KISConfig.is_configured():
        KISAPIClient.clear_rank_demand()
        refresh_task = asyncio.create_task(
            _rank_refresh_loop(stop_refresh, warm_on_start=True)
        )
        logger.info(f"순위 비동기 갱신 시작 ({KISConfig.REFRESH_INTERVAL:.0f}초 주기)")

    try:
        yield
    finally:
        # 취소된 await가 동기 HTTP 스레드까지 중단시키지는 못한다.
        # stop 신호로 현재 호출 이후 추가 호출을 막고, 서비스 쪽 single-flight
        # 락으로 아직 끝나지 않은 갱신과 새 갱신이 겹치지 않게 한다.
        stop_refresh.set()
        if refresh_task:
            refresh_task.cancel()
            try:
                await refresh_task
            except asyncio.CancelledError:
                pass
        logger.info("만렙개미 봇 서버 종료!")


# ===========================================
# 순위 배경 갱신
# ===========================================
async def _rank_refresh_loop(
    stop: Optional[threading.Event] = None, *, warm_on_start: bool = False
) -> None:
    """요청을 막지 않고 최근 순위 이용자에 필요한 만큼만 갱신한다.

    첫 캐시 채움은 장시간 외부 호출이 가능하므로 반드시 yield 이후의
    비동기 태스크에서 수행한다. 장 마감 후에도 마지막 거래일 순위를
    조회할 수 있도록 기동당 한 번만 이 경로로 채운다. 이후에는 정규장
    중 최근 순위 요청이 있었을 때만 갱신한다. 무료 서버를 계속 깨워두는
    주기적인 KIS 요청은 하지 않는다.
    """
    interval = KISConfig.REFRESH_INTERVAL
    if interval <= 0:
        return
    stop = stop if stop is not None else threading.Event()
    initial_warm = warm_on_start
    while not stop.is_set():
        should_refresh = False
        market_open = False
        try:
            market_open = is_market_open()
            should_refresh = initial_warm or (
                market_open and KISAPIClient.has_recent_rank_demand()
            )
            initial_warm = False
            if should_refresh:
                count = await run_in_threadpool(StockService.refresh_rankings, stop)
                if count:
                    logger.debug(f"순위 배경 갱신 {count}건")
                else:
                    logger.warning("순위 배경 갱신 실패 - 캐시 유지")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 루프는 어떤 이유로도 죽지 않는다
            logger.warning(f"순위 배경 갱신 중 예외: {e}")
        # 수요가 없다가 새 순위 요청이 들어오면 45초를 기다리지 않도록
        # 메모리 상태만 짧게 확인한다. DB/HTTP 헬스체크나 keepalive는 없다.
        await asyncio.sleep(
            interval if should_refresh or not market_open else min(interval, 2.0)
        )


# ===========================================
# FastAPI 앱 생성
# ===========================================
app = FastAPI(
    title="만렙개미 카카오톡 챗봇",
    description="주식 던전 RPG 챗봇 API - 쪼렙 개미에서 만렙 개미로",
    version="1.0.0",
    lifespan=lifespan,
)


# ===========================================
# 각성 직군 이미지 정적 서빙 (/art)
# ===========================================
class _ImmutableStaticFiles(StaticFiles):
    """이미지에 장기 캐시 헤더를 붙인 StaticFiles.

    파일 내용이 바뀌지 않으므로(파일명이 곧 조합) 오래 캐시해도 안전하다.
    카카오가 카드를 그릴 때마다 원본을 다시 받아가면 무료 인스턴스가
    이미지 서빙에 시간을 다 쓴다.
    """

    def file_response(self, *args, **kwargs) -> Response:
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = (
            f"public, max-age={AssetConfig.CACHE_MAX_AGE}, immutable"
        )
        return resp


# 디렉터리가 없으면 마운트하지 않는다. 이미지 없이도 서버는 떠야 하고
# (텍스트 카드로 물러선다), 없는 경로를 마운트하면 기동 자체가 실패한다.
_art_dir = Path(AssetConfig.DIRECTORY)
if _art_dir.is_dir():
    app.mount(
        AssetConfig.URL_PREFIX,
        _ImmutableStaticFiles(directory=_art_dir),
        name="art",
    )
    logger.info(
        f"직군 이미지 서빙: {AssetConfig.URL_PREFIX} -> {_art_dir} "
        f"({len(list(_art_dir.glob('*.webp')))}장)"
    )
else:
    logger.warning(f"직군 이미지 디렉터리 없음: {_art_dir} - 이미지 카드 비활성")

if not AssetConfig.is_configured():
    logger.warning(
        "PUBLIC_BASE_URL 미설정 - 카카오는 절대 HTTPS URL만 받으므로 "
        "이미지 카드 대신 텍스트로 표시됩니다"
    )


# CORS 설정 (카카오톡 도메인만 허용, 개발 모드에서는 전체 허용)
# 참고: CORS는 브라우저에서만 적용됨. 서버-to-서버 요청(Render keep-alive 등)은 영향 없음
app.add_middleware(
    CORSMiddleware,
    allow_origins=SecurityConfig.get_allowed_origins(),
    allow_credentials=False,  # 카카오톡 요청에는 credentials 불필요
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)


# ===========================================
# 요청 ID 추적 미들웨어
# ===========================================
@app.middleware("http")
async def request_id_middleware(request: Request, call_next: Callable) -> Response:
    """
    모든 요청에 고유 ID 부여 (로그 추적용)
    X-Request-ID 헤더가 있으면 재사용, 없으면 새로 생성
    """
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())[:8]
    request.state.request_id = request_id

    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


# ===========================================
# 요청 본문 크기 제한 미들웨어
# ===========================================
@app.middleware("http")
async def request_size_limit_middleware(
    request: Request, call_next: Callable
) -> Response:
    """
    요청 본문 크기 제한 (DoS 방지)
    - 최대 10KB 허용
    - POST에 Content-Length가 없으면(chunked 등) 411로 거부해 헤더 검사 우회 방지
    """
    if request.method == "POST":
        content_length = request.headers.get("content-length")
        if content_length is None:
            return JSONResponse(
                status_code=411, content={"error": "Content-Length 헤더가 필요합니다."}
            )
        if (
            not content_length.isdigit()
            or int(content_length) > SecurityConfig.MAX_REQUEST_SIZE
        ):
            return JSONResponse(
                status_code=413,
                content={
                    "error": "요청 크기가 너무 큽니다.",
                    "max_size": SecurityConfig.MAX_REQUEST_SIZE,
                },
            )
    return await call_next(request)


# ===========================================
# 헬스체크 엔드포인트
# ===========================================
@app.get("/")
async def root():
    """서버 상태 확인"""
    return {
        "status": "ok",
        "message": "만렙개미 봇 서버가 실행 중입니다!",
        "version": "1.0.0",
    }


@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check():
    """헬스체크 (UptimeRobot 등 모니터링 서비스용)"""
    # check_db_health()는 동기 DB 호출이다. 이벤트 루프에서 직접 부르면
    # DB가 느려질 때 그 시간 동안 /skill을 포함한 모든 요청이 함께 멈춘다.
    # 모니터링 때문에 서비스가 막히는 일이 없도록 워커 스레드로 넘긴다.
    db_healthy = await run_in_threadpool(check_db_health)
    if not db_healthy:
        return JSONResponse(
            status_code=503, content={"status": "unhealthy", "db": "disconnected"}
        )
    return {"status": "healthy", "db": "connected"}


# ===========================================
# 카카오 스킬 엔드포인트
# ===========================================
def _json_object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


@app.post("/skill")
async def kakao_skill(request: Request):
    """
    카카오톡 챗봇 스킬 엔드포인트

    카카오 챗봇 관리자센터에서 이 URL을 스킬 서버로 등록합니다.
    예: https://your-domain.com/skill
    """
    # 공유 비밀키 검증 - 본문을 파싱하기 전에 먼저 막는다.
    # 이 검사가 없으면 누구나 임의의 user.id로 게임 명령을 실행할 수 있다.
    if not SecurityConfig.verify_skill_key(
        request.headers.get(SecurityConfig.SKILL_API_KEY_HEADER)
    ):
        logger.warning("스킬 인증 실패 - 잘못되거나 누락된 스킬 키")
        raise HTTPException(status_code=403, detail="Forbidden")

    # 예산은 요청 처리의 가장 앞에서 시작한다. 파싱·검증·rate limit도
    # 카카오가 재는 5초 안에 포함되기 때문이다.
    # (worker 스레드는 thread-local을 물려받지 않으므로 아래에서 adopt로 전달)
    deadline = budget.Deadline(SkillConfig.RESPONSE_BUDGET)

    try:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return KakaoResponse.simple_text("요청 형식을 확인할 수 없습니다.")

        # 유저 정보 추출
        user_request = _json_object(body.get("userRequest"))
        user_info = _json_object(user_request.get("user"))
        kakao_id = user_info.get("id", "")

        # 유저 ID 검증.
        # botUserKey는 opaque identifier이므로 '무엇으로 이루어졌는지'는 보지 않고,
        # 저장·조회에 쓸 수 있는 값인지만 확인한다.
        #   - 타입: 문자열이어야 한다. 마스킹·len()보다 먼저 봐야 한다.
        #           숫자/객체가 오면 len()에서 TypeError가 나고, 바깥 except가
        #           그걸 삼켜 원인 불명의 '오류가 발생했습니다'로 응답하게 된다
        #   - 빈 값: 공백뿐인 값 포함
        #   - 길이: 공식 문서 기준 최대 70자
        #   - NUL: PostgreSQL text에 저장할 수 없어 커밋 시점에 터진다.
        #          형식 제약이 아니라 저장 가능성 문제라 여기서 거른다.
        if not isinstance(kakao_id, str):
            logger.warning(f"kakao_id 타입 오류: {type(kakao_id).__name__}")
            return KakaoResponse.simple_text("유저 정보를 확인할 수 없습니다.")

        if (
            not kakao_id.strip()
            or len(kakao_id) > KAKAO_USER_KEY_MAX_LENGTH
            or "\x00" in kakao_id
        ):
            return KakaoResponse.simple_text("유저 정보를 확인할 수 없습니다.")

        # utterance 입력 검증 및 정제
        # 웰컴 요청은 발화가 없으므로 null도 빈 발화로 처리한다.
        utterance = user_request.get("utterance")
        if utterance is not None and not isinstance(utterance, str):
            return KakaoResponse.simple_text("메시지 형식을 확인할 수 없습니다.")
        utterance = "" if utterance is None else utterance.strip()
        if len(utterance) > 500:  # 최대 길이 제한
            utterance = utterance[:500]
        # Null 바이트 및 제어 문자 제거
        utterance = "".join(c for c in utterance if c.isprintable() or c in "\n\t")

        # 프로필과 채팅방 정보는 선택 항목이다.
        nickname = _json_object(user_info.get("properties")).get("nickname")
        if not isinstance(nickname, str):
            nickname = None

        chat_info = _json_object(user_request.get("chat"))
        group_key = _json_object(chat_info.get("properties")).get("botGroupKey")
        if (
            not isinstance(group_key, str)
            or not group_key.strip()
            or len(group_key) > GROUP_KEY_MAX_LENGTH
            or "\x00" in group_key
        ):
            group_key = ""

        # 디버그: 카카오에서 받은 유저 정보 로그 (민감 정보 마스킹)
        masked_id = f"{kakao_id[:4]}****" if len(kakao_id) > 4 else "****"
        request_id = getattr(request.state, "request_id", "unknown")
        logger.debug(
            f"[{request_id}] 카카오 유저: id={masked_id}, has_nickname={bool(nickname)}"
        )

        # Rate limiting 체크
        if not rate_limiter.is_allowed(kakao_id):
            logger.warning(f"Rate limit exceeded: {masked_id}")
            return KakaoResponse.simple_text(
                "⚠️ 요청이 너무 많습니다.\n잠시 후 다시 시도해주세요."
            )

        # 명령어 처리
        # - 요청 시작 시점의 deadline을 워커 스레드로 넘겨, 외부 API 호출이
        #   남은 예산 안에서만 수행되게 한다 (협조적 예산, utils.budget 참고).
        # - handle()은 동기 함수라 이벤트 루프에서 직접 호출하면 다른 요청까지
        #   같이 멈춘다. 워커 스레드로 넘겨 한 요청의 지연이 전파되지 않게 한다.
        # DB Session은 워커 스레드 안에서 만들고 그 안에서 닫는다.
        # SQLAlchemy Session은 스레드 간 공유를 전제로 하지 않으므로,
        # 생성·쿼리·commit/rollback·close가 모두 같은 스레드에서 끝나야 한다.
        # (그래서 이 엔드포인트는 Depends(get_db)를 쓰지 않는다)
        def run_handler():
            with budget.adopt(deadline):
                db = SessionLocal()
                try:
                    handler = CommandHandler(
                        db, kakao_id, utterance, nickname, group_key
                    )
                    return handler.handle()
                finally:
                    db.close()

        return await run_in_threadpool(run_handler)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"스킬 처리 에러: {e}", exc_info=True)

        return KakaoResponse.simple_text(
            "죄송합니다. 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."
        )


# ===========================================
# 디버그용 엔드포인트
# ===========================================
@app.post("/debug/skill")
async def debug_skill(request: Request):
    """
    디버그용 스킬 테스트 엔드포인트 (DEV_MODE에서만 활성화)

    curl로 테스트:
    curl -X POST http://localhost:8000/debug/skill \
         -H "Content-Type: application/json" \
         -d '{"kakao_id": "test123", "message": "/시작"}'
    """
    # 프로덕션에서는 디버그 엔드포인트 비활성화
    if not SecurityConfig.DEV_MODE:
        raise HTTPException(status_code=404, detail="Not Found")

    try:
        body = await request.json()
        kakao_id = body.get("kakao_id", "test_user")
        message = body.get("message", "/도움말")

        def run_handler():
            db = SessionLocal()
            try:
                return CommandHandler(db, kakao_id, message).handle()
            finally:
                db.close()

        return await run_in_threadpool(run_handler)

    except Exception as e:
        logger.error(f"디버그 엔드포인트 에러: {e}", exc_info=True)
        return {"error": "내부 오류가 발생했습니다."}


# ===========================================
# 관리자 엔드포인트
# ===========================================
@app.post("/admin/reset-db")
async def admin_reset_db(
    request: Request, authorization: Optional[str] = Header(None, alias="Authorization")
):
    """
    데이터베이스 초기화 (모든 데이터 삭제)
    인증 필요: Authorization 헤더에 Bearer 토큰 필요

    curl -X POST http://localhost:8000/admin/reset-db \
         -H "Content-Type: application/json" \
         -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
         -d '{"confirm": "DELETE_ALL_DATA"}'
    """
    try:
        # 인증 확인
        if not authorization:
            logger.warning("관리자 API 호출 - 인증 토큰 없음")
            raise HTTPException(status_code=401, detail="인증 토큰이 필요합니다.")

        # Bearer 토큰 파싱
        try:
            scheme, token = authorization.split()
            if scheme.lower() != "bearer":
                raise ValueError("Invalid scheme")
        except ValueError:
            logger.warning("관리자 API 호출 - 잘못된 토큰 형식")
            raise HTTPException(status_code=401, detail="잘못된 인증 형식입니다.")

        # 토큰 검증 (타이밍 공격 방지를 위해 secrets.compare_digest 사용)
        if not secrets.compare_digest(token, SecurityConfig.ADMIN_TOKEN):
            logger.warning("관리자 API 호출 - 잘못된 토큰")
            raise HTTPException(status_code=403, detail="권한이 없습니다.")

        body = await request.json()
        confirm = body.get("confirm", "")

        if confirm != "DELETE_ALL_DATA":
            return {
                "success": False,
                "message": "초기화를 확인하려면 confirm 필드에 'DELETE_ALL_DATA'를 입력하세요.",
            }

        # 데이터베이스 초기화
        # DROP/CREATE는 오래 걸릴 수 있다. 이벤트 루프에서 돌리면 그동안
        # 스킬 요청이 전부 멈추므로 워커 스레드에서 실행한다.
        await run_in_threadpool(reset_db)
        logger.info("관리자에 의해 데이터베이스가 초기화됨")

        return {
            "success": True,
            "message": "데이터베이스가 초기화되었습니다. 모든 유저 데이터가 삭제되었습니다.",
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"관리자 API 에러: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


def _reset_seed_money() -> dict:
    """
    전 유저 시드머니 초기화 (워커 스레드에서 실행).

    Session을 이 함수 안에서 열고 닫아 생성·commit·close가 한 스레드에
    머물게 한다 (SQLAlchemy Session은 스레드 간 공유를 전제하지 않는다).
    """
    from models import User, Holding, Transaction
    from game_config import GameConfig

    db = SessionLocal()
    try:
        # 보유 주식 전량 삭제
        deleted_holdings = db.query(Holding).delete()
        # 거래 내역 전량 삭제
        deleted_transactions = db.query(Transaction).delete()
        # 모든 유저 현금 + 초기자금 리셋
        new_cash = GameConfig.INITIAL_CASH
        updated_users = db.query(User).update(
            {
                User.cash: new_cash,
                User.initial_cash: new_cash,
            }
        )
        db.commit()
        logger.info(
            f"시드머니 초기화 완료: {updated_users}명 유저 → {new_cash:,}원, "
            f"보유주식 {deleted_holdings}건 삭제, 거래내역 {deleted_transactions}건 삭제"
        )
        return {
            "success": True,
            "message": "시드머니 초기화 완료",
            "data": {
                "updated_users": updated_users,
                "new_seed_money": new_cash,
                "deleted_holdings": deleted_holdings,
                "deleted_transactions": deleted_transactions,
            },
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@app.post("/admin/reset-seed")
async def admin_reset_seed(
    request: Request, authorization: Optional[str] = Header(None, alias="Authorization")
):
    """
    기존 유저 시드머니 초기화 (보유주식/거래내역 정리 + 현금 리셋)

    curl -X POST http://localhost:8000/admin/reset-seed \
         -H "Content-Type: application/json" \
         -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
         -d '{"confirm": "RESET_SEED_MONEY"}'
    """
    try:
        if not authorization:
            raise HTTPException(status_code=401, detail="인증 토큰이 필요합니다.")

        try:
            scheme, token = authorization.split()
            if scheme.lower() != "bearer":
                raise ValueError("Invalid scheme")
        except ValueError:
            raise HTTPException(status_code=401, detail="잘못된 인증 형식입니다.")

        if not secrets.compare_digest(token, SecurityConfig.ADMIN_TOKEN):
            raise HTTPException(status_code=403, detail="권한이 없습니다.")

        body = await request.json()
        confirm = body.get("confirm", "")

        if confirm != "RESET_SEED_MONEY":
            return {
                "success": False,
                "message": "시드머니 초기화를 확인하려면 confirm 필드에 'RESET_SEED_MONEY'를 입력하세요.",
            }

        # 전 유저 대상 UPDATE/DELETE라 오래 걸린다. Session은 생성·쿼리·
        # commit/rollback·close가 모두 같은 스레드에서 끝나야 하므로
        # 워커 함수 안에서 열고 닫는다.
        result = await run_in_threadpool(_reset_seed_money)
        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"시드머니 초기화 에러: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


# ===========================================
# 메인 실행
# ===========================================
if __name__ == "__main__":
    # 개발 모드에서만 reload 활성화
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", 8000)),
        reload=SecurityConfig.DEV_MODE,
    )
