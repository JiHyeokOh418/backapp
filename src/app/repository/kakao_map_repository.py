import httpx
from fastapi import Depends
from app.infrastructure.kakao_map import get_kakao_map_client


# 카카오 로컬 API 호출 (외부 데이터 접근 계층)
# - 카카오 응답 JSON을 그대로 돌려준다. DTO 변환과 예외 처리는 서비스에서 한다.
# - 좌표는 카카오 규칙대로 x=경도, y=위도로 보낸다.
# - API 문서: https://developers.kakao.com/docs/latest/ko/local/dev-guide
class KakaoMapRepository:

    def __init__(self, client: httpx.AsyncClient):
        self.client = client


    # 공통 GET: HTTP 오류는 httpx.HTTPStatusError로 올린다.
    async def _get(self, path: str, params: dict) -> dict:
        # 값이 없는 파라미터는 보내지 않는다. (카카오는 빈 값도 잘못된 값으로 본다)
        clean_params = {k: v for k, v in params.items() if v is not None}
        res = await self.client.get(path, params=clean_params)
        res.raise_for_status()
        return res.json()


    # 1. 주소 검색 (주소 -> 좌표)
    async def search_address(self, query: str, page: int = 1, size: int = 10) -> dict:
        return await self._get(
            "/v2/local/search/address.json",
            {"query": query, "page": page, "size": size},
        )


    # 2. 좌표 -> 주소 변환
    async def coord_to_address(self, longitude: float, latitude: float) -> dict:
        return await self._get(
            "/v2/local/geo/coord2address.json",
            {"x": longitude, "y": latitude},
        )


    # 3. 키워드로 장소 검색 (기준 좌표를 보내면 distance가 같이 온다)
    async def search_keyword(
        self,
        query: str,
        longitude: float | None = None,
        latitude: float | None = None,
        radius: int | None = None,
        category_group_code: str | None = None,
        sort: str = "accuracy",
        page: int = 1,
        size: int = 15,
    ) -> dict:
        return await self._get(
            "/v2/local/search/keyword.json",
            {
                "query": query,
                "x": longitude,
                "y": latitude,
                "radius": radius,
                "category_group_code": category_group_code,
                "sort": sort,
                "page": page,
                "size": size,
            },
        )


    # 4. 카테고리로 장소 검색 (중심 좌표 + 반경 필수)
    async def search_category(
        self,
        category_group_code: str,
        longitude: float,
        latitude: float,
        radius: int,
        sort: str = "distance",
        page: int = 1,
        size: int = 15,
    ) -> dict:
        return await self._get(
            "/v2/local/search/category.json",
            {
                "category_group_code": category_group_code,
                "x": longitude,
                "y": latitude,
                "radius": radius,
                "sort": sort,
                "page": page,
                "size": size,
            },
        )


# 의존성 주입 팩토리 함수
def get_kakao_map_repository(client: httpx.AsyncClient = Depends(get_kakao_map_client)) -> KakaoMapRepository:
    return KakaoMapRepository(client)
