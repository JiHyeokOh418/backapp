import random
from datetime import date, datetime, timedelta
from fastapi import Depends, HTTPException, status
from app.repository.myroom_repository import MyroomRepository, get_myroom_repository
from app.service.point_service import PointService, get_point_service
from app.service.care_task_service import CareTaskService, get_care_task_service
from app.enums.mission_enum import PLAY_MISSION_ID
from app.models.character_model import Character
from app.models.care_action_log_model import CareActionLog
from app.models.flower_model import Flower
from app.models.item_model import Item
from app.enums.item_enum import ItemCategory, ItemOwnershipType
from app.enums.common_enum import Season
from app.enums.expression_enum import ExpressionCategory
from app.enums.care_action_log_enum import CareActionLogActionType
from app.util.date_util import today_kst, now_kst, service_day
from app.schema.myroom_schema import (
    PositionResponseDTO,
    FlowerSummaryResponseDTO,
    ExpressionSummaryResponseDTO,
    CharacterResponseDTO,
    PlacementResponseDTO,
    PlacementListResponseDTO,
    BagItemResponseDTO,
    BagResponseDTO,
    ShopItemResponseDTO,
    ShopResponseDTO,
    PurchaseResponseDTO,
    InteractionResponseDTO,
    SnackCollectionItemResponseDTO,
    SnackCollectionResponseDTO,
    FlowerCollectionItemResponseDTO,
    FlowerCollectionResponseDTO,
    ExpressionCollectionItemResponseDTO,
    ExpressionCollectionResponseDTO,
)


# ===== 밸런스 상수 (값은 임시, 기획 확정 후 조정) =====

# 계정 레벨 - 인덱스 i = (i+1)레벨이 되는 누적 경험치. 초반 구간이 짧다. 마지막 값을 넘으면 최고 레벨 유지
USER_LEVEL_EXP = [0, 30, 150, 400, 900, 1500, 2200, 3000, 3900, 4900, 6000, 7200, 8500, 9900, 11400]

# 캐릭터(꽃 성장) - 인덱스 i = (i+1)단계가 되는 이번 꽃 누적 경험치 (1 새싹 2 생장 3 꽃봉오리 4 만개)
CHARACTER_LEVEL_EXP = [0, 150, 400, 750]
CHARACTER_MAX_LEVEL = 4
# 4단계에서 이 값까지 채우면 1단계로 돌아가고 새 꽃을 심는다 (넘친 경험치는 버린다)
# 한 번에 3단계 → 4단계 풀경험치까지 넘지 않도록 아이템 배율로 조절한다 (코드로 막지 않음)
CHARACTER_REPLANT_EXP = 1200

# 놀아주기 - 무료 놀아주기(배율 1.0) 기준 경험치, 하루 횟수
PLAY_BASE_EXP = 10
PLAY_DAILY_LIMIT = 3

# 배고픔·꼬질함 - 시간이 지나면 같은 속도로 1씩 오른다 (0~100, 100에서 멈춤)
STATUS_MAX = 100
HUNGER_AMOUNT, HUNGER_PERIOD = 120, timedelta(hours=24)        # 24시간에 +120 (12분마다 +1, 0 → 100까지 20시간)
DIRTINESS_AMOUNT, DIRTINESS_PERIOD = 110, timedelta(hours=48)  # 48시간에 +110 (약 26분마다 +1, 0 → 100까지 약 43.6시간)

# 캐릭터 바닥 상자 크기 (바닥 영역 기준 비율)
CHARACTER_FOOTPRINT = (0.1, 0.1)

# 겹침·범위 판정 소수점 오차 (맞닿은 것은 겹친 것이 아니다)
EPSILON = 1e-9

# KST 월 → 계절
SEASON_BY_MONTH = {
    3: Season.SPRING, 4: Season.SPRING, 5: Season.SPRING,
    6: Season.SUMMER, 7: Season.SUMMER, 8: Season.SUMMER,
    9: Season.AUTUMN, 10: Season.AUTUMN, 11: Season.AUTUMN,
    12: Season.WINTER, 1: Season.WINTER, 2: Season.WINTER,
}

