"""
카카오맵 API 통합 테스트 (실제 DB·Redis·카카오 로컬 API 사용)

실행 (backapp 에서):
    python tests/kakao_map_api_test.py

흐름: 서버 시작(lifespan) -> 테스트 회원 넣기 -> HTTP로 /maps API 호출 -> 테스트 회원 정리
     - 정상 응답은 실제 카카오 API를 호출해서 확인한다. (.env에 KAKAO_REST_API_KEY 또는 KAKAO_CLIENT_ID 필요)
     - 카카오 오류(401·429·500·타임아웃)와 키 없음은 가짜 응답으로 바꿔서 확인한다.
     실패한 케이스가 있으면 종료 코드 1.
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx  # noqa: E402
from jose import jwt  # noqa: E402
from sqlalchemy import select, delete  # noqa: E402

from main import app  # noqa: E402
from app.infrastructure.postgresql import engine, AsyncSessionLocal  # noqa: E402
from app.models.user_model import User  # noqa: E402
from app.models.user_consent_model import UserConsent  # noqa: E402
from app.enums.consent_enum import ConsentType  # noqa: E402
from app.schema.user_schema import UserClaimDTO  # noqa: E402
from app.service.consent_service import CONSENT_POLICIES, REQUIRED_FOR_PATIENT  # noqa: E402
from app.util import jwt_token_util  # noqa: E402
import app.service.kakao_map_service as kakao_map_service_module  # noqa: E402
from app.dependencie import rate_limit_dependency  # noqa: E402


# 레이트 리밋은 끈다. (같은 회원·IP로 1분에 여러 번 부른다. 레이트 리밋 확인은 security_settings_test.py)
async def _no_rate_limit(*args, **kwargs) -> bool:
    return False


rate_limit_dependency.is_limited = _no_rate_limit

KST = timezone(timedelta(hours=9))
EMAIL_DOMAIN = "@test-map.mindbridge"
engine.echo = False  # SQL 로그 끄기

# 서울시청 (세종대로 110)
CITY_HALL_ADDRESS = "서울 중구 세종대로 110"
CITY_HALL_LAT, CITY_HALL_LON = 37.5665, 126.9780
# 동해 바다 한가운데 (주소 없음)
SEA_LAT, SEA_LON = 36.0, 131.5

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail="") -> None:
    results.append((name, bool(ok), str(detail)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  -> {detail}"))


def token_for(user: User) -> str:
    claims = UserClaimDTO(id=user.id, email=user.email, role=user.role, social_provider=user.social_provider).model_dump(mode="json")
    exp = datetime.now(timezone.utc) + timedelta(days=1)
    return jwt.encode({**claims, "typ": jwt_token_util.TOKEN_TYPE_ACCESS, "exp": exp}, jwt_token_util.SECRET_KEY, algorithm=jwt_token_util.ALGORITHM)


# ===== 테스트 데이터 =====
async def reset(db) -> None:
    # user_consents는 ON DELETE CASCADE라 회원과 함께 지워진다.
    await db.execute(delete(User).where(User.email.like(f"%{EMAIL_DOMAIN}")))
    await db.commit()


async def seed(db) -> dict[str, User]:
    users = {
        # 가입 필수 동의 + 위치정보 동의
        "p_loc": User(email=f"p_loc{EMAIL_DOMAIN}", name="위치동의", role="patient",
                      social_provider="google", social_id="test-map-p_loc"),
        # 가입 필수 동의만 (위치정보 동의 없음)
        "p_noloc": User(email=f"p_noloc{EMAIL_DOMAIN}", name="위치미동의", role="patient",
                        social_provider="google", social_id="test-map-p_noloc"),
    }
    db.add_all(users.values())
    await db.flush()

    now = datetime.now(KST)
    consent_types = {
        "p_loc": set(REQUIRED_FOR_PATIENT) | {ConsentType.LOCATION},
        "p_noloc": set(REQUIRED_FOR_PATIENT) - {ConsentType.LOCATION},
    }
    db.add_all(
        UserConsent(user_id=users[key].id, consent_type=t, version=CONSENT_POLICIES[t]["version"], agreed=True, created_at=now)
        for key, types in consent_types.items() for t in types
    )
    await db.commit()
    return users


# ===== 테스트 =====
async def run(c: httpx.AsyncClient, users: dict[str, User]) -> None:
    cookie = {key: {"access_token": token_for(u)} for key, u in users.items()}

    async def send(path: str, params: dict | None = None, who: str = "p_loc"):
        r = await c.get(path, params=params, cookies=cookie[who])
        body = r.json()
        return r.status_code, body.get("data"), body

    # ----- 권한 -----
    r = await c.get("/maps/geocode", params={"query": CITY_HALL_ADDRESS})
    check("권한: 쿠키 없음 -> 401", r.status_code == 401, r.status_code)

    s, _, body = await send("/maps/reverse-geocode", {"latitude": CITY_HALL_LAT, "longitude": CITY_HALL_LON}, who="p_noloc")
    check("권한: 위치정보 미동의 -> reverse-geocode 403 CONSENT_REQUIRED",
          s == 403 and body.get("detail", "").startswith("CONSENT_REQUIRED"), (s, body))
    s, _, body = await send("/maps/hospitals/nearby", {"latitude": CITY_HALL_LAT, "longitude": CITY_HALL_LON}, who="p_noloc")
    check("권한: 위치정보 미동의 -> hospitals/nearby 403", s == 403, (s, body))
    s, d, _ = await send("/maps/geocode", {"query": CITY_HALL_ADDRESS}, who="p_noloc")
    check("권한: 위치정보 미동의여도 geocode는 200", s == 200 and d, s)

    # ----- 1. 주소 -> 좌표 -----
    s, d, _ = await send("/maps/geocode", {"query": CITY_HALL_ADDRESS})
    first = d[0] if d else {}
    check("geocode: 200, 결과 있음", s == 200 and len(d) >= 1, (s, d))
    check("geocode: 서울시청 좌표 (오차 0.01도 이내)",
          abs(float(first.get("latitude", 0)) - CITY_HALL_LAT) < 0.01
          and abs(float(first.get("longitude", 0)) - CITY_HALL_LON) < 0.01, first)
    check("geocode: 시도 서울, 시군구 중구, 도로명·지번·우편번호 채움",
          first.get("sido") == "서울" and first.get("sigungu") == "중구"
          and first.get("roadAddress") and first.get("jibunAddress") and first.get("zoneNo"), first)
    check("geocode: 응답 키가 camelCase", {"roadAddress", "jibunAddress", "zoneNo"} <= set(first), list(first))

    s, d, body = await send("/maps/geocode", {"query": "ㅁㄴㅇㄹ존재하지않는주소12345"})
    check("geocode: 결과 없음 -> 200, 빈 목록", s == 200 and d == [] and body["message"] == "검색된 주소가 없습니다.", (s, body))

    s, _, _ = await send("/maps/geocode")
    check("geocode: query 없음 -> 422", s == 422, s)
    s, _, _ = await send("/maps/geocode", {"query": CITY_HALL_ADDRESS, "size": 31})
    check("geocode: size 31 -> 422", s == 422, s)

    # ----- 2. 좌표 -> 주소 -----
    s, d, _ = await send("/maps/reverse-geocode", {"latitude": CITY_HALL_LAT, "longitude": CITY_HALL_LON})
    check("reverse-geocode: 서울 중구, 지번 주소 있음",
          s == 200 and d and d["sido"] == "서울" and d["sigungu"] == "중구" and d["jibunAddress"], (s, d))

    s, d, body = await send("/maps/reverse-geocode", {"latitude": SEA_LAT, "longitude": SEA_LON})
    check("reverse-geocode: 바다 좌표 -> 200, data null", s == 200 and d is None, (s, body))

    s, _, _ = await send("/maps/reverse-geocode", {"latitude": 91, "longitude": CITY_HALL_LON})
    check("reverse-geocode: 위도 91 -> 422", s == 422, s)

    # ----- 3. 키워드 장소 검색 -----
    s, d, _ = await send("/maps/places", {"query": "서울시청"})
    places = (d or {}).get("places", [])
    check("places: 200, 결과 있음, 메타 채움",
          s == 200 and places and d["totalCount"] >= 1 and isinstance(d["isEnd"], bool), (s, d))
    check("places: 기준 좌표 없으면 distanceM null", all(p["distanceM"] is None for p in places), places[:1])

    s, d, _ = await send("/maps/places", {"query": "카페", "latitude": CITY_HALL_LAT, "longitude": CITY_HALL_LON,
                                          "radius": 500, "sort": "distance", "size": 5})
    places = (d or {}).get("places", [])
    distances = [p["distanceM"] for p in places]
    check("places: 거리순 -> distanceM 오름차순, 모두 반경 500m 이내",
          s == 200 and places and distances == sorted(distances) and all(0 <= x <= 500 for x in distances), distances)

    s, _, body = await send("/maps/places", {"query": "카페", "latitude": CITY_HALL_LAT})
    check("places: 위도만 보냄 -> 400", s == 400 and "함께" in body.get("detail", ""), (s, body))
    s, _, body = await send("/maps/places", {"query": "카페", "sort": "distance"})
    check("places: 좌표 없이 거리순 -> 400", s == 400, (s, body))
    s, _, _ = await send("/maps/places", {"query": "카페", "sort": "nearest"})
    check("places: sort 잘못된 값 -> 422", s == 422, s)

    # ----- 4. 주변 병원 -----
    s, d, _ = await send("/maps/hospitals/nearby", {"latitude": CITY_HALL_LAT, "longitude": CITY_HALL_LON,
                                                    "radius": 1000, "size": 15})
    places = (d or {}).get("places", [])
    distances = [p["distanceM"] for p in places]
    check("hospitals/nearby: 200, 결과 있음", s == 200 and places, (s, d))
    check("hospitals/nearby: 모두 병원 카테고리(HP8)", all(p["categoryGroupCode"] == "HP8" for p in places),
          [p["categoryGroupCode"] for p in places])
    check("hospitals/nearby: 거리순, 반경 1000m 이내",
          distances == sorted(distances) and all(0 <= x <= 1000 for x in distances), distances)

    s, d, _ = await send("/maps/hospitals/nearby", {"latitude": CITY_HALL_LAT, "longitude": CITY_HALL_LON,
                                                    "radius": 3000, "keyword": "정신건강의학과"})
    places = (d or {}).get("places", [])
    check("hospitals/nearby: keyword=정신건강의학과 -> 결과가 모두 HP8이고 카테고리에 정신건강의학과",
          s == 200 and places and all(p["categoryGroupCode"] == "HP8" for p in places)
          and all("정신건강의학과" in (p["categoryName"] or "") or "정신건강의학과" in p["name"] for p in places),
          [(p["name"], p["categoryName"]) for p in places])

    s, d, _ = await send("/maps/hospitals/nearby", {"latitude": SEA_LAT, "longitude": SEA_LON, "radius": 1000})
    check("hospitals/nearby: 바다 한가운데 -> 200, 빈 목록", s == 200 and d["places"] == [] and d["totalCount"] == 0, d)

    s, _, _ = await send("/maps/hospitals/nearby", {"latitude": CITY_HALL_LAT, "longitude": CITY_HALL_LON, "radius": 20001})
    check("hospitals/nearby: radius 20001 -> 422", s == 422, s)
    s, _, _ = await send("/maps/hospitals/nearby", {"latitude": CITY_HALL_LAT})
    check("hospitals/nearby: 경도 없음 -> 422", s == 422, s)

    # ----- 5. 카카오 오류 -> 우리 API 오류 (가짜 응답) -----
    real_client = app.state.kakao_map

    def fake_client(handler) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="https://dapi.kakao.com", transport=httpx.MockTransport(handler))

    def status_handler(code: int):
        return lambda request: httpx.Response(code, json={"errorType": "x", "message": "카카오 내부 메시지"})

    def timeout_handler(request):
        raise httpx.ConnectTimeout("timeout", request=request)

    cases = [
        ("카카오 401 -> 502", status_handler(401), 502),
        ("카카오 403 -> 502", status_handler(403), 502),
        ("카카오 429 -> 503", status_handler(429), 503),
        ("카카오 400 -> 400", status_handler(400), 400),
        ("카카오 500 -> 502", status_handler(500), 502),
        ("카카오 타임아웃 -> 504", timeout_handler, 504),
    ]
    try:
        for name, handler, expected in cases:
            async with fake_client(handler) as fake:
                app.state.kakao_map = fake
                s, _, body = await send("/maps/geocode", {"query": CITY_HALL_ADDRESS})
            check(f"오류: {name}, 카카오 메시지 노출 안 함",
                  s == expected and "카카오 내부 메시지" not in body.get("detail", ""), (s, body))
    finally:
        app.state.kakao_map = real_client

    # ----- 6. 키 없음 -> 503 (카카오를 호출하지 않는다) -----
    called = []

    def record_handler(request):
        called.append(request)
        return httpx.Response(200, json={"documents": [], "meta": {}})

    real_key = kakao_map_service_module.KAKAO_REST_API_KEY
    try:
        kakao_map_service_module.KAKAO_REST_API_KEY = None
        async with fake_client(record_handler) as fake:
            app.state.kakao_map = fake
            s, _, body = await send("/maps/geocode", {"query": CITY_HALL_ADDRESS})
        check("키 없음: 503, 카카오 호출 0회",
              s == 503 and body.get("detail") == "지도 API 키가 설정되지 않았습니다." and not called, (s, body, len(called)))
    finally:
        kakao_map_service_module.KAKAO_REST_API_KEY = real_key
        app.state.kakao_map = real_client


async def main() -> int:
    async with app.router.lifespan_context(app):
        async with AsyncSessionLocal() as db:
            await reset(db)
            users = await seed(db)
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                await run(client, users)
        except Exception as e:  # 테스트 코드 자체가 깨져도 정리는 한다
            import traceback
            traceback.print_exc()
            check("테스트 실행 중 예외", False, repr(e))
        finally:
            async with AsyncSessionLocal() as db:
                await reset(db)
            print("\n정리: 테스트 데이터 삭제")

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
