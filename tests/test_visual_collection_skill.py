"""Image-backed collection and awakening smoke tests through Kakao /skill."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
import enhance_classes as ec
import main
from enhance_art import CLASS_ART, FAMILIES
from enhance_config import EnhanceConfig
from models import Base, ClassCollection, User
from security import SecurityConfig
from services.collection_service import CollectionService
from settings import AssetConfig
from tests.test_kakao_spec_compliance import assert_valid_skill_response

USER = "collection-viewer"
OTHER = "unrelated-player"
BASE_URL = "https://example.com"
LOCKED = "/art/ui/locked.webp"


@pytest.fixture
def game(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'collection.db'}")
    factory = sessionmaker(bind=engine)
    Base.metadata.create_all(engine)
    with factory() as session:
        session.add_all(
            [
                User(
                    kakao_id=USER,
                    nickname="수집가",
                    cash=500_000_000,
                    initial_cash=500_000_000,
                    enhance_level=20,
                    enhance_job="scalper",
                    enhance_rarity="epic",
                ),
                User(
                    kakao_id=OTHER,
                    nickname="다른 유저",
                    cash=500_000_000,
                    initial_cash=500_000_000,
                ),
            ]
        )
        # Highest rarity at growth 2; highest growth at lower rarity 6.
        # They must NOT be combined into unseen myth/g6.
        records = [("scalper", "myth", 2), ("scalper", "normal", 6)]
        records += [("scalper", "epic", g) for g in range(1, 6)]
        for job, rarity, growth in records:
            session.add(
                ClassCollection(kakao_id=USER, job=job, rarity=rarity, growth=growth)
            )
        # This other player's discovery must not appear anywhere for USER.
        another = next(job for job in ec.classes_of("trader") if job != "scalper")
        session.add(
            ClassCollection(kakao_id=OTHER, job=another, rarity="myth", growth=6)
        )
        session.commit()

    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(SecurityConfig, "SKILL_API_KEY", "visual-test-key")
    monkeypatch.setattr(SecurityConfig, "SKILL_API_KEY_HEADER", "X-Skill-Key")
    monkeypatch.setattr(main, "rate_limiter", main.RateLimiter())
    monkeypatch.setattr(AssetConfig, "BASE_URL", BASE_URL)
    monkeypatch.setattr(AssetConfig, "EXT", "webp")
    client = TestClient(main.app, headers={"X-Skill-Key": "visual-test-key"})
    yield client, factory, another
    client.close()
    engine.dispose()


def skill(game, utterance, group=False, user=USER):
    client, _, _ = game
    payload = {
        "userRequest": {
            "user": {"id": user, "properties": {"nickname": "수집가"}},
            "utterance": utterance,
        }
    }
    if group:
        payload["userRequest"]["chat"] = {"properties": {"botGroupKey": "test-room"}}
    response = client.post("/skill", json=payload)
    assert response.status_code == 200
    resp = response.json()
    assert_valid_skill_response(resp, utterance, in_group=group)
    assert len(resp["template"]["outputs"]) == 1
    assert len(response.content) < 4000
    return resp["template"]["outputs"][0]


def assert_art(client, url, path):
    assert url == BASE_URL + path
    response = client.get(urlsplit(url).path)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/webp"
    assert response.content[:4] == b"RIFF"


@pytest.mark.parametrize("group", [False, True])
def test_awakening_overview_correct_current_art_preserves_controls(game, group):
    card = skill(game, "/각성", group)["basicCard"]
    growth = ec.growth_stage(
        20, EnhanceConfig.MAX_LEVEL, EnhanceConfig.CLASS_LEVEL_THRESHOLD
    )
    assert_art(
        game[0], card["thumbnail"]["imageUrl"], f"/art/scalper__epic__g{growth}.webp"
    )
    assert "Lv.20/30" in card["title"]
    assert "에픽" in card["description"]
    assert "다음 각성" in card["description"]
    assert card["description"].count("\n") <= 4
    assert {button["messageText"] for button in card["buttons"]} == {
        "/각성 시도",
        "/출석",
        "/예측",
    }


def test_awakening_novice_and_maxed(game):
    _, factory, _ = game
    with factory() as s:
        user = s.get(User, USER)
        user.enhance_level = 0
        user.enhance_job = None
        user.enhance_rarity = None
        s.commit()
    card = skill(game, "/각성")["basicCard"]
    novice = ec.novice_stage(0, EnhanceConfig.CLASS_LEVEL_THRESHOLD)
    assert_art(
        game[0],
        card["thumbnail"]["imageUrl"],
        f"/art/{ec.novice_art_stem(novice)}.webp",
    )
    assert "Lv.10 직군 배정" in card["description"]
    with factory() as s:
        user = s.get(User, USER)
        user.enhance_level = 30
        user.enhance_job = "scalper"
        user.enhance_rarity = "myth"
        s.commit()
    card = skill(game, "/각성")["basicCard"]
    assert "만렙 달성" in card["description"]
    assert all(b["messageText"] != "/각성 시도" for b in card["buttons"])


@pytest.mark.parametrize("group", [False, True])
def test_summary_two_pages_all_families_and_generic_locked(game, group):
    first = skill(game, "/도감", group)["listCard"]
    second = skill(game, "/도감 2", group)["listCard"]
    all_items = first["items"] + second["items"]
    assert len(first["items"]) == len(second["items"]) == 4
    assert all(
        f"/도감 {name}" in {i["messageText"] for i in all_items}
        for name, _ in FAMILIES.values()
    )
    assert "7/1200" in first["header"]["title"]
    assert "직군 1/40" in first["header"]["title"]
    assert "1/2" in first["header"]["title"]
    assert "2/2" in second["header"]["title"]
    assert first["items"][0]["imageUrl"].endswith("scalper__myth__g2.webp")
    assert all(i["imageUrl"].endswith(LOCKED) for i in all_items[1:])
    assert_art(game[0], all_items[1]["imageUrl"], LOCKED)
    assert "/도감 2" in {b["messageText"] for b in first["buttons"]}
    assert "/도감 1" in {b["messageText"] for b in second["buttons"]}
    assert "/비밀도감" in {b["messageText"] for b in first["buttons"]}
    assert "/비밀도감" in {b["messageText"] for b in second["buttons"]}


@pytest.mark.parametrize("group", [False, True])
def test_family_images_do_not_reveal_unrelated_player_or_unowned_art(game, group):
    other_key = game[2]
    family = skill(game, "/도감 트레이더", group)["listCard"]
    assert len(family["items"]) == 5
    visible = [i for i in family["items"] if i.get("action") == "message"]
    assert len(visible) == 1
    assert visible[0]["messageText"] == "/도감 직군 scalper"
    assert_art(game[0], visible[0]["imageUrl"], "/art/scalper__myth__g2.webp")
    for item in family["items"]:
        if item not in visible:
            assert "미발견" in item["title"]
            assert item["imageUrl"].endswith(LOCKED)
            assert CLASS_ART[other_key][1] not in item["title"]
            assert "messageText" not in item
    # On the other user's own request, their collection becomes visible.
    own = skill(game, "/도감 trader", group, user=OTHER)["listCard"]
    assert any(i.get("messageText") == f"/도감 직군 {other_key}" for i in own["items"])


@pytest.mark.parametrize("group", [False, True])
def test_full_collection_can_browse_every_owned_variant(game, group):
    card = skill(game, "/도감 직군 scalper", group)["basicCard"]
    assert_art(game[0], card["thumbnail"]["imageUrl"], "/art/scalper__myth__g2.webp")
    assert "소장 7/30칸" in card["description"]
    assert "/도감 직군 scalper 1" in {b["messageText"] for b in card["buttons"]}
    first = skill(game, "/도감 직군 scalper 1", group)["listCard"]
    second = skill(game, "/도감 직군 scalper 2", group)["listCard"]
    assert len(first["items"]) == 5 and len(second["items"]) == 2
    variants = first["items"] + second["items"]
    assert len({item["imageUrl"] for item in variants}) == 7
    for item in variants:
        assert item["action"] == "message"
        opened = skill(game, item["messageText"], group)["basicCard"]
        assert opened["thumbnail"]["imageUrl"] == item["imageUrl"]
    locked = skill(game, "/도감 직군 scalper myth 6", group)["textCard"]
    assert locked["title"] == "🔒 미발견 외형"
    hidden = skill(game, f"/도감 직군 {game[2]}", group)["textCard"]
    assert hidden["title"] == "🔒 미발견 직군"


@pytest.mark.parametrize("base_url", ["", "http://example.com"])
def test_invalid_or_missing_art_origin_falls_back(game, monkeypatch, base_url):
    monkeypatch.setattr(AssetConfig, "BASE_URL", base_url)
    assert "textCard" in skill(game, "/각성")
    assert "textCard" in skill(game, "/도감 직군 scalper")
    for command in ("/도감", "/도감 트레이더", "/도감 직군 scalper 1"):
        items = skill(game, command)["listCard"]["items"]
        assert all("imageUrl" not in i for i in items)


def test_missing_local_art_files_do_not_emit_broken_urls(game, monkeypatch, tmp_path):
    monkeypatch.setattr(AssetConfig, "DIRECTORY", str(tmp_path / "missing"))
    assert "textCard" in skill(game, "/각성")
    assert "textCard" in skill(game, "/도감 직군 scalper")
    assert all("imageUrl" not in i for i in skill(game, "/도감")["listCard"]["items"])


@pytest.mark.parametrize(
    "command",
    [
        "/도감 0",
        "/도감 99",
        "/도감 999999999999999999999",
        "/도감 트레이더 0",
        "/도감 직군 scalper 0",
        "/도감 직군 scalper myth 9999999",
        "/도감 직군 ../settings",
        "/도감 직군 missing",
    ],
)
def test_invalid_pages_and_unowned_variants_are_safe(game, command):
    card = skill(game, command)["textCard"]
    assert "thumbnail" not in card
    assert all("https://" not in str(v) for v in card.values())


def test_invalid_stale_records_not_counted(game):
    _, factory, _ = game
    with factory() as session:
        session.add_all(
            [
                ClassCollection(kakao_id=USER, job="scalper", rarity="bad", growth=1),
                ClassCollection(
                    kakao_id=USER, job="scalper", rarity="normal", growth=99
                ),
            ]
        )
        session.commit()
        summary = CollectionService.get_summary(session, USER)
        assert summary["owned"] == 7
        details = CollectionService.get_family_detail(session, USER, "trader")
        scalper = next(j for j in details["jobs"] if j["job"] == "scalper")
        assert scalper["owned"] == 7
        assert len(scalper["variants"]) == 7