# point_histories.reason 컬럼 길이 (String(50))
REASON_MAX_LENGTH = 50


# ===== 순수 계산 함수 =====

# 지금 계절
def _current_season(today: date) -> Season:
    return SEASON_BY_MONTH[today.month]


# 누적 경험치 → 레벨 (thresholds[0]은 0이라 최소 1)
def _level_from_exp(thresholds: list[int], exp: int) -> int:
    return sum(1 for t in thresholds if exp >= t)


# 다음 단계까지 필요한 누적 경험치 (4단계면 다시 심는 값)
def _next_character_exp(level: int) -> int:
    return CHARACTER_LEVEL_EXP[level] if level < CHARACTER_MAX_LEVEL else CHARACTER_REPLANT_EXP


# 지금 판매하는 아이템인지 - 판매 중이고, 계절이 없거나 지금 계절이거나 공통
def _on_sale(item: Item, season: Season) -> bool:
    # 무제한 기본 아이템은 상점에서 팔지 않는다
    return item.is_active and not item.is_unlimited and item.season in (None, season, Season.COMMON)


# 두 바닥 상자 (x, y, w, h)가 겹치는지 - 변이 맞닿은 것은 겹치지 않은 것으로 본다
def _overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return (ax < bx + bw - EPSILON and bx < ax + aw - EPSILON
            and ay < by + bh - EPSILON and by < ay + ah - EPSILON)


# 배치 검증 - 바닥 영역 안인지, 다른 물체와 겹치지 않는지. 문제가 있으면 422
# - others: [(이름, (x, y, w, h))]
def _validate_placement(box: tuple[float, float, float, float], others: list[tuple[str, tuple]]) -> None:
    x, y, w, h = box
    if x < 0 or y < 0 or x + w > 1 + EPSILON or y + h > 1 + EPSILON:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="바닥 영역을 벗어났습니다."
        )
    for name, other in others:
        if _overlaps(box, other):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"'{name}'와(과) 겹칩니다."
            )


# 지난 시간만큼 수치를 올린다 → (새 값, 새 기준 시각)
# - period 동안 amount만큼 오르는 속도로, 다 찬 1 단위만 올린다.
# - 기준 시각은 올린 만큼의 시간만 앞으로 옮겨서, 1이 되지 못한 자투리 시간은 다음 계산으로 넘긴다.
def _grow_status(value: int, updated_at: datetime, now: datetime, amount: int, period: timedelta) -> tuple[int, datetime]:
    gained = (now - updated_at) * amount // period   # timedelta 정수 연산이라 소수점 오차가 없다
    if gained <= 0:
        return value, updated_at
    return min(STATUS_MAX, value + gained), updated_at + period * gained / amount


def _flower_summary(flower: Flower | None) -> FlowerSummaryResponseDTO | None:
    if flower is None:
        return None
    return FlowerSummaryResponseDTO(flower_id=flower.flower_id, flower_no=flower.flower_no, name=flower.name)


