from datetime import datetime
from pydantic import Field, field_validator
from app.schema.common_schema import BaseDTO
from app.enums.item_enum import ItemCategory, ItemOwnershipType
from app.enums.common_enum import Season
from app.enums.expression_enum import ExpressionCategory

# 마이룸(캐릭터·가구 배치·아이템 가방·상점·도감) 요청/응답 DTO
# 규칙: BaseDTO 상속, XxxCreateDTO / XxxUpdateDTO / XxxResponseDTO 이름 사용
# 좌표·크기는 모두 바닥 영역 기준 비율(0.0~1.0), (x, y)는 바닥 상자의 좌측 상단

CHARACTER_NAME_MAX_LENGTH = 8  # 캐릭터 이름 최대 글자 수 (앱 PET_NAME_MAX_LENGTH 와 같게)


# ===== 요청 =====

# 가구 배치 (추가 또는 좌표 변경)
class PlacementUpdateDTO(BaseDTO):
    item_id: int
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)

# 캐릭터 위치 변경
class CharacterPositionUpdateDTO(BaseDTO):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)

# 캐릭터 이름 변경 (회원가입의 마음이 이름 짓기): 앞뒤 공백을 지우고 1~8자인지 확인 (앱 입력 최대 8자)
class CharacterNameUpdateDTO(BaseDTO):
    name: str

    @field_validator("name", mode="before")
    @classmethod
    def check_name(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if not 1 <= len(value) <= CHARACTER_NAME_MAX_LENGTH:
                raise ValueError(f"이름은 1~{CHARACTER_NAME_MAX_LENGTH}자로 입력해 주세요.")
        return value

# 아이템 구매 (UNIQUE 아이템은 1개만)
class PurchaseCreateDTO(BaseDTO):
    item_id: int
    quantity: int = Field(default=1, ge=1, le=99)

# 아이템 사용 (간식 = 먹이기, 돌봄 = 씻기기)
class ItemUseCreateDTO(BaseDTO):
    item_id: int


# ===== 캐릭터·마이룸 =====

class PositionResponseDTO(BaseDTO):
    x: float
    y: float

# 꽃 에셋은 프론트가 가진다. 프론트는 (flower_no, 캐릭터 level)로 단계별 이미지를 고른다.
# - flower_no는 기획이 정하는 고정 도감 번호라 DB마다 달라질 수 있는 flower_id 대신 에셋 키로 쓴다.
class FlowerSummaryResponseDTO(BaseDTO):
    flower_id: int
    flower_no: int
    name: str

class ExpressionSummaryResponseDTO(BaseDTO):
    expression_id: int
    name: str
    image_url: str | None = None

# 캐릭터 상태
class CharacterResponseDTO(BaseDTO):
    character_id: int
    name: str | None = None
    level: int                  # 1 새싹 2 생장 3 꽃봉오리 4 만개
    exp: int                    # 이번 꽃에서 모은 경험치
    next_level_exp: int         # 다음 단계까지 필요한 누적 경험치 (4단계면 다시 1단계로 돌아가는 값)
    hunger: int                 # 0~100
    dirtiness: int              # 0~100
    current_flower: FlowerSummaryResponseDTO | None = None
    mood: ExpressionSummaryResponseDTO | None = None
    position: PositionResponseDTO | None = None   # 아직 놓지 않았으면 None
    footprint_w: float          # 캐릭터 바닥 상자 크기
    footprint_h: float

# 배치된 가구 1개
class PlacementResponseDTO(BaseDTO):
    item_id: int
    name: str
    image_url: str | None = None
    x: float
    y: float
    footprint_w: float
    footprint_h: float

class PlacementListResponseDTO(BaseDTO):
    placements: list[PlacementResponseDTO]


# ===== 아이템·상점 =====

# 가방 아이템 1개
class BagItemResponseDTO(BaseDTO):
    item_id: int
    name: str
    category: ItemCategory
    image_url: str | None = None
    description: str | None = None
    quantity: int | None = None              # 남은 개수 (무제한 기본 아이템은 null)
    unlimited: bool = False                  # 무제한 기본 아이템이면 True (써도 줄지 않음)
    footprint_w: float | None = None
    footprint_h: float | None = None
    season: Season | None = None             # 계절 한정 표시용 (NULL·common = 한정 아님)
    hunger_restore: int | None = None        # 간식: 사용 시 배고픔 회복량
    dirtiness_restore: int | None = None     # 돌봄: 사용 시 꼬질함 감소량
    placed: bool                # 가구가 마이룸에 놓여 있으면 True

class BagResponseDTO(BaseDTO):
    items: list[BagItemResponseDTO]

# 상점 아이템 1개
class ShopItemResponseDTO(BaseDTO):
    item_id: int
    name: str
    category: ItemCategory
    ownership_type: ItemOwnershipType
    price: int
    image_url: str | None = None
    description: str | None = None
    season: Season | None = None
    hunger_restore: int | None = None        # 간식: 사용 시 배고픔 회복량
    dirtiness_restore: int | None = None     # 돌봄: 사용 시 꼬질함 감소량
    unlock_level: int | None = None
    footprint_w: float | None = None
    footprint_h: float | None = None
    locked: bool                # 계정 레벨이 모자라면 True
    owned: bool                 # 이미 가진 UNIQUE 아이템이면 True (다시 살 수 없음)

class ShopResponseDTO(BaseDTO):
    season: Season              # 지금 계절
    account_level: int
    point_balance: int
    items: list[ShopItemResponseDTO]

# 구매 결과
class PurchaseResponseDTO(BaseDTO):
    item_id: int
    quantity: int               # 구매 후 가방에 있는 개수
    spent_point: int
    point_balance: int


# ===== 상호작용 =====

# 상호작용 결과 (먹이기·씻기기·놀아주기)
class InteractionResponseDTO(BaseDTO):
    action_type: str            # snack / wash / play
    exp_gained: int
    hunger: int
    dirtiness: int
    account_level: int
    account_exp: int
    account_level_up: bool      # 이번에 계정 레벨이 올랐으면 True
    character_level: int
    character_exp: int
    growth: str                 # none / grew(단계 상승) / bloomed(만개) / replanted(다시 1단계, 새 꽃)
    bloomed_flower_id: int | None = None   # 이번에 만개한 꽃
    bloomed_flower_no: int | None = None   # 이번에 만개한 꽃의 도감 번호 (프론트 만개 연출 에셋 키)
    new_flower_registered: bool = False    # 꽃 도감에 처음 등록됐으면 True
    current_flower: FlowerSummaryResponseDTO | None = None
    remaining_quantity: int | None = None  # 아이템을 썼으면 남은 개수 (무제한 기본 아이템·놀아주기는 null)
    play_count_today: int | None = None    # 놀아주기면 오늘 횟수


# ===== 도감 =====

# 간식 도감 1개 (못 얻은 간식도 보낸다. 판매 중단 간식은 얻은 적이 있을 때만)
class SnackCollectionItemResponseDTO(BaseDTO):
    item_id: int
    name: str
    image_url: str | None = None
    description: str | None = None
    season: Season | None = None        # 계절 한정 표시용 (NULL = 상시 판매)
    collected: bool                     # 한 번이라도 얻었으면 True (다 써서 0개여도 True)
    quantity: int = 0                   # 지금 가진 개수
    total_acquired: int = 0             # 지금까지 얻은 개수
    acquired_at: datetime | None = None # 처음 얻은 시각 (못 얻었으면 None)

class SnackCollectionResponseDTO(BaseDTO):
    collected_count: int
    total_count: int
    items: list[SnackCollectionItemResponseDTO]

# 꽃 도감 1개 (못 모은 꽃도 보낸다)
class FlowerCollectionItemResponseDTO(BaseDTO):
    flower_id: int
    flower_no: int
    name: str
    season: Season
    flower_language: str | None = None
    collected: bool
    bloomed_at: datetime | None = None

class FlowerCollectionResponseDTO(BaseDTO):
    collected_count: int
    total_count: int
    flowers: list[FlowerCollectionItemResponseDTO]

# 표정 도감 1개 (못 본 표정도 보낸다)
class ExpressionCollectionItemResponseDTO(BaseDTO):
    expression_id: int
    name: str
    category: ExpressionCategory
    image_url: str | None = None
    condition_text: str | None = None
    collected: bool
    first_seen_at: datetime | None = None
    seen_count: int = 0

class ExpressionCollectionResponseDTO(BaseDTO):
    collected_count: int
    total_count: int
    expressions: list[ExpressionCollectionItemResponseDTO]
