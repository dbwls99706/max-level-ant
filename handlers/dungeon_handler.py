"""하루 두 번의 선택으로 비밀 외형 조각을 모으는 독립형 가상 시장 던전."""

from pathlib import Path
from typing import Dict

from sqlalchemy.exc import SQLAlchemyError

from services.dungeon_service import DungeonService, DungeonState, RELICS, PATHS, SCENES
from settings import AssetConfig
from utils import KakaoResponse
from .base_handler import BaseHandlerMixin


def _button(label: str, message: str) -> dict:
    return {"label": label, "action": "message", "messageText": message}


def _reward_art(key: str) -> str:
    """이미지가 배포되지 않았다면 깨진 카드 대신 기존 텍스트 fallback."""
    if key not in RELICS or not AssetConfig.BASE_URL.startswith("https://"):
        return ""
    stem = f"secret_{key}"
    if not (Path(AssetConfig.DIRECTORY) / f"{stem}.{AssetConfig.EXT}").is_file():
        return ""
    return AssetConfig.image_url(stem)


class DungeonHandlerMixin(BaseHandlerMixin):
    def handle_dungeon(self) -> Dict:
        parts = self.utterance.split()
        if parts == ["/던전"]:
            state = DungeonService.enter(self.db, self.kakao_id)
        elif len(parts) == 5 and parts[0] == "/던전":
            _, phase, day, nonce, choice = parts
            state = DungeonService.choose(
                self.db, self.kakao_id, day, nonce, phase, choice
            )
        else:
            return self._dungeon_error("invalid")
        if state.error:
            return self._dungeon_error(state.error)
        return self._dungeon_card(state)

    def _dungeon_error(self, code: str) -> Dict:
        if code == "not_started":
            return KakaoResponse.text_with_buttons(
                "먼저 게임을 시작해 주세요.", [_button("시작", "/시작")]
            )
        texts = {
            "stale": "지난 탐험 또는 다른 개미의 버튼입니다. 내 던전으로 돌아가세요.",
            "invalid": "오늘의 던전에서 선택해 주세요.",
            "unavailable": "잠깐 막혔어요. 잠시 후 다시 시도해 주세요.",
        }
        return KakaoResponse.text_with_buttons(
            texts.get(code, texts["unavailable"]), [_button("내 던전", "/던전")]
        )

    @staticmethod
    def _choice_command(state: DungeonState, phase: str, key: str) -> str:
        return f"/던전 {phase} {state.day.isoformat()} {state.nonce} {key}"

    def _dungeon_card(self, state: DungeonState) -> Dict:
        collection_button = _button("비밀 도감", "/비밀도감")
        if state.relic:
            key = state.relic
            spec = RELICS[key]
            count = state.progress[key]
            unlocked = count >= spec.threshold
            title = (
                f"{spec.emoji} {spec.name} 발견 완료"
                if unlocked
                else "✦ 새로운 흔적 발견"
            )
            description = f"{spec.name} {count}/{spec.threshold}\n오늘의 탐험 완료 · 내일 다시 열려요."
            image = _reward_art(key) if unlocked else ""
            buttons = [collection_button, _button("각성", "/각성")]
            if image:
                return KakaoResponse.basic_card(
                    title,
                    description,
                    image,
                    buttons,
                    image_size=AssetConfig.image_size(),
                )
            return KakaoResponse.text_card(title, description, buttons)

        incomplete = {
            key for key, spec in RELICS.items() if state.progress[key] < spec.threshold
        }
        if not incomplete:
            return KakaoResponse.text_card(
                "✦ 비밀 도감 완성", "모든 외형을 발견했어요!", [collection_button]
            )
        if state.path is None:
            buttons = [
                _button(label, self._choice_command(state, "path", key))
                for key, (label, _) in PATHS.items()
                if any(RELICS[r].path == key for r in incomplete)
            ]
            descriptions = [
                f"{label}: {guide}"
                for key, (label, guide) in PATHS.items()
                if any(RELICS[r].path == key for r in incomplete)
            ]
            scene = SCENES[state.day.toordinal() % len(SCENES)]
            return KakaoResponse.text_card(
                "✦ 오늘의 던전 1/2",
                f"{scene}\n"
                + "\n".join(descriptions)
                + "\n하루 한 경로 · 가상 탐험 · 골드 소모 없음",
                [*buttons, collection_button],
            )

        choices = [
            key
            for key, spec in RELICS.items()
            if spec.path == state.path and key in incomplete
        ]
        # Never switch paths after a choice; that protects against re-delivery.
        if not choices:
            return KakaoResponse.text_card(
                "오늘의 경로",
                "이 경로의 외형을 모두 발견했어요. 내일 새 경로를 선택해 주세요.",
                [collection_button],
            )
        lines = [
            f"{RELICS[key].action} → {RELICS[key].name} ({state.progress[key]}/{RELICS[key].threshold})"
            for key in choices
        ]
        buttons = [
            _button(RELICS[key].action, self._choice_command(state, "relic", key))
            for key in choices
        ]
        return KakaoResponse.text_card(
            f"{PATHS[state.path][0]} 2/2",
            "\n".join(lines) + "\n선택한 외형의 흔적 +1 (확정)",
            [*buttons, collection_button],
        )

    def handle_secret_collection(self) -> Dict:
        parts = self.utterance.split()
        if not parts or parts[0] != "/비밀도감" or len(parts) > 2:
            return self._dungeon_error("invalid")
        try:
            progress = DungeonService.collection(self.db, self.kakao_id)
        except SQLAlchemyError:
            return self._dungeon_error("unavailable")
        if progress is None:
            return self._dungeon_error("not_started")
        collection_button = _button("비밀 도감", "/비밀도감")
        dungeon_button = _button("오늘의 던전", "/던전")
        if len(parts) == 2:
            key = parts[1]
            spec = RELICS.get(key)
            if spec is None:
                return self._dungeon_error("invalid")
            count = progress[key]
            if count < spec.threshold:
                return KakaoResponse.text_card(
                    f"🔒 {spec.name}",
                    f"흔적 {count}/{spec.threshold}\n{PATHS[spec.path][0]}에서 발견",
                    [dungeon_button, collection_button],
                )
            image = _reward_art(key)
            title = f"{spec.emoji} {spec.name}"
            description = "비밀 외형 · 획득 완료\n외형 수집 전용 (능력치 변화 없음)"
            if image:
                return KakaoResponse.basic_card(
                    title,
                    description,
                    image,
                    [collection_button, dungeon_button],
                    image_size=AssetConfig.image_size(),
                )
            return KakaoResponse.text_card(
                title, description, [collection_button, dungeon_button]
            )

        acquired = sum(progress[key] >= spec.threshold for key, spec in RELICS.items())
        items = []
        for key, spec in sorted(RELICS.items(), key=lambda item: item[1].threshold):
            owned = progress[key] >= spec.threshold
            item = {
                "title": f"{spec.emoji if owned else '🔒'} {spec.name}",
                "description": "획득 완료"
                if owned
                else f"흔적 {progress[key]}/{spec.threshold}",
                "action": "message",
                "messageText": f"/비밀도감 {key}",
            }
            if owned:
                image = _reward_art(key)
                if image:
                    item["imageUrl"] = image
            items.append(item)
        # List item taps are supported by the channel/group wrappers; also include
        # two obvious buttons so an older client can always return to the game.
        return KakaoResponse.list_card(
            f"✦ 비밀 도감 {acquired}/{len(RELICS)}",
            items,
            [dungeon_button, _button("일반 도감", "/도감")],
        )
