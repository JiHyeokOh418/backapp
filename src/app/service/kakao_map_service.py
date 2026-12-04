from decimal import Decimal
import httpx
from fastapi import Depends, HTTPException, status
from app.infrastructure.kakao_map import KAKAO_REST_API_KEY
from app.repository.kakao_map_repository import KakaoMapRepository, get_kakao_map_repository
from app.schema.kakao_map_schema import (
    GeocodeResultDTO,
    ReverseGeocodeResultDTO,
    PlaceDTO,
    PlaceSearchResponseDTO,
)

# 카카오 카테고리 그룹 코드: 병원
HOSPITAL_CATEGORY_CODE = "HP8"


# 카카오맵(로컬 API) 비즈니스 로직: 카카오 응답 -> DTO 변환, 외부 API 오류를 우리 API 오류로 바꾼다.
class KakaoMapService:

    def __init__(self, repo: KakaoMapRepository):
        self.repo = repo


    # 카카오 호출 공통 처리
    # - 키 없음 / 키·권한 오류(401·403) / 호출 한도 초과(429) / 그 밖의 실패를 구분해 알려준다.
    # - 카카오 오류 내용(키 정보 등)은 응답에 그대로 내보내지 않는다.
    async def _call(self, coro):
        if not KAKAO_REST_API_KEY:
            coro.close()
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "지도 API 키가 설정되지 않았습니다.")

        try:
            return await coro
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if code == 400:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "지도 검색 조건이 올바르지 않습니다.")
            if code in (401, 403):
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, "지도 API 인증에 실패했습니다.")
            if code == 429:
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "지도 API 호출 한도를 넘었습니다. 잠시 후 다시 시도해 주세요.")
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "지도 API 호출에 실패했습니다.")
        except httpx.HTTPError:
            # 타임아웃·연결 실패
            raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "지도 API 응답이 없습니다.")


    # 카카오 장소 document -> PlaceDTO
    @staticmethod
    def _to_place(doc: dict) -> PlaceDTO:
        distance = doc.get("distance")
        return PlaceDTO(
            place_id=doc["id"],
            name=doc["place_name"],
            category_name=doc.get("category_name") or None,
            category_group_code=doc.get("category_group_code") or None,
            phone=doc.get("phone") or None,
            address=doc.get("address_name") or None,
            road_address=doc.get("road_address_name") or None,
            latitude=Decimal(doc["y"]),
            longitude=Decimal(doc["x"]),
            distance_m=int(distance) if distance else None,
            place_url=doc.get("place_url") or None,
        )


    @classmethod
    def _to_place_response(cls, data: dict) -> PlaceSearchResponseDTO:
        meta = data.get("meta", {})
        return PlaceSearchResponseDTO(
            total_count=meta.get("total_count", 0),
            pageable_count=meta.get("pageable_count", 0),
            is_end=meta.get("is_end", True),
            places=[cls._to_place(doc) for doc in data.get("documents", [])],
        )


    # 1. 주소 -> 좌표 (병원 등록 시 주소로 위도·경도·시도·시군구 채우기, 진료 요청 위치 입력 등)
    async def geocode(self, query: str, page: int, size: int) -> list[GeocodeResultDTO]:
        data = await self._call(self.repo.search_address(query, page, size))

        results = []
        for doc in data.get("documents", []):
            road = doc.get("road_address") or {}
            jibun = doc.get("address") or {}
            region = jibun or road  # 시도·시군구는 지번 주소 기준, 없으면 도로명 기준
            results.append(GeocodeResultDTO(
                address=doc["address_name"],
                road_address=road.get("address_name") or None,
                jibun_address=jibun.get("address_name") or None,
                sido=region.get("region_1depth_name") or None,
                sigungu=region.get("region_2depth_name") or None,
                dong=region.get("region_3depth_name") or None,
                zone_no=road.get("zone_no") or None,
                latitude=Decimal(doc["y"]),
                longitude=Decimal(doc["x"]),
            ))
        return results


    # 2. 좌표 -> 주소 (현재 위치를 주소로 보여줄 때). 주소가 없는 좌표(바다 등)는 None
    async def reverse_geocode(self, latitude: float, longitude: float) -> ReverseGeocodeResultDTO | None:
        data = await self._call(self.repo.coord_to_address(longitude, latitude))

        documents = data.get("documents", [])
        if not documents:
            return None

        doc = documents[0]
        road = doc.get("road_address") or {}
        jibun = doc.get("address") or {}
        region = jibun or road
        return ReverseGeocodeResultDTO(
            road_address=road.get("address_name") or None,
            jibun_address=jibun.get("address_name") or None,
            sido=region.get("region_1depth_name") or None,
            sigungu=region.get("region_2depth_name") or None,
            dong=region.get("region_3depth_name") or None,
        )


    # 3. 키워드 장소 검색
    async def search_places(
        self,
        query: str,
        latitude: float | None,
        longitude: float | None,
        radius: int | None,
        sort: str,
        page: int,
        size: int,
    ) -> PlaceSearchResponseDTO:
        has_center = latitude is not None and longitude is not None
        if (latitude is None) != (longitude is None):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "위도와 경도는 함께 보내야 합니다.")
        if sort == "distance" and not has_center:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "거리순 정렬은 위도·경도가 필요합니다.")

        data = await self._call(self.repo.search_keyword(
            query,
            longitude=longitude,
            latitude=latitude,
            radius=radius if has_center else None,  # 반경은 중심 좌표가 있을 때만 의미가 있다
            sort=sort,
            page=page,
            size=size,
        ))
        return self._to_place_response(data)


    # 4. 주변 병원 검색 (카테고리 HP8, 거리순). keyword를 주면 "정신건강의학과"처럼 키워드+병원 카테고리로 찾는다.
    async def search_nearby_hospitals(
        self,
        latitude: float,
        longitude: float,
        radius: int,
        keyword: str | None,
        page: int,
        size: int,
    ) -> PlaceSearchResponseDTO:
        if keyword:
            coro = self.repo.search_keyword(
                keyword,
                longitude=longitude,
                latitude=latitude,
                radius=radius,
                category_group_code=HOSPITAL_CATEGORY_CODE,
                sort="distance",
                page=page,
                size=size,
            )
        else:
            coro = self.repo.search_category(
                HOSPITAL_CATEGORY_CODE,
                longitude=longitude,
                latitude=latitude,
                radius=radius,
                sort="distance",
                page=page,
                size=size,
            )

        data = await self._call(coro)
        return self._to_place_response(data)


# 의존성 주입 팩토리 함수
def get_kakao_map_service(repo: KakaoMapRepository = Depends(get_kakao_map_repository)) -> KakaoMapService:
    return KakaoMapService(repo)