# 마이룸(캐릭터·가구 배치·아이템 가방·상점·도감) 비즈니스 로직, 예외 처리, 트랜잭션 관리
# - 상태를 바꾸는 함수는 캐릭터를 먼저 잠근다(회원당 1개). 같은 회원의 요청은 하나씩 처리된다.
# - commit은 이 서비스가 한다. 구매는 point_service.spend(flush까지)와 같은 세션이라 한 번에 commit된다.
class MyroomService:

    # care_task_service: 놀아주면 '놀아주기' 일일목표 달성. None이면 달성 없이 진행 (직접 생성하는 테스트용 선택 인자)
    def __init__(self, repo: MyroomRepository, point_service: PointService, care_task_service: CareTaskService | None = None):
        self.repo = repo
        self.point_service = point_service
        self.care_task_service = care_task_service


    # ===== 내부: 조회 + 404 =====

    async def _lock_character_or_404(self, user_id: int) -> Character:
        character = await self.repo.lock_character(user_id)
        if not character:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="캐릭터가 존재하지 않습니다."
            )
        return character

    async def _find_user_or_404(self, user_id: int):
        user = await self.repo.find_user(user_id)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="회원이 존재하지 않습니다."
            )
        return user

    async def _find_item_or_404(self, item_id: int) -> Item:
        item = await self.repo.find_item(item_id)
        if not item:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="아이템이 존재하지 않습니다."
            )
        return item


    # ===== 내부: 캐릭터 상태 =====

    # 배고픔·꼬질함을 지난 시간만큼 올린다 (잠근 캐릭터에만 부른다)
    @staticmethod
    def _refresh_status(character: Character, now: datetime) -> None:
        character.hunger, character.hunger_updated_at = _grow_status(
            character.hunger, character.hunger_updated_at, now, HUNGER_AMOUNT, HUNGER_PERIOD)
        character.dirtiness, character.dirtiness_updated_at = _grow_status(
            character.dirtiness, character.dirtiness_updated_at, now, DIRTINESS_AMOUNT, DIRTINESS_PERIOD)

    # 날짜가 바뀌었으면 오늘의 기분(mood 표정 중 랜덤)을 새로 정하고 표정 도감에 등록한다
    async def _refresh_mood(self, character: Character, today: date) -> None:
        if character.mood_date == today:
            return
        candidates = await self.repo.find_expressions_by_category(ExpressionCategory.MOOD)
        if not candidates:
            return
        expression = random.choice(candidates)
        character.mood_expression = expression
        character.mood_date = today
        await self.repo.upsert_user_expression(character.user_id, expression.expression_id)

    # 다음 꽃 - 지금 계절 꽃 중 도감에 없는 꽃에서 랜덤, 다 모았으면 공통(COMMON) 꽃에서 랜덤
    # - 가입 시 첫 꽃을 정할 때도 쓸 수 있다.
    async def _pick_next_flower(self, user_id: int, today: date) -> Flower | None:
        candidates = await self.repo.find_uncollected_flowers(user_id, _current_season(today))
        if not candidates:
            candidates = await self.repo.find_flowers_by_season(Season.COMMON)
        return random.choice(candidates) if candidates else None

    # 가입 시 첫 꽃 - 다시 심기와 같은 규칙. 새 회원은 도감이 비어 있어 지금 계절 꽃 전부가 후보다.
    # - 꽃 데이터가 없으면 None (캐릭터는 꽃 없이 만들어지고, 다시 심을 때 정해진다)
    async def pick_first_flower_id(self) -> int | None:
        today = today_kst()
        candidates = await self.repo.find_flowers_by_season(_current_season(today))
        if not candidates:
            candidates = await self.repo.find_flowers_by_season(Season.COMMON)
        return random.choice(candidates).flower_id if candidates else None

    # 다시 심기 - 1단계, 경험치 0, 새 꽃 (꽃이 하나도 없으면 지금 꽃 유지)
    async def _replant(self, character: Character, today: date) -> None:
        character.level = 1
        character.exp = 0
        flower = await self._pick_next_flower(character.user_id, today)
        if flower is not None:
            character.current_flower = flower

    # 경험치 지급 - 계정과 캐릭터에 같은 양
    # - 캐릭터가 4단계가 되는 순간 꽃 도감 등록(만개), 4단계를 다 채우면 다시 심기
    # - 계정 경험치는 이 함수에서만 바뀌고 캐릭터를 잠근 뒤 부르므로 회원을 따로 잠그지 않는다.
    async def _gain_exp(self, character: Character, exp: int, now: datetime, today: date) -> dict:
        user = await self._find_user_or_404(character.user_id)
        before_account_level = user.account_level
        user.account_exp += exp
        user.account_level = max(user.account_level, _level_from_exp(USER_LEVEL_EXP, user.account_exp))

        result = {
            "account_level": user.account_level,
            "account_exp": user.account_exp,
            "account_level_up": user.account_level > before_account_level,
            "growth": "none",
            "bloomed_flower_id": None,
            "bloomed_flower_no": None,
            "new_flower_registered": False,
        }
        if exp <= 0:
            return result

        before_level = character.level
        character.exp += exp
        new_level = min(CHARACTER_MAX_LEVEL, _level_from_exp(CHARACTER_LEVEL_EXP, character.exp))
        if new_level > before_level:
            character.level = new_level
            result["growth"] = "grew"
            if new_level == CHARACTER_MAX_LEVEL:
                result["growth"] = "bloomed"
                if character.current_flower_id is not None:
                    result["bloomed_flower_id"] = character.current_flower_id
                    result["bloomed_flower_no"] = character.current_flower.flower_no
                    result["new_flower_registered"] = await self.repo.upsert_user_flower(
                        character.user_id, character.current_flower_id, now)

        if character.level == CHARACTER_MAX_LEVEL and character.exp >= CHARACTER_REPLANT_EXP:
            await self._replant(character, today)
            result["growth"] = "replanted"
        return result


    # ===== 내부: DTO 변환 =====

    @staticmethod
    def _to_character_response(character: Character, position: tuple[float, float] | None) -> CharacterResponseDTO:
        mood = character.mood_expression
        return CharacterResponseDTO(
            character_id=character.character_id,
            name=character.name,
            level=character.level,
            exp=character.exp,
            next_level_exp=_next_character_exp(character.level),
            hunger=character.hunger,
            dirtiness=character.dirtiness,
            current_flower=_flower_summary(character.current_flower),
            mood=ExpressionSummaryResponseDTO(
                expression_id=mood.expression_id, name=mood.name, image_url=mood.image_url
            ) if mood else None,
            position=PositionResponseDTO(x=position[0], y=position[1]) if position else None,
            footprint_w=CHARACTER_FOOTPRINT[0],
            footprint_h=CHARACTER_FOOTPRINT[1]
        )

    @staticmethod
    def _to_interaction_response(
        action_type: CareActionLogActionType, exp: int, character: Character, gained: dict, **extra
    ) -> InteractionResponseDTO:
        return InteractionResponseDTO(
            action_type=action_type.value,
            exp_gained=exp,
            hunger=character.hunger,
            dirtiness=character.dirtiness,
            character_level=character.level,
            character_exp=character.exp,
            current_flower=_flower_summary(character.current_flower),
            **gained,
            **extra
        )

    # 배치 검증에 쓸 다른 물체들 (자기 자신 제외, 크기가 없는 아이템 제외)
    @staticmethod
    def _other_boxes(entities, exclude_item_id: int | None, character_position) -> list[tuple[str, tuple]]:
        boxes = [
            (e.item.name, (e.x, e.y, e.item.footprint_w, e.item.footprint_h))
            for e in entities
            if e.holding_item_id != exclude_item_id
            and e.item.footprint_w is not None and e.item.footprint_h is not None
        ]
        if character_position is not None:
            boxes.append(("캐릭터", (character_position[0], character_position[1], *CHARACTER_FOOTPRINT)))
        return boxes

    async def _owns(self, user_id: int, item_id: int) -> bool:
        user_item = await self.repo.find_user_item(user_id, item_id)
        return user_item is not None and user_item.quantity > 0


    # ===== 1. 캐릭터·마이룸 =====

    # 1-1. 캐릭터 상태 - 지난 시간만큼 배고픔·꼬질함을 올리고, 날짜가 바뀌었으면 오늘의 기분을 정해서 저장한다
    async def get_character(self, user_id: int) -> CharacterResponseDTO:
        character = await self._lock_character_or_404(user_id)
        self._refresh_status(character, now_kst())
        await self._refresh_mood(character, today_kst())
        position = (character.position.x, character.position.y) if character.position else None
        await self.repo.commit()
        return self._to_character_response(character, position)

    # 1-2. 마이룸에 배치한 가구 전부
    async def get_placements(self, user_id: int) -> PlacementListResponseDTO:
        entities = await self.repo.find_entities(user_id)
        return PlacementListResponseDTO(placements=[
            PlacementResponseDTO(
                item_id=e.holding_item_id,
                name=e.item.name,
                image_url=e.item.image_url,
                x=e.x,
                y=e.y,
                footprint_w=e.item.footprint_w or 0.0,
                footprint_h=e.item.footprint_h or 0.0
            )
            for e in entities
        ])

    # 1-3. 가구 배치 (처음이면 추가, 이미 놓았으면 좌표 변경)
    # - 가진 가구인지, 바닥 영역 안인지, 다른 가구·캐릭터와 겹치지 않는지 확인한다.
    async def place_furniture(self, user_id: int, item_id: int, x: float, y: float) -> PlacementResponseDTO:
        character = await self._lock_character_or_404(user_id)
        item = await self._find_item_or_404(item_id)
        if item.category != ItemCategory.FURNITURE or item.footprint_w is None or item.footprint_h is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="마이룸에 놓을 수 없는 아이템입니다."
            )
        if not await self._owns(user_id, item_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="가지고 있지 않은 아이템입니다."
            )

        entities = await self.repo.find_entities(user_id)
        position = (character.position.x, character.position.y) if character.position else None
        _validate_placement((x, y, item.footprint_w, item.footprint_h),
                            self._other_boxes(entities, item_id, position))

        await self.repo.upsert_entity(user_id, item_id, x, y)
        await self.repo.commit()
        return PlacementResponseDTO(
            item_id=item.item_id, name=item.name, image_url=item.image_url,
            x=x, y=y, footprint_w=item.footprint_w, footprint_h=item.footprint_h
        )

    # 1-4. 배치한 가구 회수 (가방의 아이템은 그대로)
    async def remove_furniture(self, user_id: int, item_id: int) -> None:
        await self._lock_character_or_404(user_id)
        if not await self.repo.delete_entity(user_id, item_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="마이룸에 놓여 있지 않은 아이템입니다."
            )
        await self.repo.commit()

    # 1-5. 캐릭터 위치 변경 - 바닥 영역 안인지, 가구와 겹치지 않는지 확인한다
    async def move_character(self, user_id: int, x: float, y: float) -> PositionResponseDTO:
        character = await self._lock_character_or_404(user_id)
        entities = await self.repo.find_entities(user_id)
        _validate_placement((x, y, *CHARACTER_FOOTPRINT), self._other_boxes(entities, None, None))

        await self.repo.upsert_character_position(character.character_id, x, y)
        await self.repo.commit()
        return PositionResponseDTO(x=x, y=y)

    # 1-6. 캐릭터 이름 변경 (회원가입의 마음이 이름 짓기)
    async def rename_character(self, user_id: int, name: str) -> CharacterResponseDTO:
        character = await self._lock_character_or_404(user_id)
        character.name = name
        position = (character.position.x, character.position.y) if character.position else None
        await self.repo.commit()
        return self._to_character_response(character, position)


    # ===== 2. 아이템·상점 =====

    # 2-1. 내 가방 (무제한 기본 아이템을 맨 앞에, 그다음 1개 이상 가진 아이템, 가구는 배치 여부 표시)
    async def get_bag(self, user_id: int) -> BagResponseDTO:
        unlimited_items = await self.repo.find_unlimited_items()
        user_items = await self.repo.find_user_items(user_id, owned_only=True)
        placed = {e.holding_item_id for e in await self.repo.find_entities(user_id)}
        return BagResponseDTO(items=[
            BagItemResponseDTO(
                item_id=i.item_id,
                name=i.name,
                category=i.category,
                image_url=i.image_url,
                description=i.description,
                quantity=None,
                unlimited=True,
                season=i.season,
                hunger_restore=i.hunger_restore,
                dirtiness_restore=i.dirtiness_restore,
                placed=False
            )
            for i in unlimited_items
        ] + [
            BagItemResponseDTO(
                item_id=ui.item_id,
                name=ui.item.name,
                category=ui.item.category,
                image_url=ui.item.image_url,
                description=ui.item.description,
                quantity=ui.quantity,
                footprint_w=ui.item.footprint_w,
                footprint_h=ui.item.footprint_h,
                season=ui.item.season,
                hunger_restore=ui.item.hunger_restore,
                dirtiness_restore=ui.item.dirtiness_restore,
                placed=ui.item_id in placed
            )
            for ui in user_items
        ])

    # 2-2. 상점 - 지금 계절·공통·계절 없는 판매 중 아이템. 레벨 잠김과 이미 가진 UNIQUE 표시
    async def get_shop(self, user_id: int) -> ShopResponseDTO:
        user = await self._find_user_or_404(user_id)
        season = _current_season(today_kst())
        items = await self.repo.find_shop_items([season, Season.COMMON])
        owned = {ui.item_id for ui in await self.repo.find_user_items(user_id, owned_only=True)}
        return ShopResponseDTO(
            season=season,
            account_level=user.account_level,
            point_balance=user.point_balance,
            items=[
                ShopItemResponseDTO(
                    item_id=i.item_id,
                    name=i.name,
                    category=i.category,
                    ownership_type=i.ownership_type,
                    price=i.price,
                    image_url=i.image_url,
                    description=i.description,
                    season=i.season,
                    hunger_restore=i.hunger_restore,
                    dirtiness_restore=i.dirtiness_restore,
                    unlock_level=i.unlock_level,
                    footprint_w=i.footprint_w,
                    footprint_h=i.footprint_h,
                    locked=i.unlock_level is not None and user.account_level < i.unlock_level,
                    owned=i.ownership_type == ItemOwnershipType.UNIQUE and i.item_id in owned
                )
                for i in items
            ]
        )

    # 2-3. 아이템 구매 - 검증 → 포인트 차감(spend가 회원 잠금) → 가방에 지급 → commit
    # - UNIQUE 중복 구매는 spend로 회원을 잠근 뒤 한 번 더 확인한다. 동시에 두 번 사도 하나만 성공한다.
    async def purchase_item(self, user_id: int, item_id: int, quantity: int = 1) -> PurchaseResponseDTO:
        user = await self._find_user_or_404(user_id)
        item = await self.repo.find_item(item_id)
        if not item or not _on_sale(item, _current_season(today_kst())):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="판매 중인 아이템이 아닙니다."
            )
        if item.unlock_level is not None and user.account_level < item.unlock_level:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"계정 레벨 {item.unlock_level}부터 살 수 있습니다."
            )
        is_unique = item.ownership_type == ItemOwnershipType.UNIQUE
        if is_unique and quantity != 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="한 번만 살 수 있는 아이템은 1개만 살 수 있습니다."
            )
        if is_unique and await self._owns(user_id, item_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="이미 가지고 있는 아이템입니다."
            )

        total_price = item.price * quantity
        balance = user.point_balance
        if total_price > 0:
            history = await self.point_service.spend(
                user_id, total_price, item_id, f"상점 구매: {item.name}"[:REASON_MAX_LENGTH])
            balance = history.balance_after
            # 회원을 잠근 뒤 다시 확인 (먼저 끝난 동시 구매가 있으면 여기서 걸린다)
            if is_unique and await self._owns(user_id, item_id):
                await self.repo.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="이미 가지고 있는 아이템입니다."
                )

        user_item = await self.repo.add_user_item(user_id, item_id, quantity)
        await self.repo.commit()
        return PurchaseResponseDTO(
            item_id=item_id, quantity=user_item.quantity, spent_point=total_price, point_balance=balance
        )


    # ===== 3. 상호작용 (경험치를 얻는 유일한 활동) =====

    # 3-1. 아이템 사용 - 간식(snack) = 먹이기(배고픔 감소), 돌봄(care) = 씻기기(꼬질함 감소)
    # - 경험치 = 실제로 줄인 수치 × 아이템 exp_gain (배율이 NULL이면 0)
    async def use_item(self, user_id: int, item_id: int) -> InteractionResponseDTO:
        character = await self._lock_character_or_404(user_id)
        item = await self._find_item_or_404(item_id)
        if item.category == ItemCategory.SNACK:
            action_type, field, restore, full_message = (
                CareActionLogActionType.SNACK, "hunger", item.hunger_restore, "아직 배가 고프지 않아요.")
        elif item.category == ItemCategory.CARE:
            action_type, field, restore, full_message = (
                CareActionLogActionType.WASH, "dirtiness", item.dirtiness_restore, "이미 깨끗해요.")
        else:
            restore = None
        if not restore or restore <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="사용할 수 없는 아이템입니다."
            )

        # 무제한 기본 아이템은 가방(user_items) 확인과 차감 없이 쓴다 (사용 중단된 것은 못 쓴다)
        unlimited = item.is_unlimited
        if unlimited and not item.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="사용할 수 없는 아이템입니다."
            )
        user_item = None if unlimited else await self.repo.find_user_item(user_id, item_id)
        if not unlimited and (not user_item or user_item.quantity <= 0):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="가지고 있지 않은 아이템입니다."
            )

        now, today = now_kst(), today_kst()
        self._refresh_status(character, now)
        await self._refresh_mood(character, today)
        current = getattr(character, field)
        reduced = min(current, restore)
        if reduced <= 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=full_message)

        if not unlimited and not await self.repo.use_user_item(user_id, item_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="아이템이 이미 모두 사용되었습니다."
            )
        # 수치만 줄이고 기준 시각은 그대로 둔다 (_refresh_status가 이미 지금에 맞춰 두었고, 1이 되지 못한 자투리 시간은 이어서 센다)
        setattr(character, field, current - reduced)

        exp = round(reduced * (item.exp_gain or 0))
        gained = await self._gain_exp(character, exp, now, today)
        await self.repo.add_care_action_log(CareActionLog(
            user_id=user_id, item_id=item_id, action_type=action_type, action_date=today, exp_gain=exp
        ))
        await self.repo.commit()
        # 캐릭터를 잠근 상태에서 1개를 줄였으므로 읽어 둔 값 - 1이 남은 개수다 (무제한 아이템은 null)
        return self._to_interaction_response(
            action_type, exp, character, gained,
            remaining_quantity=None if unlimited else user_item.quantity - 1)

    # 3-2. 놀아주기 - 하루 3번, 무료 놀아주기 기준 경험치(배율 1.0)
    # - 놀아주기 아이템이 생기면 PLAY_BASE_EXP × 아이템 exp_gain으로 바꾼다.
    async def play(self, user_id: int) -> InteractionResponseDTO:
        character = await self._lock_character_or_404(user_id)
        now, today = now_kst(), today_kst()
        # 하루 횟수는 서비스 하루(DAY_RESET_HOUR 기준)로 센다. 새벽 1시 놀아주기는 전날 횟수에 들어간다.
        play_day = service_day(now)
        count = await self.repo.count_actions_on(user_id, CareActionLogActionType.PLAY, play_day)
        if count >= PLAY_DAILY_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"오늘은 {PLAY_DAILY_LIMIT}번 모두 놀아 주었어요."
            )

        self._refresh_status(character, now)
        await self._refresh_mood(character, today)
        exp = round(PLAY_BASE_EXP * 1.0)
        gained = await self._gain_exp(character, exp, now, today)
        await self.repo.add_care_action_log(CareActionLog(
            user_id=user_id, action_type=CareActionLogActionType.PLAY, action_date=play_day, exp_gain=exp
        ))
        await self.repo.commit()
        response = self._to_interaction_response(
            CareActionLogActionType.PLAY, exp, character, gained, play_count_today=count + 1)

        # '놀아주기' 달성 (그날 두 번째부터는 complete_mission이 이미 완료로 보고 넘어간다)
        if self.care_task_service is not None:
            await self.care_task_service.complete_mission_safely(user_id, PLAY_MISSION_ID)
        return response


    # ===== 4. 도감 =====

    # 4-1. 간식 도감 - 간식 전체(판매 중 + 얻은 적 있는 판매 중단 간식, 아이템 ID 순) + 획득 여부
    async def get_snack_collection(self, user_id: int) -> SnackCollectionResponseDTO:
        items = await self.repo.find_collection_items(user_id, ItemCategory.SNACK)
        acquired = {
            ui.item_id: ui
            for ui in await self.repo.find_user_items(user_id, owned_only=False, category=ItemCategory.SNACK)
        }
        return SnackCollectionResponseDTO(
            collected_count=sum(1 for i in items if i.item_id in acquired),
            total_count=len(items),
            items=[
                SnackCollectionItemResponseDTO(
                    item_id=i.item_id,
                    name=i.name,
                    image_url=i.image_url,
                    description=i.description,
                    season=i.season,
                    collected=i.item_id in acquired,
                    quantity=acquired[i.item_id].quantity if i.item_id in acquired else 0,
                    total_acquired=acquired[i.item_id].total_acquired if i.item_id in acquired else 0,
                    acquired_at=acquired[i.item_id].acquired_at if i.item_id in acquired else None
                )
                for i in items
            ]
        )

    # 4-2. 꽃 도감 - 꽃 전체(도감 번호 순) + 피운 날
    async def get_flower_collection(self, user_id: int) -> FlowerCollectionResponseDTO:
        flowers = await self.repo.find_flowers()
        bloomed = {uf.flower_id: uf.bloomed_at for uf in await self.repo.find_user_flowers(user_id)}
        return FlowerCollectionResponseDTO(
            collected_count=sum(1 for f in flowers if f.flower_id in bloomed),
            total_count=len(flowers),
            flowers=[
                FlowerCollectionItemResponseDTO(
                    flower_id=f.flower_id,
                    flower_no=f.flower_no,
                    name=f.name,
                    season=f.season,
                    flower_language=f.flower_language,
                    collected=f.flower_id in bloomed,
                    bloomed_at=bloomed.get(f.flower_id)
                )
                for f in flowers
            ]
        )

    # 4-3. 표정 도감 - 표정 전체 + 처음 본 날, 본 횟수
    async def get_expression_collection(self, user_id: int) -> ExpressionCollectionResponseDTO:
        expressions = await self.repo.find_expressions()
        seen = {ue.expression_id: ue for ue in await self.repo.find_user_expressions(user_id)}
        return ExpressionCollectionResponseDTO(
            collected_count=sum(1 for e in expressions if e.expression_id in seen),
            total_count=len(expressions),
            expressions=[
                ExpressionCollectionItemResponseDTO(
                    expression_id=e.expression_id,
                    name=e.name,
                    category=e.category,
                    image_url=e.image_url,
                    condition_text=e.condition_text,
                    collected=e.expression_id in seen,
                    first_seen_at=seen[e.expression_id].first_seen_at if e.expression_id in seen else None,
                    seen_count=seen[e.expression_id].seen_count if e.expression_id in seen else 0
                )
                for e in expressions
            ]
        )


def get_myroom_service(
    repo: MyroomRepository = Depends(get_myroom_repository),
    point_service: PointService = Depends(get_point_service),
    care_task_service: CareTaskService = Depends(get_care_task_service)
) -> MyroomService:
    return MyroomService(repo, point_service, care_task_service)
