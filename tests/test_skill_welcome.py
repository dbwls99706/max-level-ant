import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import database
import main
from models import Base, ChatRoomMember, User
from security import SecurityConfig


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(SecurityConfig, "SKILL_API_KEY", "welcome-test-key")
    monkeypatch.setattr(SecurityConfig, "SKILL_API_KEY_HEADER", "X-Skill-Key")
    monkeypatch.setattr(main, "rate_limiter", main.RateLimiter())
    client = TestClient(main.app, headers={"X-Skill-Key": "welcome-test-key"})
    yield client
    client.close()


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"utterance": ""},
        {"utterance": None},
        {"chat": None},
        {"chat": {"properties": None}},
        {"chat": {"properties": "invalid"}},
        {"chat": "invalid"},
    ],
)
@pytest.mark.parametrize("properties", [{}, None, "invalid"])
def test_welcome_with_missing_or_invalid_optional_fields(client, fields, properties):
    response = client.post(
        "/skill",
        json={
            "userRequest": {
                "user": {"id": "welcome-test", "properties": properties},
                **fields,
            }
        },
    )

    assert response.status_code == 200
    card = response.json()["template"]["outputs"][0]["textCard"]
    assert "만렙개미에 오신 것을 환영합니다!" in card["description"]
    assert [button["messageText"] for button in card["buttons"]] == ["/시작", "/도움말"]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("{", "요청 형식을 확인할 수 없습니다."),
        ("[]", "요청 형식을 확인할 수 없습니다."),
        ('{"userRequest": null}', "유저 정보를 확인할 수 없습니다."),
        (
            '{"userRequest": {"user": ["welcome-test"]}}',
            "유저 정보를 확인할 수 없습니다.",
        ),
        (
            '{"userRequest": {"user": {"id": "welcome-test"}, "utterance": 123}}',
            "메시지 형식을 확인할 수 없습니다.",
        ),
    ],
)
def test_invalid_skill_requests_get_specific_responses(
    client, monkeypatch, body, message
):
    def unexpected_session():
        pytest.fail("잘못된 요청은 DB 세션을 열면 안 됩니다.")

    monkeypatch.setattr(main, "SessionLocal", unexpected_session)
    response = client.post("/skill", content=body)

    assert response.status_code == 200
    assert response.json()["template"]["outputs"] == [{"simpleText": {"text": message}}]


@pytest.mark.parametrize(
    ("nickname", "group_key", "expected_nickname", "expected_groups"),
    [
        ("테스트개미", "room/+A=", "테스트개미", ["room/+A="]),
        (42, {"unexpected": "room"}, None, []),
        (None, " ", None, []),
        (None, "room\x00", None, []),
        (None, "r" * 201, None, []),
    ],
)
def test_welcome_start_button_creates_user_with_valid_metadata(
    client,
    monkeypatch,
    tmp_path,
    nickname,
    group_key,
    expected_nickname,
    expected_groups,
):
    engine = create_engine(f"sqlite:///{tmp_path / 'welcome.db'}")
    session_factory = sessionmaker(bind=engine)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(main, "SessionLocal", session_factory)
    monkeypatch.setattr(database, "SessionLocal", session_factory)

    response = client.post(
        "/skill",
        json={
            "userRequest": {
                "user": {"id": "welcome-test", "properties": {"nickname": nickname}},
                "utterance": "/시작",
                "chat": {"properties": {"botGroupKey": group_key}},
            }
        },
    )

    assert response.status_code == 200
    card = response.json()["template"]["outputs"][0]["textCard"]
    assert "만렙개미에 오신 것을 환영합니다!" in card["description"]
    with session_factory() as session:
        assert session.get(User, "welcome-test").nickname == expected_nickname
        assert (
            session.scalars(select(ChatRoomMember.group_key)).all() == expected_groups
        )
    engine.dispose()
