"""Daily cosmetic dungeon: deterministic UI, replay-safe persistence, no economy change."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.dialects import postgresql, sqlite

import main
from models import Base, DungeonVisit, User, ClassCollection
from security import SecurityConfig
from services import dungeon_service
from services.collection_service import CollectionService
from services.dungeon_service import DungeonService, DungeonState, RELICS
from settings import AssetConfig, normalize_database_url
from tests.test_kakao_spec_compliance import assert_valid_skill_response

DAY = date(2027, 1, 4)


@pytest.fixture
def clock(monkeypatch):
    state = {"day": DAY}
    monkeypatch.setattr(dungeon_service, "today_kst", lambda: state["day"])
    return state


def select_path(db, uid, state, path):
    return DungeonService.choose(db, uid, str(state.day), state.nonce, "path", path)


def select_relic(db, uid, state, key):
    return DungeonService.choose(db, uid, str(state.day), state.nonce, "relic", key)


def finish(db, uid, key):
    state = DungeonService.enter(db, uid)
    assert state.error is None
    state = select_path(db, uid, state, RELICS[key].path)
    assert state.path == RELICS[key].path
    state = select_relic(db, uid, state, key)
    assert state.relic == key
    return state


def test_unknown_user_not_enrolled(db, clock):
    assert DungeonService.enter(db, "missing").error == "not_started"
    assert DungeonService.collection(db, "missing") is None
    assert db.query(DungeonVisit).count() == 0
    assert db.query(User).count() == 0


def test_two_steps_and_replays_do_not_double_award(db, test_user, clock):
    uid = test_user.kakao_id
    start = DungeonService.enter(db, uid)
    assert DungeonService.enter(db, uid) == start
    # forged second-step, malformed token/key, and cross-path choice never change
    assert select_relic(db, uid, start, "index").path is None
    assert (
        DungeonService.choose(db, uid, str(DAY), "../x", "path", "harbor").error
        == "stale"
    )
    assert (
        DungeonService.choose(db, uid, str(DAY), start.nonce, "path", "forged").error
        == "invalid"
    )
    route = select_path(db, uid, start, "harbor")
    assert select_path(db, uid, start, "veil") == route
    assert select_relic(db, uid, route, "ghost") == route
    complete = select_relic(db, uid, route, "index")
    assert complete.progress["index"] == 1
    for _ in range(4):
        assert select_relic(db, uid, route, "liquidity") == complete
        assert select_relic(db, uid, route, "index") == complete
    assert db.query(DungeonVisit).count() == 1
    assert complete.progress["liquidity"] == 0
    assert DungeonService.enter(db, uid) == complete


def test_day_boundary_and_cross_account_button(db, test_user, rich_user, clock):
    a, b = test_user.kakao_id, rich_user.kakao_id
    run_a = DungeonService.enter(db, a)
    run_b = DungeonService.enter(db, b)
    assert run_a.nonce != run_b.nonce
    assert select_path(db, b, run_a, "veil").error == "stale"
    assert DungeonService.enter(db, b).path is None
    run_a = select_path(db, a, run_a, "harbor")
    clock["day"] = DAY + timedelta(days=1)
    assert select_relic(db, a, run_a, "index").error == "stale"
    assert DungeonService.enter(db, a).path is None
    assert DungeonService.collection(db, a)["index"] == 0
    assert db.get(DungeonVisit, (a, DAY)).relic is None


def test_nonconsecutive_progress_and_no_economy_or_base_catalog_changes(
    db, test_user, clock
):
    uid = test_user.kakao_id
    # preserve existing monetary and normal collection state
    before = (
        test_user.cash,
        test_user.enhance_level,
        test_user.enhance_job,
        test_user.enhance_rarity,
        test_user.total_trades,
    )
    base_before = CollectionService.get_summary(db, uid)
    initial = DAY
    for key, spec in sorted(RELICS.items(), key=lambda x: x[1].threshold):
        for n in range(1, spec.threshold + 1):
            clock["day"] = clock["day"] + timedelta(days=2)
            state = finish(db, uid, key)
            assert state.progress[key] == n
        assert DungeonService.collection(db, uid)[key] == spec.threshold
    assert clock["day"] > initial + timedelta(days=20)
    count = sum(spec.threshold for spec in RELICS.values())
    assert db.query(DungeonVisit).count() == count
    clock["day"] += timedelta(days=1)
    assert not DungeonService.enter(db, uid).nonce
    assert db.query(DungeonVisit).count() == count
    db.refresh(test_user)
    after = (
        test_user.cash,
        test_user.enhance_level,
        test_user.enhance_job,
        test_user.enhance_rarity,
        test_user.total_trades,
    )
    assert before == after
    assert CollectionService.get_summary(db, uid) == base_before
    assert db.query(ClassCollection).count() == 0


def test_unlocked_relic_and_completed_path_cannot_waste_today(db, test_user, clock):
    uid = test_user.kakao_id
    finish(db, uid, "index")
    clock["day"] += timedelta(days=1)
    run = DungeonService.enter(db, uid)
    route = select_path(db, uid, run, "harbor")
    replay = select_relic(db, uid, route, "index")
    assert replay.relic is None
    assert select_relic(db, uid, route, "liquidity").progress["liquidity"] == 1
    for _ in range(RELICS["liquidity"].threshold - 1):
        clock["day"] += timedelta(days=1)
        finish(db, uid, "liquidity")
    clock["day"] += timedelta(days=1)
    run = DungeonService.enter(db, uid)
    assert select_path(db, uid, run, "harbor").path is None
    assert select_path(db, uid, run, "veil").path == "veil"


def test_db_constraint_rejects_illegal_route_relic(db, test_user, clock):
    uid = test_user.kakao_id
    db.add(
        DungeonVisit(
            kakao_id=uid, visit_date=DAY, nonce="0" * 32, path="veil", relic="index"
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    assert db.query(DungeonVisit).count() == 0


def test_sqlite_and_pg_cas_statement_dialect_compilation(monkeypatch, clock):
    """Compile the exact statements generated by service, not a handwritten lookalike."""
    from sqlalchemy.orm import Session
    from unittest.mock import Mock

    for name, dialect in [
        ("sqlite", sqlite.dialect()),
        ("postgresql", postgresql.dialect()),
    ]:
        session = Mock(spec=Session)
        session.get_bind.return_value = Mock(dialect=Mock(name=name))
        session.get_bind.return_value.dialect.name = name
        monkeypatch.setattr(
            DungeonService,
            "_state",
            classmethod(lambda cls, *_: DungeonState(DAY, "a" * 32, None, None, {})),
        )
        DungeonService.enter(session, "sample")
        statement = session.execute.call_args.args[0]
        sql = str(statement.compile(dialect=dialect))
        assert "INSERT INTO dungeon_visits" in sql
        assert "SELECT users.kakao_id" in sql
        assert "ON CONFLICT (kakao_id, visit_date) DO NOTHING" in sql
        session.execute.reset_mock()
        DungeonService.choose(session, "sample", str(DAY), "a" * 32, "relic", "ghost")
        sql = str(session.execute.call_args_list[0].args[0].compile(dialect=dialect))
        assert "UPDATE dungeon_visits SET relic=" in sql
        assert "dungeon_visits.kakao_id" in sql and "dungeon_visits.nonce" in sql
        assert "dungeon_visits.relic IS NULL" in sql
        assert "dungeon_visits AS dungeon_history" in sql


def _parallel(count, fn):
    barrier = Barrier(count)

    def run(i):
        barrier.wait(timeout=10)
        return fn(i)

    with ThreadPoolExecutor(max_workers=count) as executor:
        return list(executor.map(run, range(count)))


def _test_concurrency(factory, uid):
    with factory() as db:
        db.add(User(kakao_id=uid, cash=123, initial_cash=123))
        db.commit()

    def enter(_i):
        with factory() as db:
            return DungeonService.enter(db, uid)

    runs = _parallel(8, enter)
    assert all(r.error is None for r in runs)
    assert len({r.nonce for r in runs}) == 1
    run = runs[0]

    def choose_route(i):
        with factory() as db:
            return select_path(db, uid, run, ("harbor", "veil")[i % 2])

    routes = _parallel(8, choose_route)
    assert all(r.error is None for r in routes)
    assert len({r.path for r in routes}) == 1
    path = routes[0].path
    choices = [key for key, spec in RELICS.items() if spec.path == path]

    def claim(i):
        with factory() as db:
            return select_relic(db, uid, run, choices[i % 2])

    rewards = _parallel(12, claim)
    assert all(r.error is None for r in rewards)
    assert len({r.relic for r in rewards}) == 1
    assert all(sum(r.progress.values()) == 1 for r in rewards)
    with factory() as db:
        assert db.query(DungeonVisit).filter_by(kakao_id=uid).count() == 1
        assert db.get(User, uid).cash == 123


def test_simultaneous_sqlite_entries_choices_and_claims(tmp_path, clock):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'dungeon.db'}", connect_args={"timeout": 5}
    )
    Base.metadata.create_all(engine)
    try:
        _test_concurrency(sessionmaker(bind=engine), "sqlite-dungeon")
    finally:
        engine.dispose()


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="local PostgreSQL integration URL not configured",
)
def test_simultaneous_pg_entries_choices_and_claims(clock):
    import uuid

    engine = create_engine(
        normalize_database_url(os.environ["TEST_DATABASE_URL"]), pool_size=12
    )
    Base.metadata.create_all(engine)
    uid = "dungeon-" + uuid.uuid4().hex
    try:
        _test_concurrency(sessionmaker(bind=engine), uid)
    finally:
        # Only this synthetic test account; caller supplies an isolated testing DB.
        with engine.begin() as conn:
            conn.execute(
                DungeonVisit.__table__.delete().where(DungeonVisit.kakao_id == uid)
            )
            conn.execute(User.__table__.delete().where(User.kakao_id == uid))
        engine.dispose()


@pytest.mark.parametrize("group_key", [None, "synthetic-dungeon-room"])
def test_actual_skill_entrypoint_buttons_images_fallback_and_group_identity(
    tmp_path, monkeypatch, clock, group_key
):
    engine = create_engine(f"sqlite:///{tmp_path / 'skill.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main, "rate_limiter", main.RateLimiter())
    monkeypatch.setattr(SecurityConfig, "SKILL_API_KEY", "dungeon-test-key")
    monkeypatch.setattr(SecurityConfig, "SKILL_API_KEY_HEADER", "X-Skill-Key")
    monkeypatch.setattr(AssetConfig, "BASE_URL", "https://example.invalid")
    monkeypatch.setattr(AssetConfig, "DIRECTORY", str(tmp_path))
    monkeypatch.setattr(AssetConfig, "EXT", "webp")
    (
        tmp_path / "secret_index.webp"
    ).touch()  # existence-only; actual generated asset validated at integration
    client = TestClient(main.app, headers={"X-Skill-Key": "dungeon-test-key"})
    # Disable rate limiter only for rapid sequential synthetic button replay test.
    monkeypatch.setattr(main.rate_limiter, "is_allowed", lambda _: True)

    def post(command, uid="synthetic-dungeon-user"):
        r = client.post(
            "/skill",
            json={
                "userRequest": {
                    "user": {"id": uid, "properties": {"nickname": "테스트 개미"}},
                    "utterance": command,
                    "chat": {"properties": {"botGroupKey": group_key}},
                }
            },
        )
        assert r.status_code == 200
        payload = r.json()
        assert_valid_skill_response(payload, command, in_group=bool(group_key))
        return payload["template"]["outputs"][0]

    try:
        assert "먼저" in post("/던전")["textCard"]["description"]
        welcome = post("/시작")["textCard"]
        starter = {b["messageText"]: b["label"] for b in welcome["buttons"]}
        assert len(starter) == 3
        assert welcome["buttonLayout"] == "vertical"
        assert starter == {
            "/출석": "출석 +30만",
            "/보물상자": "보물상자",
            "/던전": "오늘의 던전",
        }
        post("/시작", "other-dungeon-user")
        returned = post("/시작")["textCard"]
        assert {b["messageText"] for b in returned["buttons"]} == {
            "/출석",
            "/포트폴리오",
        }
        assert returned["buttonLayout"] == "horizontal"
        dungeon_action = next(
            button["messageText"]
            for button in welcome["buttons"]
            if button["label"] == "오늘의 던전"
        )
        card = post(dungeon_action)["textCard"]
        assert "1/2" in card["title"]
        harbor = next(
            b["messageText"] for b in card["buttons"] if "harbor" in b["messageText"]
        )
        post("/던전", "other-dungeon-user")
        wrong = post(harbor, "other-dungeon-user")["textCard"]
        assert "다른" in wrong["description"]
        card = post(harbor)["textCard"]
        assert "2/2" in card["title"] and "0/1" in card["description"]
        index = next(
            b["messageText"] for b in card["buttons"] if "index" in b["messageText"]
        )
        winner = post(index)["basicCard"]
        assert (
            winner["thumbnail"]["imageUrl"]
            == "https://example.invalid/art/secret_index.webp"
        )
        assert winner["thumbnail"]["fixedRatio"] is True
        assert post(index)["basicCard"] == winner
        book = post("/비밀도감")["listCard"]
        assert book["header"]["title"].endswith("1/4")
        owned = book["items"][0]
        assert owned["imageUrl"].endswith("secret_index.webp")
        assert all("imageUrl" not in item for item in book["items"][1:])
        assert post(owned["messageText"])["basicCard"]["thumbnail"][
            "imageUrl"
        ].endswith("secret_index.webp")
        assert (
            "🔒" in post("/비밀도감 index", "other-dungeon-user")["textCard"]["title"]
        )
        (tmp_path / "secret_index.webp").unlink()
        assert "획득 완료" in post(owned["messageText"])["textCard"]["description"]
        with factory() as db:
            assert (
                db.query(DungeonVisit)
                .filter_by(kakao_id="synthetic-dungeon-user", relic="index")
                .count()
                == 1
            )
            assert (
                db.query(DungeonVisit)
                .filter_by(kakao_id="other-dungeon-user", relic=None)
                .count()
                == 1
            )
    finally:
        client.close()
        engine.dispose()
