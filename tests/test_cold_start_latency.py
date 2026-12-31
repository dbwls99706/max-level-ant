"""네트워크 워밍업과 카카오 스킬 readiness 분리 회귀 테스트.

실제 HTTP 엔드포인트를 TestClient로 두드리되 외부 KIS와 DB는 로컬 가짜를 쓴다.
Event로 인과관계를 확인하고 느린 상류 호출 종료 전에도 요청이 완료되는지 검증한다.
"""

import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
import main
from market_calendar import KST
from models import User
from security import SecurityConfig
from services import stock_service
from services.stock_service import KISAPIClient, StockService
from settings import KISConfig, SkillConfig
from utils import budget


class FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


@pytest.fixture
def cold_app(monkeypatch, tmp_path):
    # DB 초기화 및 cache 로드도 실제 로컬 DB에 수행한다. 운영 연결 금지.
    engine = create_engine(f"sqlite:///{tmp_path / 'cold-start.db'}")
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(stock_service, "SessionLocal", factory)
    monkeypatch.setattr(SecurityConfig, "DEV_MODE", False)
    monkeypatch.setattr(SecurityConfig, "SKILL_API_KEY", "test-only-key")
    monkeypatch.setattr(SecurityConfig, "SKILL_API_KEY_HEADER", "X-Skill-Key")
    monkeypatch.setattr(main, "rate_limiter", main.RateLimiter())
    monkeypatch.setattr(KISConfig, "APP_KEY", "fake-key")
    monkeypatch.setattr(KISConfig, "APP_SECRET", "fake-secret")
    monkeypatch.setattr(KISConfig, "REFRESH_INTERVAL", 45)
    monkeypatch.setattr(KISAPIClient, "_access_token", None)
    monkeypatch.setattr(KISAPIClient, "_token_expires_at", None)
    monkeypatch.setattr(StockService, "_cache_loaded", False)
    monkeypatch.setattr(StockService, "_dynamic_stocks_by_name", {})
    monkeypatch.setattr(StockService, "_dynamic_stocks_by_code", {})
    StockService._price_cache.clear()
    stock_service._rank_cache.clear()
    stock_service._circuit_breaker.reset()
    stock_service._rank_circuit_breaker.reset()
    KISAPIClient.clear_rank_demand()
    # 예상하지 못한 외부 통신 경로도 전체 테스트에서 절대로 나가지 않는다.
    monkeypatch.setattr(
        stock_service._http,
        "post",
        MagicMock(side_effect=AssertionError("unexpected token HTTP")),
    )
    monkeypatch.setattr(
        stock_service._http,
        "get",
        MagicMock(side_effect=AssertionError("unexpected KIS HTTP")),
    )
    yield factory
    KISAPIClient.clear_rank_demand()
    stock_service._rank_cache.clear()
    stock_service._circuit_breaker.reset()
    stock_service._rank_circuit_breaker.reset()
    engine.dispose()


