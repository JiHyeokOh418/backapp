from typing import Literal
from fastapi import APIRouter, Depends, Query
from app.service.kakao_map_service import KakaoMapService, get_kakao_map_service
from app.schema.user_schema import UserClaimDTO
from app.schema.common_schema import ApiResponseDTO
from app.schema.kakao_map_schema import (
    GeocodeResultDTO,
    ReverseGeocodeResultDTO,
    PlaceSearchResponseDTO,
)
from app.dependencie.auth_dependency import get_current_user
from app.dependencie.rate_limit_dependency import rate_limit, RATE_LIMITED_RESPONSE
from app.dependencie.consent_dependency import require_consents
from app.enums.consent_enum import ConsentType


# 카카오맵(로컬 API) 프록시 API
# - main.py에서 prefix="/maps"로 등록한다. (가입 필수 동의 적용)
# - REST API 키를 프론트에 노출하지 않고 서버에서 카카오를 호출한다. (지도 화면 표시는 프론트의 JavaScript 키로 한다)
# - 로그인 사용자만 쓸 수 있다. (외부 호출 한도 보호)
# - 레이트 리밋: 모든 /maps API가 회원별 한 카운터를 나눠 쓴다. (카카오 일일 호출 한도 보호)
router = APIRouter(
    dependencies=[Depends(rate_limit("maps", 60, 60))],
    responses={429: RATE_LIMITED_RESPONSE}
)


# Swagger 문서용 공통 에러 응답
def error_example(description: str, detail: str) -> dict:
    return {
        "description": description,
        "content": {"application/json": {"example": {"detail": detail}}}
    }

KAKAO_ERRORS = {
    502: error_example("카카오 API 인증·호출 실패", "지도 API 호출에 실패했습니다."),
    503: error_example("API 키 없음 / 호출 한도 초과", "지도 API 키가 설정되지 않았습니다."),
    504: error_example("카카오 응답 없음", "지도 API 응답이 없습니다."),
}

# 사용자 현재 위치를 다루는 API는 위치정보 동의가 필요하다.
LOCATION_CONSENTS = require_consents(ConsentType.LOCATION)


# 1. 주소 -> 좌표
# - 예: "서울 강남구 테헤란로 152" -> 위도·경도·시도·시군구
# - 병원 등록·진료 요청 위치 입력에서 주소를 좌표로 바꿀 때 쓴다. 결과가 없으면 빈 목록
@router.get(
    "/geocode",
    summary="주소로 좌표 찾기",
    response_model=ApiResponseDTO[list[GeocodeResultDTO]],
    responses=KAKAO_ERRORS,
)
async def geocode(
    query: str = Query(min_length=1, max_length=100, description="찾을 주소"),
    page: int = Query(default=1, ge=1, le=45),
    size: int = Query(default=10, ge=1, le=30),
    current_user: UserClaimDTO = Depends(get_current_user),
    kakao_map_service: KakaoMapService = Depends(get_kakao_map_service)
):
    results = await kakao_map_service.geocode(query, page, size)

    return ApiResponseDTO(
        success=True,
        message="주소 검색 완료" if results else "검색된 주소가 없습니다.",
        data=results
    )


# 2. 좌표 -> 주소 (현재 위치 표시). 주소가 없는 좌표면 data=null
@router.get(
    "/reverse-geocode",
    summary="좌표로 주소 찾기",
    response_model=ApiResponseDTO[ReverseGeocodeResultDTO | None],
    responses=KAKAO_ERRORS,
)
async def reverse_geocode(
    latitude: float = Query(ge=-90, le=90, description="위도"),
    longitude: float = Query(ge=-180, le=180, description="경도"),
    current_user: UserClaimDTO = Depends(LOCATION_CONSENTS),
    kakao_map_service: KakaoMapService = Depends(get_kakao_map_service)
):
    result = await kakao_map_service.reverse_geocode(latitude, longitude)

    return ApiResponseDTO(
        success=True,
        message="주소 변환 완료" if result else "이 위치의 주소가 없습니다.",
        data=result
    )


# 3. 키워드 장소 검색
# - 위도·경도를 함께 보내면 거리(distanceM)가 오고, radius·거리순 정렬을 쓸 수 있다.
@router.get(
    "/places",
    summary="키워드로 장소 검색",
    response_model=ApiResponseDTO[PlaceSearchResponseDTO],
    responses=KAKAO_ERRORS,
)
async def search_places(
    query: str = Query(min_length=1, max_length=100, description="검색어"),
    latitude: float | None = Query(default=None, ge=-90, le=90, description="기준 위도"),
    longitude: float | None = Query(default=None, ge=-180, le=180, description="기준 경도"),
    radius: int | None = Query(default=None, ge=0, le=20000, description="반경 (m, 최대 20000)"),
    sort: Literal["accuracy", "distance"] = Query(default="accuracy", description="정확도순·거리순"),
    page: int = Query(default=1, ge=1, le=45),
    size: int = Query(default=15, ge=1, le=15),
    current_user: UserClaimDTO = Depends(get_current_user),
    kakao_map_service: KakaoMapService = Depends(get_kakao_map_service)
):
    result = await kakao_map_service.search_places(query, latitude, longitude, radius, sort, page, size)

    return ApiResponseDTO(
        success=True,
        message="장소 검색 완료",
        data=result
    )


# 4. 주변 병원 검색 (카카오 카테고리 HP8, 거리순)
# - keyword를 주면 병원 중에서 키워드로 찾는다. (예: 정신건강의학과)
# - 카카오맵의 병원 목록이다. 우리 서비스에 등록된 병원(hospitals 테이블)과는 다르다.
@router.get(
    "/hospitals/nearby",
    summary="주변 병원 검색",
    response_model=ApiResponseDTO[PlaceSearchResponseDTO],
    responses=KAKAO_ERRORS,
)
async def search_nearby_hospitals(
    latitude: float = Query(ge=-90, le=90, description="중심 위도"),
    longitude: float = Query(ge=-180, le=180, description="중심 경도"),
    radius: int = Query(default=3000, ge=0, le=20000, description="반경 (m, 최대 20000)"),
    keyword: str | None = Query(default=None, max_length=100, description="예: 정신건강의학과"),
    page: int = Query(default=1, ge=1, le=45),
    size: int = Query(default=15, ge=1, le=15),
    current_user: UserClaimDTO = Depends(LOCATION_CONSENTS),
    kakao_map_service: KakaoMapService = Depends(get_kakao_map_service)
):
    result = await kakao_map_service.search_nearby_hospitals(latitude, longitude, radius, keyword, page, size)

    return ApiResponseDTO(
        success=True,
        message="주변 병원 검색 완료",
        data=result
    )
