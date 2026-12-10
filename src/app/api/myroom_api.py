from fastapi import APIRouter, Depends
from app.service.myroom_service import get_myroom_service, MyroomService
from app.schema.user_schema import UserClaimDTO
from app.schema.common_schema import ApiResponseDTO
from app.schema.myroom_schema import (
    PlacementUpdateDTO,
    CharacterPositionUpdateDTO,
    CharacterNameUpdateDTO,
    PurchaseCreateDTO,
    ItemUseCreateDTO,
    PositionResponseDTO,
    CharacterResponseDTO,
    PlacementResponseDTO,
    PlacementListResponseDTO,
    BagResponseDTO,
    ShopResponseDTO,
    PurchaseResponseDTO,
    InteractionResponseDTO,
    SnackCollectionResponseDTO,
    FlowerCollectionResponseDTO,
    ExpressionCollectionResponseDTO
)
from app.dependencie.auth_dependency import get_current_user


router = APIRouter()


# ===== 1. 캐릭터·마이룸 =====

# 캐릭터 상태 (조회할 때 지난 시간만큼 배고픔·꼬질함을 올리고, 날짜가 바뀌었으면 오늘의 기분을 정한다)
@router.get(
    "/character",
    summary="캐릭터 상태 조회",
    response_model=ApiResponseDTO[CharacterResponseDTO]
)
async def get_character(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.get_character(current_user.id)
    return ApiResponseDTO(success=True, message="캐릭터 상태 조회 완료", data=data)


# 캐릭터 위치 변경 (바닥 상자 좌측 상단 좌표, 0~1 비율, 가구와 겹치면 안 됨)
@router.put(
    "/character/position",
    summary="캐릭터 위치 변경",
    response_model=ApiResponseDTO[PositionResponseDTO]
)
async def move_character(
    body: CharacterPositionUpdateDTO,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.move_character(current_user.id, body.x, body.y)
    return ApiResponseDTO(success=True, message="캐릭터 위치 변경 완료", data=data)


# 캐릭터 이름 변경 (앞뒤 공백을 지우고 1~8자, 회원가입의 마음이 이름 짓기)
@router.put(
    "/character/name",
    summary="캐릭터 이름 변경",
    response_model=ApiResponseDTO[CharacterResponseDTO]
)
async def rename_character(
    body: CharacterNameUpdateDTO,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.rename_character(current_user.id, body.name)
    return ApiResponseDTO(success=True, message="캐릭터 이름 변경 완료", data=data)


# 마이룸에 배치한 가구 목록
@router.get(
    "/placements",
    summary="가구 배치 목록 조회",
    response_model=ApiResponseDTO[PlacementListResponseDTO]
)
async def get_placements(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.get_placements(current_user.id)
    return ApiResponseDTO(success=True, message="가구 배치 목록 조회 완료", data=data)


# 가구 배치 (처음 놓기와 위치 변경을 함께 처리)
@router.put(
    "/placements",
    summary="가구 배치·위치 변경",
    response_model=ApiResponseDTO[PlacementResponseDTO]
)
async def place_furniture(
    body: PlacementUpdateDTO,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.place_furniture(current_user.id, body.item_id, body.x, body.y)
    return ApiResponseDTO(success=True, message="가구 배치 완료", data=data)


# 배치한 가구 회수 (가방의 아이템은 그대로)
@router.delete(
    "/placements/{item_id}",
    summary="가구 회수",
    response_model=ApiResponseDTO
)
async def remove_furniture(
    item_id: int,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    await service.remove_furniture(current_user.id, item_id)
    return ApiResponseDTO(success=True, message="가구 회수 완료")


# ===== 2. 가방·상점 =====

# 가방 (보유 아이템)
@router.get(
    "/bag",
    summary="가방 조회",
    response_model=ApiResponseDTO[BagResponseDTO]
)
async def get_bag(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.get_bag(current_user.id)
    return ApiResponseDTO(success=True, message="가방 조회 완료", data=data)


# 상점 (이번 계절 + 공통 아이템)
@router.get(
    "/shop",
    summary="상점 조회",
    response_model=ApiResponseDTO[ShopResponseDTO]
)
async def get_shop(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.get_shop(current_user.id)
    return ApiResponseDTO(success=True, message="상점 조회 완료", data=data)


# 아이템 구매 (포인트 차감, UNIQUE 아이템은 1개만)
@router.post(
    "/shop/purchase",
    summary="아이템 구매",
    response_model=ApiResponseDTO[PurchaseResponseDTO]
)
async def purchase_item(
    body: PurchaseCreateDTO,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.purchase_item(current_user.id, body.item_id, body.quantity)
    return ApiResponseDTO(success=True, message="아이템 구매 완료", data=data)


# ===== 3. 상호작용 =====

# 아이템 사용 (간식 = 먹이기, 돌봄 = 씻기기)
@router.post(
    "/interactions/use-item",
    summary="아이템 사용 (먹이기·씻기기)",
    response_model=ApiResponseDTO[InteractionResponseDTO]
)
async def use_item(
    body: ItemUseCreateDTO,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.use_item(current_user.id, body.item_id)
    return ApiResponseDTO(success=True, message="아이템 사용 완료", data=data)


# 놀아주기 (하루 3회 제한은 서비스에서 확인)
@router.post(
    "/interactions/play",
    summary="놀아주기",
    response_model=ApiResponseDTO[InteractionResponseDTO]
)
async def play(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.play(current_user.id)
    return ApiResponseDTO(success=True, message="놀아주기 완료", data=data)


# ===== 4. 도감 =====

# 간식 도감 (간식 전체 + 획득 여부, 판매 중단 간식은 얻은 적이 있을 때만)
@router.get(
    "/collections/snacks",
    summary="간식 도감 조회",
    response_model=ApiResponseDTO[SnackCollectionResponseDTO]
)
async def get_snack_collection(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.get_snack_collection(current_user.id)
    return ApiResponseDTO(success=True, message="간식 도감 조회 완료", data=data)


# 꽃 도감
@router.get(
    "/collections/flowers",
    summary="꽃 도감 조회",
    response_model=ApiResponseDTO[FlowerCollectionResponseDTO]
)
async def get_flower_collection(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.get_flower_collection(current_user.id)
    return ApiResponseDTO(success=True, message="꽃 도감 조회 완료", data=data)


# 표정 도감
@router.get(
    "/collections/expressions",
    summary="표정 도감 조회",
    response_model=ApiResponseDTO[ExpressionCollectionResponseDTO]
)
async def get_expression_collection(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: MyroomService = Depends(get_myroom_service)
):
    data = await service.get_expression_collection(current_user.id)
    return ApiResponseDTO(success=True, message="표정 도감 조회 완료", data=data)