def skill(client, command, user="cold-start-test"):
    response = client.post(
        "/skill",
        headers={"X-Skill-Key": "test-only-key"},
        json={"userRequest": {"user": {"id": user}, "utterance": command}},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["version"] == "2.0"
    assert result["template"]["outputs"]
    return result


def _wait_until(predicate, limit=3):
    until = time.monotonic() + limit
    while time.monotonic() < until:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_slow_kis_token_does_not_block_startup_or_local_skill(cold_app, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_post(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(8), "느린 HTTP 모의 호출 안전 제한 초과"
            return FakeResponse({"access_token": "fake-token", "expires_in": 86400})
        finally:
            finished.set()

    monkeypatch.setattr(stock_service._http, "post", slow_post)
    monkeypatch.setattr(
        stock_service._http,
        "get",
        lambda *a, **k: FakeResponse({"rt_cd": "0", "output": []}),
    )
    started = time.monotonic()
    try:
        with TestClient(main.app) as client:
            startup_elapsed = time.monotonic() - started
            assert entered.wait(2), "워밍업 태스크가 시작되지 않았다"
            assert not finished.is_set(), "readiness가 KIS 토큰 완료를 기다렸다"
            assert client.get("/health").json() == {
                "status": "healthy",
                "db": "connected",
            }
            assert "/시작" in str(skill(client, ""))
            assert "/도움말" in str(skill(client, ""))
            skill(client, "/도움말")
            assert "만렙개미에 오신 것을 환영합니다" in str(skill(client, "/시작"))
            assert not finished.is_set(), "로컬 스킬이 KIS 네트워크를 기다렸다"
            assert startup_elapsed < 2
            with cold_app() as session:
                assert session.get(User, "cold-start-test") is not None
            # 토큰 워밍업이 보유한 락 때문에 가격 요청 전체가 오래 걸리지 않게 한다.
            monkeypatch.setattr(SkillConfig, "RESPONSE_BUDGET", 0.65)
            start_price = time.monotonic()
            price = skill(client, "/시세 삼성전자")
            assert "시세를 잠시 불러올 수 없어요" in str(price)
            assert time.monotonic() - start_price < 2
            assert not finished.is_set()
            release.set()
            assert _wait_until(lambda: not StockService._rank_refresh_lock.locked())
    finally:
        release.set()
        assert _wait_until(lambda: not StockService._rank_refresh_lock.locked())


def test_shutdown_stops_future_rank_jobs_without_duplicate_work(cold_app, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = []
    stop_holder = []
    stopped = threading.Event()
    worker_finished = threading.Event()
    original_refresh = StockService.refresh_rankings

    def observed_refresh(stop):
        stop_holder.append(stop)
        try:
            return original_refresh(stop)
        finally:
            worker_finished.set()

    monkeypatch.setattr(StockService, "refresh_rankings", observed_refresh)

    def release_on_shutdown():
        if _wait_until(lambda: stop_holder and stop_holder[0].is_set()):
            stopped.set()
        release.set()

    def slow_rank(market, blng_cls_code, timeout_cap=None):
        calls.append((market, blng_cls_code))
        entered.set()
        assert release.wait(8)
        return []

    monkeypatch.setattr(KISAPIClient, "get_volume_rank", slow_rank)
    try:
        with TestClient(main.app) as client:
            assert entered.wait(2)
            assert "/시작" in str(skill(client, ""))
            assert original_refresh() == 0, "워밍업 중 중복 실행"
            assert len(calls) == 1
            releaser = threading.Thread(target=release_on_shutdown, daemon=True)
            releaser.start()
        # 실제 stop signal이 worker에게 보인 후 반환하도록 동기화한다.
        releaser.join(timeout=3)
        assert stopped.is_set(), "종료 신호가 worker에 전달되지 않았다"
        assert worker_finished.wait(3)
        assert not StockService._rank_refresh_lock.locked()
        assert len(calls) == 1
    finally:
        release.set()
        assert _wait_until(lambda: not StockService._rank_refresh_lock.locked())


def test_background_disabled_uses_no_startup_kis(cold_app, monkeypatch):
    monkeypatch.setattr(KISConfig, "REFRESH_INTERVAL", 0)
    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
        assert "/시작" in str(skill(client, ""))
        assert not stock_service._http.post.called
        assert not stock_service._http.get.called


def test_idle_demand_is_not_extended_by_rank_refresh(monkeypatch):
    now = [100.0]
    # keep time for test isolated from cachetools internals
    monkeypatch.setattr(
        stock_service, "time", SimpleNamespace(monotonic=lambda: now[0])
    )
    monkeypatch.setattr(KISConfig, "RANK_CACHE_TTL", 180)
    KISAPIClient.clear_rank_demand()
    # cached return avoids network and demonstrates request path demand recording
    monkeypatch.setattr(
        stock_service._rank_cache, "get_fresh", lambda k: [{"name": "a"}]
    )
    try:
        assert not KISAPIClient.has_recent_rank_demand()
        KISAPIClient.get_volume_rank("J", timeout_cap=40)
        assert not KISAPIClient.has_recent_rank_demand()
        with budget.request_budget(1):
            KISAPIClient.get_volume_rank("J")
        assert KISAPIClient.has_recent_rank_demand()
        now[0] += 179
        KISAPIClient.get_volume_rank("J", timeout_cap=40)
        assert KISAPIClient.has_recent_rank_demand()
        now[0] += 1
        assert not KISAPIClient.has_recent_rank_demand(), "배경 조회가 수요를 연장했다"
    finally:
        KISAPIClient.clear_rank_demand()


def test_stale_rank_preserves_receipt_label(cold_app, monkeypatch):
    # 백그라운드가 이미 캐시를 채웠다. 이후 KIS 실패/TTL 만료 시 조회 시각은 갱신되지 않는다.
    monkeypatch.setattr(KISConfig, "REFRESH_INTERVAL", 0)
    monkeypatch.setattr(KISAPIClient, "_access_token", "test-token")
    monkeypatch.setattr(
        KISAPIClient,
        "_token_expires_at",
        datetime.now(timezone.utc) + timedelta(hours=1),
    )
    response = FakeResponse(
        {
            "rt_cd": "0",
            "output": [
                {
                    "mksc_shrn_iscd": "005930",
                    "hts_kor_isnm": "삼성전자",
                    "stck_prpr": "70000",
                    "prdy_ctrt": "1.5",
                    "acml_vol": "1000",
                    "acml_tr_pbmn": "70000000",
                }
            ],
        }
    )
    monkeypatch.setattr(stock_service._http, "get", lambda *a, **k: response)
    rank = KISAPIClient.get_volume_rank("J")
    assert rank and rank[0]["_rank_received_at"]
    stock_service._rank_cache._fresh.clear()
    # context 진입 전까지 배경 갱신을 비활성화한다. 요청에서는 캐시만 읽도록 한다.
    with TestClient(main.app) as client:
        monkeypatch.setattr(KISConfig, "REFRESH_INTERVAL", 45)
        mocked_get = MagicMock(side_effect=AssertionError("rank skill called KIS"))
        monkeypatch.setattr(stock_service._http, "get", mocked_get)
        got = str(skill(client, "/급등"))
        receipt = datetime.fromisoformat(rank[0]["_rank_received_at"]).astimezone(KST)
        expected = f"마지막 조회 {receipt:%m.%d %H:%M} KST"
        assert "오늘의" not in got
        assert expected in got and "마지막 조회" in got
        mocked_get.assert_not_called()
