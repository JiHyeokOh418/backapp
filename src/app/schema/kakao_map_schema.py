from decimal import Decimal
from app.schema.common_schema import BaseDTO

# 카카오맵(로컬 API) 응답 DTO
# 규칙: BaseDTO 상속, 프론트와는 camelCase로 주고받는다.
# - 좌표는 latitude(위도, 카카오 y)·longitude(경도, 카카오 x)로 바꿔서 내려준다. (hospitals 테이블·진료 요청과 같은 이름)


# 주소 -> 좌표 변환 결과 한 건
class GeocodeResultDTO(BaseDTO):
    address: str                    # 검색된 주소 전체 (지번 또는 도로명)
    road_address: str | None = None # 도로명 주소
    jibun_address: str | None = None# 지번 주소
    sido: str | None = None         # 시·도 (예: 서울)
    sigungu: str | None = None      # 시·군·구 (예: 강남구)
    dong: str | None = None         # 읍·면·동
    zone_no: str | None = None      # 우편번호 (도로명 주소일 때만)
    latitude: Decimal               # 위도
    longitude: Decimal              # 경도


# 좌표 -> 주소 변환 결과
class ReverseGeocodeResultDTO(BaseDTO):
    road_address: str | None = None # 도로명 주소 (없는 위치도 있다)
    jibun_address: str | None = None# 지번 주소
    sido: str | None = None
    sigungu: str | None = None
    dong: str | None = None


# 장소(키워드·카테고리) 검색 결과 한 건
class PlaceDTO(BaseDTO):
    place_id: str                   # 카카오 장소 ID
    name: str                       # 장소 이름
    category_name: str | None = None# 카테고리 (예: 의료,건강 > 병원 > 정신건강의학과)
    category_group_code: str | None = None  # 카테고리 그룹 코드 (병원 HP8, 약국 PM9 등)
    phone: str | None = None
    address: str | None = None      # 지번 주소
    road_address: str | None = None # 도로명 주소
    latitude: Decimal
    longitude: Decimal
    distance_m: int | None = None   # 기준 좌표에서의 거리 (m). 기준 좌표를 보낸 경우만
    place_url: str | None = None    # 카카오맵 상세 페이지 URL


# 검색 결과 목록 + 페이지 정보 (카카오 meta)
class PlaceSearchResponseDTO(BaseDTO):
    total_count: int                # 검색된 전체 개수
    pageable_count: int             # 실제로 페이지를 넘겨 받을 수 있는 개수 (최대 45)
    is_end: bool                    # 마지막 페이지 여부
    places: list[PlaceDTO]
