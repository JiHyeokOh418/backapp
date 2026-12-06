"""
보안 설정 테스트: 운영 설정 검사 · 레이트 리밋 · 보안 헤더 (레이트 리밋은 실제 Redis 사용, DB는 쓰지 않음)

실행 (backapp/src 에서):
    python ../tests/security_settings_test.py

- 운영 설정 검사: 모듈 상수(app_env.IS_PRODUCTION, MOBILE_REDIRECT_URI_PREFIXES, COOKIE_SECURE, SECRET_KEY, CORS_ORIGINS)를
  바꿔 가며 check_production_settings()를 부른다. 끝나면 원래 값으로 되돌린다.
- 레이트 리밋: 테스트용 작은 앱(실제 get_current_user·Redis)에 한도 3회/60초를 걸어 확인한다.
  시각은 rate_limit_dependency._now를 바꿔 고정한다. (sleep 없음)
  카운터 키 이름은 실행마다 달라서 다른 키와 섞이지 않고, 끝나면 지운다.
- 보안 헤더: main.app을 lifespan 없이 부른다. (state.redis만 넣는다)
실패한 케이스가 있으면 종료 코드 1.
"""
import asyncio
import logging
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx  # noqa: E402
from fastapi import Depends, FastAPI  # noqa: E402
from main import app as main_app  # noqa: E402
from app.infrastructure.redis import redis_client  # noqa: E402
from app.security import app_env, cors  # noqa: E402
from app.security.app_env import parse_app_env  # noqa: E402
from app.security.settings_check import check_production_settings  # noqa: E402
from app.security.security_headers import API_CSP, DOCS_CSP, HSTS  # noqa: E402
from app.service import auth_service  # noqa: E402
from app.api import auth_api  # noqa: E402
from app.util import jwt_token_util  # noqa: E402
from app.dependencie import auth_dependency, rate_limit_dependency  # noqa: E402
from app.dependencie.rate_limit_dependency import rate_limit, RATE_LIMITED_DETAIL, _read_limit  # noqa: E402
from app.dependencie.auth_dependency import get_current_user  # noqa: E402
from app.repository.redis_repository import get_redis_repository  # noqa: E402
from app.schema.user_schema import UserClaimDTO  # noqa: E402
from app.enums.user_enum import UserRole, UserSocialProvider  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail="") -> None:
    results.append((name, bool(ok), str(detail)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  -> {detail}"))


class ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


# check_production_settings() -> 예외 메시지 (통과하면 None)
def settings_error() -> str | None:
    try:
        check_production_settings()
        return None
    except RuntimeError as e:
        return str(e)


# ============================================================
# 1. 운영 설정 검사
# ============================================================
def test_settings_check() -> None:
    secret = "s3cr3t-" + "x" * 40  # 47자
    original = (app_env.IS_PRODUCTION, auth_service.MOBILE_REDIRECT_URI_PREFIXES, auth_api.COOKIE_SECURE,
                jwt_token_util.SECRET_KEY, cors.CORS_ORIGINS)
    good = {"prefixes": ["workspace://"], "secure": True, "key": secret, "origins": ["https://doctor.example.com"]}

    def apply(production: bool, prefixes, secure, key, origins) -> None:
        app_env.IS_PRODUCTION = production
        auth_service.MOBILE_REDIRECT_URI_PREFIXES = prefixes
        auth_api.COOKIE_SECURE = secure
        jwt_token_util.SECRET_KEY = key
        cors.CORS_ORIGINS = origins

    logs = ListHandler()
    logging.getLogger("app.security.settings_check").addHandler(logs)
    try:
        # 개발: 개발용 값이 있어도 검사하지 않음
        apply(False, ["workspace://", "exp://"], False, "short", ["http://localhost:3000"])
        check("설정 검사(개발): 개발용 값이어도 통과", settings_error() is None)

        apply(True, **good)
        check("설정 검사(운영): 올바른 값 -> 통과", settings_error() is None)
        check("설정 검사(운영): localhost 없으면 경고 없음", not logs.messages, logs.messages)

        for label, change, name in (
            ("exp:// 허용", {"prefixes": ["workspace://", "exp://"]}, "MOBILE_REDIRECT_URI_PREFIXES"),
            ("exps:// 허용", {"prefixes": ["exps://192.168.0.2:8081"]}, "MOBILE_REDIRECT_URI_PREFIXES"),
            ("COOKIE_SECURE=false", {"secure": False}, "COOKIE_SECURE"),
            ("SECRET_KEY 없음", {"key": None}, "SECRET_KEY"),
            ("SECRET_KEY 31자", {"key": "k" * 31}, "SECRET_KEY"),
        ):
            apply(True, **{**good, **change})
            error = settings_error()
            check(f"설정 검사(운영): {label} -> RuntimeError에 {name}", error is not None and name in error, error)

        apply(True, **{**good, "key": "k" * 32})
        check("설정 검사(운영): SECRET_KEY 32자 -> 통과", settings_error() is None)

        short_secret = "abcDEF123-short-secret"
        apply(True, ["exp://"], False, short_secret, good["origins"])
        error = settings_error() or ""
        check("설정 검사(운영): 위반 3개를 한 번에 알림",
              all(n in error for n in ("MOBILE_REDIRECT_URI_PREFIXES", "COOKIE_SECURE", "SECRET_KEY")), error)
        check("설정 검사(운영): 메시지에 SECRET_KEY 값 없음", short_secret not in error, error)
        apply(True, ["exp://"], True, secret, good["origins"])
        error = settings_error() or ""
        check("설정 검사(운영): 다른 항목 위반 메시지에도 SECRET_KEY 값 없음", error and secret not in error, error)

        logs.messages.clear()
        apply(True, **{**good, "origins": ["https://doctor.example.com", "http://localhost:3000"]})
        check("설정 검사(운영): CORS localhost -> 오류 아님", settings_error() is None)
        check("설정 검사(운영): CORS localhost -> 경고 로그", any("CORS_ORIGINS" in m for m in logs.messages), logs.messages)
    finally:
        apply(*original)
        logging.getLogger("app.security.settings_check").removeHandler(logs)

    # APP_ENV 값
    check("APP_ENV: 없으면 development", parse_app_env(None) == "development")
    check("APP_ENV: production", parse_app_env("production") == "production")
    for typo in ("prod", "Production", "dev", "staging"):
        try:
            parse_app_env(typo)
            ok = False
        except RuntimeError:
            ok = True
        check(f"APP_ENV: 오타 {typo!r} -> RuntimeError", ok)

    # 레이트 리밋 한도 환경 변수
    os.environ["RATE_LIMIT_TEST_ENV"] = "5/30"
    check("레이트 리밋 환경 변수: '5/30' 반영", _read_limit("test_env", 1, 1) == (5, 30))
    for bad in ("5", "a/b", "0/60", "5/0"):
        os.environ["RATE_LIMIT_TEST_ENV"] = bad
        try:
            _read_limit("test_env", 1, 1)
            ok = False
        except RuntimeError:
            ok = True
        check(f"레이트 리밋 환경 변수: {bad!r} -> RuntimeError", ok)
    del os.environ["RATE_LIMIT_TEST_ENV"]


# ============================================================
# 2. 레이트 리밋
# ============================================================
def token(user_id: int) -> str:
    claims = UserClaimDTO(id=user_id, email=f"ratelimit-{user_id}@test.example", role=UserRole.PATIENT,
                          social_provider=UserSocialProvider.GOOGLE)
    return jwt_token_util.generate_access_token(claims)


# 레이트 리밋이 보는 시각을 고정한다 (rate_limit_dependency._now 대신)
class FakeClock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


class BrokenRedisRepo:
    async def eval(self, *args, **kwargs):
        raise ConnectionError("redis down")


async def test_rate_limit() -> None:
    run_id = uuid.uuid4().hex[:8]
    limit, window = 3, 60
    user_name, ip_name = f"test_user_{run_id}", f"test_ip_{run_id}"
    base = (int(time.time()) // window + 1000) * window  # 어떤 구간의 시작 시각 (실제 시각과 겹치지 않게 먼 미래)
    clock = FakeClock(base + 10)
    original_now = rate_limit_dependency._now

    # get_current_user를 몇 번 해석하는지 센다 (같은 요청에서 재사용하는지)
    parse_calls = []
    original_parse = auth_dependency.parse_token

    def counting_parse(t):
        parse_calls.append(t)
        return original_parse(t)

    app = FastAPI()
    app.state.redis = redis_client

    @app.get("/user", dependencies=[Depends(rate_limit(user_name, limit, window))])
    async def by_user(current_user: UserClaimDTO = Depends(get_current_user)):
        return {"id": current_user.id}

    @app.get("/ip", dependencies=[Depends(rate_limit(ip_name, limit, window, key="ip"))])
    async def by_ip():
        return {"ok": True}

    auth_dependency.parse_token = counting_parse
    rate_limit_dependency._now = clock
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            a = {"Authorization": f"Bearer {token(900001)}"}
            b = {"Authorization": f"Bearer {token(900002)}"}

            statuses = [(await c.get("/user", headers=a)).status_code for _ in range(limit)]
            check(f"레이트 리밋(user): 한도 {limit}회까지 200", statuses == [200] * limit, statuses)
            r = await c.get("/user", headers=a)
            check("레이트 리밋(user): 다음 요청 429 + RATE_LIMITED",
                  r.status_code == 429 and r.json().get("detail") == RATE_LIMITED_DETAIL, (r.status_code, r.text))
            check("레이트 리밋(user): Retry-After = 현재 구간 끝까지 남은 초 (구간 10초 지점 -> 50)",
                  r.headers.get("retry-after") == "50", r.headers.get("retry-after"))
            r = await c.get("/user", headers=b)
            check("레이트 리밋(user): 다른 회원은 따로 셈 -> 200", r.status_code == 200, r.status_code)

            parse_calls.clear()
            await c.get("/user", headers=b)
            check("레이트 리밋(user): 같은 요청에서 토큰을 한 번만 해석", len(parse_calls) == 1, len(parse_calls))

            r = await c.get("/user")
            check("레이트 리밋(user): 토큰 없음 -> 401 (세지 않음)", r.status_code == 401, r.status_code)

            # 구간 경계: 이전 구간 끝에 한도만큼 + 다음 구간 시작에 1번 -> 거부 (고정 구간이면 통과했을 요청)
            d = {"Authorization": f"Bearer {token(900003)}"}
            clock.now = base + window - 0.1
            statuses = [(await c.get("/user", headers=d)).status_code for _ in range(limit)]
            check("슬라이딩: 구간 끝(59.9초)에 한도만큼 200", statuses == [200] * limit, statuses)
            clock.now = base + window + 0.1
            r = await c.get("/user", headers=d)
            check("슬라이딩: 다음 구간 시작(60.1초)에 추가 요청 -> 429 (경계에서 2배 통과 안 함)", r.status_code == 429, r.status_code)
            check("슬라이딩: Retry-After 최소 1 이상, 구간 이하",
                  1 <= int(r.headers.get("retry-after", "0")) <= window, r.headers.get("retry-after"))

            # 이전 구간 몫이 줄어들면 다시 통과: 다음 구간 50초 지점 -> 3 × (1 − 50/60) + 2 = 2.5 <= 3
            clock.now = base + window + 50
            r = await c.get("/user", headers=d)
            check("슬라이딩: 이전 구간 몫이 줄면 같은 구간 안에서도 다시 200", r.status_code == 200, r.status_code)

            clock.now = base + window * 3 + 1
            r = await c.get("/user", headers=a)
            check("슬라이딩: 충분히 시간이 지나면 다시 200", r.status_code == 200, r.status_code)

            # PTTL(밀리초): 만료 없는 키는 -1. 다음 구간에서 이전 구간으로 읽으므로 만료는 2 × 구간
            ttls = [await redis_client.pttl(k) async for k in redis_client.scan_iter(f"rate_limit:{user_name}:*")]
            check("레이트 리밋: 카운터 키에 만료가 걸림 (구간 < PTTL <= 2 × 구간)",
                  bool(ttls) and all(window * 1000 < t <= window * 2000 for t in ttls), ttls)

        # IP 기준: 접속 IP별로 따로 센다
        clock.now = base + 10
        ip_a = httpx.ASGITransport(app=app, client=("10.0.0.1", 1111))
        ip_b = httpx.ASGITransport(app=app, client=("10.0.0.2", 2222))
        async with httpx.AsyncClient(transport=ip_a, base_url="http://test") as ca, \
                httpx.AsyncClient(transport=ip_b, base_url="http://test") as cb:
            statuses = [(await ca.get("/ip")).status_code for _ in range(limit + 1)]
            check(f"레이트 리밋(ip): {limit}회 200 다음 429", statuses == [200] * limit + [429], statuses)
            r = await ca.get("/ip", headers={"X-Forwarded-For": "10.9.9.9"})
            check("레이트 리밋(ip): X-Forwarded-For로 바꿔도 429 (헤더 무시)", r.status_code == 429, r.status_code)
            r = await cb.get("/ip")
            check("레이트 리밋(ip): 다른 IP는 따로 셈 -> 200", r.status_code == 200, r.status_code)

        # Redis 오류: 막지 않고 통과 + 경고
        logs = ListHandler()
        rate_limit_dependency.logger.addHandler(logs)
        app.dependency_overrides[get_redis_repository] = lambda: BrokenRedisRepo()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
                statuses = [(await c.get("/ip")).status_code for _ in range(limit + 2)]
            check("레이트 리밋: Redis 오류면 통과", statuses == [200] * (limit + 2), statuses)
            check("레이트 리밋: Redis 오류 경고 로그", any("레이트 리밋 확인 실패" in m for m in logs.messages), logs.messages)
        finally:
            app.dependency_overrides.clear()
            rate_limit_dependency.logger.removeHandler(logs)
    finally:
        auth_dependency.parse_token = original_parse
        rate_limit_dependency._now = original_now
        keys = [k async for k in redis_client.scan_iter(f"rate_limit:test_*_{run_id}:*")]
        if keys:
            await redis_client.delete(*keys)

    # 실제 라우터에 걸렸는지 (의존성 목록)
    routes = {(r.path, tuple(sorted(r.methods))): r for r in main_app.routes if hasattr(r, "dependant")}

    def has_rate_limit(path: str, method: str) -> bool:
        route = routes.get((path, (method,)))
        if route is None:
            return False

        def walk(dep):
            return any(d.call.__module__ == rate_limit_dependency.__name__ or walk(d) for d in dep.dependencies)
        return walk(route.dependant)

    for path, method in (
        ("/chat/sessions/{session_id}/messages", "POST"), ("/chat/sessions/{session_id}/start", "POST"),
        ("/chat/sessions/{session_id}/end", "POST"), ("/care-requests", "POST"), ("/care-requests/direct", "POST"),
        ("/care-requests/{request_id}/messages", "POST"), ("/maps/geocode", "GET"), ("/maps/hospitals/nearby", "GET"),
        ("/auth/google", "GET"), ("/auth/kakao", "GET"), ("/auth/naver", "GET"), ("/auth/naver/callback", "GET"),
        ("/auth/mobile/token", "POST"), ("/auth/refresh", "POST"),
    ):
        check(f"레이트 리밋 적용: {method} {path}", has_rate_limit(path, method))
    check("레이트 리밋 미적용: GET /care-requests/{request_id}/messages (폴링)",
          not has_rate_limit("/care-requests/{request_id}/messages", "GET"))
    openapi = main_app.openapi()
    check("Swagger: POST /chat/sessions/{session_id}/messages에 429",
          "429" in openapi["paths"]["/chat/sessions/{session_id}/messages"]["post"]["responses"])


# ============================================================
# 3. 보안 헤더
# ============================================================
async def test_security_headers() -> None:
    main_app.state.redis = redis_client  # /auth/google 시작(state 저장)에 필요. lifespan은 돌리지 않는다
    created_states = []
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main_app), base_url="http://test") as c:
            r = await c.get("/")
            check("헤더: 일반 응답 CSP = default-src 'none'; frame-ancestors 'none'",
                  r.headers.get("content-security-policy") == API_CSP, r.headers.get("content-security-policy"))
            check("헤더: Referrer-Policy no-referrer", r.headers.get("referrer-policy") == "no-referrer")
            check("헤더: X-Frame-Options·X-Content-Type-Options 유지",
                  r.headers.get("x-frame-options") == "DENY" and r.headers.get("x-content-type-options") == "nosniff")
            check("헤더: 개발에서는 HSTS 없음", "strict-transport-security" not in r.headers)

            for path in ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"):
                r = await c.get(path)
                check(f"헤더: {path} -> 200 + Swagger용 CSP",
                      r.status_code == 200 and r.headers.get("content-security-policy") == DOCS_CSP,
                      (r.status_code, r.headers.get("content-security-policy")))
            r = await c.get("/docsx")
            check("헤더: /docsx는 Swagger 경로 아님 -> 일반 CSP", r.headers.get("content-security-policy") == API_CSP)

            r = await c.get("/auth/google")
            location = r.headers.get("location", "")
            if "state=" in location:
                created_states.append(location.split("state=")[1].split("&")[0])
            check("헤더: 소셜 로그인 307에도 헤더가 붙고 Location은 그대로",
                  r.status_code == 307 and location.startswith(auth_api.GOOGLE_AUTH_URL or "")
                  and r.headers.get("content-security-policy") == API_CSP, (r.status_code, location[:80]))

            app_env.IS_PRODUCTION = True
            try:
                r = await c.get("/")
                check("헤더: 운영에서는 HSTS max-age=31536000 (includeSubDomains 없음)",
                      r.headers.get("strict-transport-security") == HSTS == "max-age=31536000",
                      r.headers.get("strict-transport-security"))
            finally:
                app_env.IS_PRODUCTION = False
    finally:
        for state in created_states:
            await redis_client.delete(f"{auth_service.OAUTH_STATE_PREFIX}{state}")

    check("문서: 개발에서는 /docs·/redoc·/openapi.json 켜짐",
          (main_app.docs_url, main_app.redoc_url, main_app.openapi_url) == ("/docs", "/redoc", "/openapi.json"))


# main.py를 운영 값으로 새 프로세스에서 import -> (종료 코드, 출력)
# - 환경 변수가 .env보다 우선한다. (load_dotenv는 이미 있는 값을 덮어쓰지 않는다)
def import_main_with(env: dict) -> tuple[int, str]:
    import subprocess
    code = "import main; print('DOCS', main.app.docs_url, main.app.redoc_url, main.app.openapi_url)"
    p = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parent.parent / "src",
                       env={**os.environ, **env}, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout + p.stderr


def test_production_startup() -> None:
    good = {"APP_ENV": "production", "COOKIE_SECURE": "true", "MOBILE_REDIRECT_URI_PREFIXES": "workspace://",
            "SECRET_KEY": "p" * 64, "CORS_ORIGINS": "https://doctor.example.com"}
    code, out = import_main_with(good)
    check("운영 시작: 올바른 값 -> 시작, 문서 3개 모두 꺼짐", code == 0 and "DOCS None None None" in out, out[-300:])

    bad_secret = "bad-secret-value"
    code, out = import_main_with({**good, "MOBILE_REDIRECT_URI_PREFIXES": "workspace://,exp://", "SECRET_KEY": bad_secret})
    check("운영 시작: exp:// + 짧은 SECRET_KEY -> 시작 거부(RuntimeError)",
          code != 0 and "RuntimeError" in out and "MOBILE_REDIRECT_URI_PREFIXES" in out and "SECRET_KEY" in out, out[-300:])
    check("운영 시작: 거부 메시지에 SECRET_KEY 값 없음", bad_secret not in out)

    code, out = import_main_with({"APP_ENV": "prod"})
    check("APP_ENV 오타 'prod' -> 시작 거부", code != 0 and "APP_ENV" in out, out[-300:])


async def main() -> int:
    test_settings_check()
    test_production_startup()
    try:
        await test_rate_limit()
        await test_security_headers()
    except Exception as e:  # 테스트 코드 자체가 깨져도 결과는 낸다
        import traceback
        traceback.print_exc()
        check("테스트 실행 중 예외", False, repr(e))
    finally:
        await redis_client.aclose()

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
