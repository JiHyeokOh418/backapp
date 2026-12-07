"""
모바일 소셜 로그인 통합 테스트 (실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/mobile_auth_api_test.py

흐름: 서버 시작(lifespan) -> HTTP로 로그인 시작/콜백/코드 교환/재발급/로그아웃 호출 -> redis 키·쿠키·리다이렉트 확인
     -> 테스트 회원(social_id 'mobileauth-%')·redis 키 정리. 실패한 케이스가 있으면 종료 코드 1.
- 구글·카카오·네이버 서버는 부를 수 없으므로 auth_api의 httpx를 가짜 클라이언트로 바꾼다. (그 뒤 회원 조회/가입은 실제 DB)
- 모바일 허용 접두사는 .env와 상관없이 테스트용 값(TEST_PREFIX)으로 바꿔서 확인한다.
- 확인 항목
  1) 웹: client 없이 시작 -> state 값 {"client": "web", "callbackUri": 웹용}, 콜백 -> 쿠키(설정값 그대로) + FRONTEND_URL (기존 동작 불변)
  2) 모바일 시작: redirect_uri 없음/허용 안 됨/모르는 client -> 400, 허용 -> state에 client·redirectUri 저장
  3) state 1회용, 깨진 state -> 서비스 None, 콜백은 웹 /login?error=login_failed
  4) 웹 콜백 실패도 FRONTEND_URL/login?error=... (취소 cancelled, 이메일 없음 social_info_missing)
     모바일 콜백: 쿠키 없이 redirect_uri?code=..., 토큰은 URL에 없음, 코드 1분 만료
     취소(code 없음) -> error=cancelled, 이메일 없음 -> error=social_info_missing
  5) 코드 교환 1회용 (두 번째 401), 없는 코드 401
  6) Bearer 헤더 인증 (get_current_user, get_optional_user, 쿠키 우선), 로그아웃
  7) refresh: body의 refreshToken, 쿠키 방식 그대로. (세션·회전은 auth_session_api_test.py) 실패하면 access·refresh 쿠키 삭제 (웹 / <-> /login 무한 이동 방지)
  8) 토큰 만료: access 30분, refresh 14일 (JWT exp, 쿠키 max_age, redis TTL이 상수와 같음)
  9) 제공처 응답 실패: 토큰 4xx·access_token 없음, 사용자 정보 4xx·JSON 아님, 네트워크 오류, 사용자 번호 없음
     -> login_failed, 회원 안 만듦, 로그에 제공처·단계·상태만 (코드·토큰·이메일 없음), 제한 시간 10초
  10) 콜백 주소 웹·앱 분리: 웹은 {PROVIDER}_REDIRECT_URI, 모바일은 {PROVIDER}_MOBILE_REDIRECT_URI(테스트용 값으로 바꿈)
     -> 제공처 로그인 주소·state의 callbackUri·토큰 요청 redirect_uri가 같은 값. 앱용이 비었거나 옛 state면 웹용
  11) PKCE (S256): 올바른 verifier -> 교환 성공, 틀린 verifier -> 401 + 코드 삭제(맞는 verifier로 다시 해도 401),
     challenge 있는데 verifier 없음 -> 401, method plain·형식 틀린 challenge -> 시작 400,
     challenge 없이 시작: 개발은 통과(경고 로그), 운영은 400 (app_env.IS_PRODUCTION을 바꿔서 확인), 웹은 challenge를 저장하지 않음
  12) 레이트 리밋 초과 (rate_limit_dependency.is_limited를 이름별로 True로 바꿔 강제한다. 실제 카운팅은 security_settings_test.py)
     시작: 웹·허용 안 된 redirect_uri·redirect_uri 없음 -> FRONTEND_URL/login?error=rate_limited, 허용된 앱 딥링크 -> redirect_uri?error=rate_limited,
           어느 경우든 state를 만들지 않음
     콜백: 모바일 state -> 딥링크 ?error=rate_limited + state 남김(풀린 뒤 같은 state로 로그인 이어짐), state 없음·모름 -> 웹 로그인 화면
     코드 교환·재발급: 그대로 JSON 429 + Retry-After
- 레이트 리밋은 doctor_api_test를 import할 때 꺼진다. (로그인 시작을 1분에 30번 넘게 부른다)
"""
import asyncio
import base64
import hashlib
import json
import logging
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from jose import jwt  # noqa: E402
from starlette.requests import Request  # noqa: E402
from sqlalchemy import text  # noqa: E402
from doctor_api_test import app, AsyncSessionLocal, results, check, scalar  # noqa: E402
from app.infrastructure.redis import redis_client  # noqa: E402
from app.api import auth_api  # noqa: E402
from app.security import app_env  # noqa: E402
from app.service import auth_service as auth_service_module  # noqa: E402
from app.service.auth_service import (  # noqa: E402
    AuthService, OAUTH_STATE_PREFIX, OAUTH_MOBILE_CODE_PREFIX, REFRESH_SESSION_PREFIX, TOKEN_BLACKLIST_PREFIX
)
from app.repository.redis_repository import RedisRepository  # noqa: E402
from app.dependencie.auth_dependency import get_access_token_from_request  # noqa: E402
from app.dependencie.consent_dependency import get_optional_user  # noqa: E402
from app.dependencie import rate_limit_dependency  # noqa: E402
from app.dependencie.rate_limit_dependency import RATE_LIMITED_DETAIL  # noqa: E402
from app.util.jwt_token_util import ACCESS_TOKEN_EXPIRE_SECONDS, REFRESH_TOKEN_EXPIRE_SECONDS  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402

EMAIL_DOMAIN = seed_module.EMAIL_DOMAIN
TEST_PREFIX = "mindbridge-test://"
MOBILE_REDIRECT = f"{TEST_PREFIX}auth/callback"

# 가짜 제공자가 돌려줄 사용자 정보 (케이스마다 바꾼다)
fake_userinfo: dict = {}
# 가짜 제공자의 응답 상태 (케이스마다 바꾸고 provider_fails()가 기본값으로 되돌린다)
DEFAULT_PROVIDER = {
    "token_status": 200, "token_body": {"access_token": "fake-provider-token"},
    "userinfo_status": 200, "userinfo_not_json": False, "error": None
}
fake_provider: dict = dict(DEFAULT_PROVIDER)
# 가짜 클라이언트를 만들 때 받은 timeout
client_timeouts: list = []
# 가짜 제공처가 받은 토큰 요청 body (redirect_uri 확인용)
token_requests: list[dict] = []
# 테스트용 앱 콜백 주소 (.env 값 대신)
MOBILE_CALLBACK = {p: f"https://mobileauth-test.example/auth/{p}/callback" for p in ("google", "kakao", "naver")}
# 테스트가 만든 redis 키 (정리용)
created_keys: set[str] = set()
# 세션을 만든 테스트 회원 (정리 때 모든 세션 삭제)
created_user_ids: set[int] = set()


# 그 회원의 세션 {세션 키: 세션 값}
async def sessions_of(user_id) -> dict[str, dict]:
    return {k: await redis_client.hgetall(k) async for k in redis_client.scan_iter(f"{REFRESH_SESSION_PREFIX}{user_id}:*")}


def sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# PKCE challenge = base64url(sha256(verifier)), 패딩 없음 (RFC 7636 부록 B 값으로 확인한다)
def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


PKCE_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
PKCE_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


# auth_api의 httpx.AsyncClient 대신 쓰는 가짜 클라이언트 (토큰 요청 -> 가짜 토큰, 사용자 정보 -> fake_userinfo)
class FakeResponse:
    def __init__(self, data, status_code: int = 200, not_json: bool = False):
        self._data = data
        self.status_code = status_code
        self._not_json = not_json

    def json(self):
        if self._not_json:  # HTML 오류 페이지 같은 응답
            raise json.JSONDecodeError("not json", "<html>", 0)
        return self._data


class FakeAsyncClient:
    def __init__(self, *args, timeout=None, **kwargs):
        client_timeouts.append(timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, data=None, **kwargs):
        token_requests.append(dict(data or {}))
        if fake_provider["error"]:
            raise fake_provider["error"]
        return FakeResponse(fake_provider["token_body"], fake_provider["token_status"])

    async def get(self, url, headers=None, **kwargs):
        return FakeResponse(fake_userinfo, fake_provider["userinfo_status"], fake_provider["userinfo_not_json"])


class FakeHttpx:
    AsyncClient = FakeAsyncClient
    HTTPError = httpx.HTTPError


# auth_api 로그를 모은다 (제공처 실패 로그 확인용)
class ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


log_handler = ListHandler()


def query_of(url: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


# JWT exp가 지금부터 몇 초 뒤인지 (서명 검증 없이 payload만 본다)
def seconds_left(token: str) -> int:
    return int(jwt.get_unverified_claims(token)["exp"] - time.time())


# 만료 시간이 기대값(초)과 같은지. 발급 후 몇 초 지났을 수 있어 5초 오차를 둔다.
def near(value: int, expected: int) -> bool:
    return expected - 5 <= value <= expected


# 웹 로그인 실패 리다이렉트 주소: FRONTEND_URL/login?error=...
def web_login_error(error: str) -> str:
    return f"{auth_api.FRONTEND_URL.rstrip('/')}/login?error={error}"


# 307 + 기대한 주소 + 쿠키 없음
def is_redirect(r, location: str) -> bool:
    return r.status_code == 307 and r.headers.get("location") == location and not r.headers.get_list("set-cookie")


def make_request(cookies: dict | None = None, headers: dict | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        raw_headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw_headers, "query_string": b""})


# 이 테스트가 만든 회원만 지운다. (가입만 하므로 다른 테이블 행은 CASCADE로 함께 지워진다)
async def delete_test_users() -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(text("DELETE FROM users WHERE social_id LIKE 'mobileauth-%'"))
        await db.commit()


async def run(c: httpx.AsyncClient) -> None:
    global fake_userinfo

    # 로그인 시작 -> (status, location, state)
    async def start(provider: str, **params):
        r = await c.get(f"/auth/{provider}", params=params)
        location = r.headers.get("location", "")
        state = query_of(location).get("state") if r.status_code == 307 else None
        if state:
            created_keys.add(f"{OAUTH_STATE_PREFIX}{state}")
        return r.status_code, location, state

    async def callback(provider: str, **params):
        return await c.get(f"/auth/{provider}/callback", params=params)

    def google_user(key: str, email: bool = True) -> dict:
        return {"email": f"mobileauth-{key}{EMAIL_DOMAIN}" if email else None, "sub": f"mobileauth-{key}", "name": f"모바일{key}"}

    # ===== 1) 웹 로그인 시작: client 없음 -> 기존과 같은 state =====
    for provider in ("google", "kakao", "naver"):
        s, location, state = await start(provider)
        check(f"웹 시작({provider}): 307 + state", s == 307 and bool(state), (s, location))
        saved = await redis_client.get(f"{OAUTH_STATE_PREFIX}{state}")
        web_callback = getattr(auth_api, f"{provider.upper()}_REDIRECT_URI")
        check(f"웹 시작({provider}): redis 값에 client=web·웹용 callbackUri",
              json.loads(saved) == {"client": "web", "callbackUri": web_callback}, saved)
        ttl = await redis_client.ttl(f"{OAUTH_STATE_PREFIX}{state}")
        check(f"웹 시작({provider}): state 만료 5분", 0 < ttl <= 300, ttl)
        check(f"웹 시작({provider}): 제공자 redirect_uri는 웹용 콜백",
              query_of(location).get("redirect_uri") == web_callback, location)

    # ===== 2) 모바일 로그인 시작 =====
    s, _, _ = await start("google", client="mobile")
    check("모바일 시작: redirect_uri 없음 -> 400", s == 400, s)
    s, _, _ = await start("kakao", client="mobile", redirect_uri="https://evil.example/cb")
    check("모바일 시작: 허용 안 된 redirect_uri -> 400", s == 400, s)
    s, _, _ = await start("naver", client="mobile", redirect_uri=f"x{MOBILE_REDIRECT}")
    check("모바일 시작: 접두사로 '시작'하지 않으면 -> 400", s == 400, s)
    s, _, _ = await start("google", client="desktop")
    check("모바일 시작: 모르는 client -> 400", s == 400, s)

    s, location, state = await start("naver", client="mobile", redirect_uri=MOBILE_REDIRECT)
    check("모바일 시작: 허용된 redirect_uri -> 307", s == 307 and bool(state), (s, location))
    saved = json.loads(await redis_client.get(f"{OAUTH_STATE_PREFIX}{state}"))
    mobile_context = {"client": "mobile", "redirectUri": MOBILE_REDIRECT, "callbackUri": MOBILE_CALLBACK["naver"]}
    check("모바일 시작: redis 값에 client·redirectUri(앱 딥링크)·callbackUri(앱용 콜백)", saved == mobile_context, saved)
    check("모바일 시작: 제공자 redirect_uri는 앱용 콜백 (앱 딥링크 아님)",
          query_of(location).get("redirect_uri") == MOBILE_CALLBACK["naver"], location)

    # ===== 3) state 검증 (서비스 직접) =====
    service = AuthService(RedisRepository(redis_client), None)
    context = await service.validate_oauth_state(state)
    check("state 검증: 저장한 dict 반환", context == mobile_context, context)
    check("state 검증: 검증 후 삭제", not await redis_client.exists(f"{OAUTH_STATE_PREFIX}{state}"))
    context = await service.validate_oauth_state(state)
    check("state 검증: 두 번째 -> None", context is None, context)
    check("state 검증: state 없음 -> None", await service.validate_oauth_state(None) is None)

    legacy_state = "mobileauth-legacy-state"
    created_keys.add(f"{OAUTH_STATE_PREFIX}{legacy_state}")
    await redis_client.set(f"{OAUTH_STATE_PREFIX}{legacy_state}", "1", ex=60)
    context = await service.validate_oauth_state(legacy_state)
    check("state 검증: 배포 전 값 '1' -> 웹으로 처리", context == {"client": "web"}, context)

    r = await callback("google", code="x", state="no-such-state")
    check("콜백: 틀린 state -> 웹 /login?error=login_failed", is_redirect(r, web_login_error("login_failed")),
          (r.status_code, r.headers.get("location")))
    r = await callback("google", code="x")
    check("콜백: state 없음 -> 웹 /login?error=login_failed", is_redirect(r, web_login_error("login_failed")),
          (r.status_code, r.headers.get("location")))
    r = await callback("kakao", error="access_denied")
    check("콜백: state도 code도 없음 -> 웹 /login?error=login_failed", is_redirect(r, web_login_error("login_failed")),
          (r.status_code, r.headers.get("location")))

    # ===== 4-1) 웹 콜백: 기존 동작 그대로 =====
    fake_userinfo = google_user("web")
    _, _, state = await start("google")
    r = await callback("google", code="provider-code", state=state)
    check("웹 콜백: 307 -> FRONTEND_URL", r.status_code == 307 and r.headers.get("location") == auth_api.FRONTEND_URL,
          (r.status_code, r.headers.get("location")))
    set_cookies = r.headers.get_list("set-cookie")
    access_cookie = next((v for v in set_cookies if v.startswith("access_token=")), "")
    refresh_cookie = next((v for v in set_cookies if v.startswith("refresh_token=")), "")
    for name, value, max_age in (("access_token", access_cookie, ACCESS_TOKEN_EXPIRE_SECONDS),
                                 ("refresh_token", refresh_cookie, REFRESH_TOKEN_EXPIRE_SECONDS)):
        lower = value.lower()
        check(f"웹 콜백: {name} 쿠키 httponly·samesite=lax·max-age={max_age}",
              "httponly" in lower and "samesite=lax" in lower and f"max-age={max_age}" in lower
              and (("secure" in lower) == auth_api.COOKIE_SECURE), value)
    web_user_id = await scalar("SELECT id FROM users WHERE social_id = 'mobileauth-web'")
    if web_user_id:
        created_user_ids.add(web_user_id)
    check("웹 콜백: 회원 가입됨", bool(web_user_id), web_user_id)
    check("만료: 상수가 access 30분, refresh 14일",
          ACCESS_TOKEN_EXPIRE_SECONDS == 60 * 30 and REFRESH_TOKEN_EXPIRE_SECONDS == 60 * 60 * 24 * 14)
    web_access = c.cookies.get("access_token") or ""
    web_refresh_token = c.cookies.get("refresh_token") or ""
    check("만료: 웹 access JWT exp 30분", bool(web_access) and near(seconds_left(web_access), ACCESS_TOKEN_EXPIRE_SECONDS))
    check("만료: 웹 refresh JWT exp 14일",
          bool(web_refresh_token) and near(seconds_left(web_refresh_token), REFRESH_TOKEN_EXPIRE_SECONDS))
    web_sessions = await sessions_of(web_user_id)
    ttl = await redis_client.ttl(next(iter(web_sessions), "none"))
    check("만료: redis 세션 TTL 14일", len(web_sessions) == 1 and near(ttl, REFRESH_TOKEN_EXPIRE_SECONDS), ttl)
    check("세션: refresh 원문이 아니라 해시만 저장, client=web",
          [(v.get("hash"), v.get("client")) for v in web_sessions.values()] == [(sha256(web_refresh_token), "web")],
          web_sessions)
    c.cookies.clear()
    r = await callback("google", code="provider-code", state=state)
    check("웹 콜백: 같은 state 재사용 -> /login?error=login_failed", is_redirect(r, web_login_error("login_failed")),
          (r.status_code, r.headers.get("location")))

    _, _, state = await start("kakao")
    r = await callback("kakao", error="access_denied", state=state)
    check("웹 콜백: code 없음(취소) -> /login?error=cancelled", is_redirect(r, web_login_error("cancelled")),
          (r.status_code, r.headers.get("location")))

    fake_userinfo = google_user("web-noemail", email=False)
    _, _, state = await start("google")
    r = await callback("google", code="provider-code", state=state)
    check("웹 콜백: 이메일 없음 -> /login?error=social_info_missing", is_redirect(r, web_login_error("social_info_missing")),
          (r.status_code, r.headers.get("location")))
    check("웹 콜백: 이메일 없으면 회원을 만들지 않음",
          not await scalar("SELECT count(*) FROM users WHERE social_id = 'mobileauth-web-noemail'"))

    # ===== 4-2) 모바일 콜백 =====
    c.cookies.clear()  # 웹 콜백이 구운 쿠키를 httpx가 기억하므로 지운다 (이후는 앱처럼 쿠키 없이)
    fake_userinfo = google_user("mobile")
    _, _, state = await start("google", client="mobile", redirect_uri=MOBILE_REDIRECT)
    r = await callback("google", code="provider-code", state=state)
    location = r.headers.get("location", "")
    code = query_of(location).get("code")
    check("모바일 콜백: 307 -> redirect_uri?code=...",
          r.status_code == 307 and location.startswith(f"{MOBILE_REDIRECT}?code=") and bool(code), (r.status_code, location))
    check("모바일 콜백: 쿠키를 굽지 않음", not r.headers.get_list("set-cookie"), r.headers.get_list("set-cookie"))
    check("모바일 콜백: URL에 토큰 없음", "token" not in location.lower(), location)
    code_key = f"{OAUTH_MOBILE_CODE_PREFIX}{code}"
    created_keys.add(code_key)
    ttl = await redis_client.ttl(code_key)
    check("모바일 콜백: 코드 만료 1분", 0 < ttl <= 60, ttl)
    mobile_user_id = await scalar("SELECT id FROM users WHERE social_id = 'mobileauth-mobile'")
    if mobile_user_id:
        created_user_ids.add(mobile_user_id)
    check("모바일 콜백: 회원 가입됨", bool(mobile_user_id), mobile_user_id)

    _, _, state = await start("kakao", client="mobile", redirect_uri=MOBILE_REDIRECT)
    r = await callback("kakao", error="access_denied", error_description="User denied access", state=state)
    check("모바일 콜백: code 없음(취소) -> redirect_uri?error=cancelled",
          r.status_code == 307 and r.headers.get("location") == f"{MOBILE_REDIRECT}?error=cancelled", r.headers.get("location"))

    fake_userinfo = google_user("mobile-noemail", email=False)
    _, _, state = await start("google", client="mobile", redirect_uri=MOBILE_REDIRECT)
    r = await callback("google", code="provider-code", state=state)
    check("모바일 콜백: 이메일 없음 -> redirect_uri?error=social_info_missing",
          r.status_code == 307 and r.headers.get("location") == f"{MOBILE_REDIRECT}?error=social_info_missing", r.headers.get("location"))

    # 가입한 곳 기록: 웹 콜백 가입 = web, 앱 콜백 가입 = app
    channel = await scalar("SELECT signup_channel FROM users WHERE social_id = 'mobileauth-web'")
    check("웹 콜백 가입: signup_channel = web", channel == "web", channel)
    channel = await scalar("SELECT signup_channel FROM users WHERE social_id = 'mobileauth-mobile'")
    check("모바일 콜백 가입: signup_channel = app", channel == "app", channel)

    # 앱으로 가입한 환자: 웹 로그인 차단 -> FRONTEND_URL/login?error=patient_account, 쿠키 없음
    fake_userinfo = google_user("mobile")
    _, _, state = await start("google")
    r = await callback("google", code="provider-code", state=state)
    expected = web_login_error("patient_account")
    check("웹 콜백: 앱 가입 환자 -> /login?error=patient_account",
          r.status_code == 307 and r.headers.get("location") == expected, r.headers.get("location"))
    check("웹 콜백: 앱 가입 환자는 쿠키를 굽지 않음", not r.headers.get_list("set-cookie"), r.headers.get_list("set-cookie"))

    # 웹으로 가입한 의사 신청자(role=patient): 앱 로그인 차단
    fake_userinfo = google_user("web")
    _, _, state = await start("google", client="mobile", redirect_uri=MOBILE_REDIRECT)
    r = await callback("google", code="provider-code", state=state)
    check("모바일 콜백: 웹 가입(승인 전 신청자) -> redirect_uri?error=doctor_account",
          r.status_code == 307 and r.headers.get("location") == f"{MOBILE_REDIRECT}?error=doctor_account", r.headers.get("location"))

    # 의사 계정: 앱 로그인 차단 -> error=doctor_account, 코드·토큰 발급 없음 (웹 refresh_token 유지)
    # - 가입한 곳이 app이어도 role=doctor면 앱은 막고 웹은 허용한다.
    fake_userinfo = google_user("doctor")
    _, _, state = await start("google", client="mobile", redirect_uri=MOBILE_REDIRECT)
    await callback("google", code="provider-code", state=state)  # 앱으로 가입
    doctor_id = await scalar("SELECT id FROM users WHERE social_id = 'mobileauth-doctor'")
    if doctor_id:
        created_user_ids.add(doctor_id)
    async with AsyncSessionLocal() as db:
        await db.execute(text("UPDATE users SET role = 'doctor' WHERE social_id = 'mobileauth-doctor'"))
        await db.commit()
    _, _, state = await start("google")
    r = await callback("google", code="provider-code", state=state)  # 의사는 웹 로그인 허용
    check("웹 콜백: role=doctor면 가입한 곳이 app이어도 허용 -> FRONTEND_URL",
          r.status_code == 307 and r.headers.get("location") == auth_api.FRONTEND_URL, r.headers.get("location"))
    c.cookies.clear()
    web_refresh = await sessions_of(doctor_id)
    _, _, state = await start("google", client="mobile", redirect_uri=MOBILE_REDIRECT)
    r = await callback("google", code="provider-code", state=state)
    check("모바일 콜백: 의사 계정 -> redirect_uri?error=doctor_account",
          r.status_code == 307 and r.headers.get("location") == f"{MOBILE_REDIRECT}?error=doctor_account", r.headers.get("location"))
    check("모바일 콜백: 의사 계정은 세션을 만들거나 바꾸지 않음",
          bool(web_refresh) and await sessions_of(doctor_id) == web_refresh)

    redirect_with_query = f"{MOBILE_REDIRECT}?from=test"
    _, _, state = await start("naver", client="mobile", redirect_uri=redirect_with_query)
    r = await callback("naver", state=state)
    check("모바일 콜백: redirect_uri에 쿼리가 있으면 &로 이어 붙임",
          r.headers.get("location") == f"{redirect_with_query}&error=cancelled", r.headers.get("location"))

    # ===== 4-3) 제공처 응답 실패 =====
    # 제공처 상태를 바꿔 로그인 -> (응답, 그동안 남은 로그). 끝나면 가짜 제공처를 기본값으로 되돌린다.
    async def provider_fails(provider: str, client: str = "web", **changes):
        fake_provider.update(changes)
        log_handler.messages.clear()
        try:
            params = {"client": "mobile", "redirect_uri": MOBILE_REDIRECT} if client == "mobile" else {}
            _, _, state = await start(provider, **params)
            r = await callback(provider, code="provider-code", state=state)
            return r, " | ".join(log_handler.messages)
        finally:
            fake_provider.clear()
            fake_provider.update(DEFAULT_PROVIDER)

    def failed_location(client: str) -> str:
        return web_login_error("login_failed") if client == "web" else f"{MOBILE_REDIRECT}?error=login_failed"

    def no_secret(log: str) -> bool:
        return all(word not in log for word in ("provider-code", "fake-provider-token", EMAIL_DOMAIN))

    async def user_count(social_id: str) -> int:
        return await scalar(f"SELECT count(*) FROM users WHERE social_id = '{social_id}'")

    for client in ("web", "mobile"):
        fake_userinfo = google_user(f"fail-{client}")
        r, log = await provider_fails("google", client, token_status=400, token_body={"error": "invalid_grant"})
        check(f"제공처({client}): 토큰 400 -> login_failed", is_redirect(r, failed_location(client)), r.headers.get("location"))
        check(f"제공처({client}): 토큰 400 로그 (제공처·단계·상태·오류 코드)",
              "provider=google" in log and "step=token" in log and "status=400" in log and "invalid_grant" in log, log)
        check(f"제공처({client}): 로그에 인가 코드·토큰·이메일 없음", no_secret(log), log)

        r, log = await provider_fails("google", client, userinfo_status=401)
        check(f"제공처({client}): 사용자 정보 401 -> login_failed", is_redirect(r, failed_location(client)), r.headers.get("location"))
        check(f"제공처({client}): 사용자 정보 401 로그", "step=userinfo" in log and "status=401" in log, log)
        check(f"제공처({client}): 사용자 정보 실패 로그에 토큰·이메일 없음", no_secret(log), log)

        r, log = await provider_fails("kakao", client, error=httpx.ConnectTimeout("timed out"))
        check(f"제공처({client}): 네트워크 오류 -> login_failed", is_redirect(r, failed_location(client)), r.headers.get("location"))
        check(f"제공처({client}): 네트워크 오류 로그", "provider=kakao" in log and "ConnectTimeout" in log, log)

        check(f"제공처({client}): 실패하면 회원을 만들지 않음", await user_count(f"mobileauth-fail-{client}") == 0)

    r, log = await provider_fails("naver", token_body={"error": "invalid_request", "error_description": "secret-ish"})
    check("제공처: 네이버 토큰 200 + access_token 없음 -> login_failed",
          is_redirect(r, web_login_error("login_failed")) and "status=200" in log and "secret-ish" not in log, (r.headers.get("location"), log))
    r, log = await provider_fails("google", token_body=None)
    check("제공처: 토큰 응답이 JSON 아님(dict 아님) -> login_failed", is_redirect(r, web_login_error("login_failed")), log)
    r, log = await provider_fails("google", userinfo_not_json=True)
    check("제공처: 사용자 정보가 JSON 아님 -> login_failed",
          is_redirect(r, web_login_error("login_failed")) and "JSON 아님" in log, log)
    check("제공처: 요청 제한 시간 10초", bool(client_timeouts) and set(client_timeouts) == {10}, set(client_timeouts))

    # 사용자 번호 없음: 이메일이 있어도 login_failed, social_id가 "None"인 회원이 생기지 않음
    email = f"mobileauth-noid{EMAIL_DOMAIN}"
    for provider, userinfo in (
        ("google", {"email": email}),
        ("kakao", {"kakao_account": {"email": email}}),
        ("naver", {"resultcode": "00", "response": {"email": email}}),
    ):
        for client in ("web", "mobile"):
            fake_userinfo = userinfo
            r, log = await provider_fails(provider, client)
            check(f"사용자 번호 없음({provider}, {client}) -> login_failed",
                  is_redirect(r, failed_location(client)), r.headers.get("location"))
            check(f"사용자 번호 없음({provider}, {client}): 로그에 이메일 없음", "사용자 번호 없음" in log and no_secret(log), log)
    check("사용자 번호 없음: social_id 'None'·이메일로 만든 회원 없음",
          await scalar(f"SELECT count(*) FROM users WHERE social_id = 'None' OR email = '{email}'") == 0)

    # ===== 4-4) 콜백 주소 웹·앱 분리: 토큰 요청의 redirect_uri =====
    async def login_redirect_uri(provider: str, key: str, client: str = "web") -> tuple:
        global fake_userinfo
        fake_userinfo = google_user(key) if provider == "google" else (
            {"id": f"mobileauth-{key}", "kakao_account": {"email": f"mobileauth-{key}{EMAIL_DOMAIN}"}} if provider == "kakao"
            else {"resultcode": "00", "response": {"id": f"mobileauth-{key}", "email": f"mobileauth-{key}{EMAIL_DOMAIN}"}})
        token_requests.clear()
        r, _ = await provider_fails(provider, client)
        c.cookies.clear()
        return r, (token_requests[-1].get("redirect_uri") if token_requests else None)

    for provider in ("google", "kakao", "naver"):
        web_callback = getattr(auth_api, f"{provider.upper()}_REDIRECT_URI")
        r, uri = await login_redirect_uri(provider, f"cb-web-{provider}")
        check(f"콜백 주소({provider}, 웹): 토큰 요청 redirect_uri = 웹용",
              r.headers.get("location") == auth_api.FRONTEND_URL and uri == web_callback, (r.headers.get("location"), uri))
        r, uri = await login_redirect_uri(provider, f"cb-mobile-{provider}", "mobile")
        check(f"콜백 주소({provider}, 모바일): 토큰 요청 redirect_uri = 앱용",
              r.headers.get("location", "").startswith(f"{MOBILE_REDIRECT}?code=") and uri == MOBILE_CALLBACK[provider],
              (r.headers.get("location"), uri))
        created_keys.add(f"{OAUTH_MOBILE_CODE_PREFIX}{query_of(r.headers.get('location', '')).get('code')}")

    # 앱용 값이 비어 있으면 모바일도 웹용 값
    auth_api.KAKAO_MOBILE_REDIRECT_URI = ""
    try:
        s, location, state = await start("kakao", client="mobile", redirect_uri=MOBILE_REDIRECT)
        check("앱용 값 없음: 제공자 redirect_uri = 웹용", query_of(location).get("redirect_uri") == auth_api.KAKAO_REDIRECT_URI, location)
        saved = json.loads(await redis_client.get(f"{OAUTH_STATE_PREFIX}{state}"))
        check("앱용 값 없음: state callbackUri = 웹용", saved.get("callbackUri") == auth_api.KAKAO_REDIRECT_URI, saved)
        r, uri = await login_redirect_uri("kakao", "cb-nomobile", "mobile")
        check("앱용 값 없음: 모바일 토큰 요청 redirect_uri = 웹용, 로그인 성공",
              uri == auth_api.KAKAO_REDIRECT_URI and r.headers.get("location", "").startswith(f"{MOBILE_REDIRECT}?code="),
              (r.headers.get("location"), uri))
        created_keys.add(f"{OAUTH_MOBILE_CODE_PREFIX}{query_of(r.headers.get('location', '')).get('code')}")
    finally:
        auth_api.KAKAO_MOBILE_REDIRECT_URI = MOBILE_CALLBACK["kakao"]

    # callbackUri가 없는 옛 state도 웹용 값으로 성공
    for i, old_value in enumerate(('{"client": "web"}', "1")):
        old_state = f"mobileauth-old-state-{i}"
        created_keys.add(f"{OAUTH_STATE_PREFIX}{old_state}")
        await redis_client.set(f"{OAUTH_STATE_PREFIX}{old_state}", old_value, ex=60)
        fake_userinfo = google_user(f"cb-old-{i}")
        token_requests.clear()
        r = await callback("google", code="provider-code", state=old_state)
        c.cookies.clear()
        uri = token_requests[-1].get("redirect_uri") if token_requests else None
        check(f"옛 state {old_value}: 웹용 redirect_uri로 성공",
              r.headers.get("location") == auth_api.FRONTEND_URL and uri == auth_api.GOOGLE_REDIRECT_URI,
              (r.headers.get("location"), uri))

    for key in [f"cb-{k}-{p}" for k in ("web", "mobile") for p in ("google", "kakao", "naver")] + ["cb-nomobile", "cb-old-0", "cb-old-1"]:
        user_id = await scalar(f"SELECT id FROM users WHERE social_id = 'mobileauth-{key}'")
        if user_id:
            created_user_ids.add(user_id)

    # 카카오·네이버 성공: 사용자 번호를 문자열로 저장 (값 꺼내기가 제공처 응답 모양과 맞는지)
    c.cookies.clear()
    fake_userinfo = {"id": "mobileauth-kakao", "kakao_account": {"email": f"mobileauth-kakao{EMAIL_DOMAIN}", "profile": {"nickname": "카카오"}}}
    r, _ = await provider_fails("kakao")
    check("카카오 웹 성공: FRONTEND_URL", r.status_code == 307 and r.headers.get("location") == auth_api.FRONTEND_URL, r.headers.get("location"))
    fake_userinfo = {"resultcode": "00", "response": {"id": "mobileauth-naver", "email": f"mobileauth-naver{EMAIL_DOMAIN}", "nickname": "네이버"}}
    r, _ = await provider_fails("naver", "mobile")
    check("네이버 모바일 성공: redirect_uri?code=...", r.headers.get("location", "").startswith(f"{MOBILE_REDIRECT}?code="), r.headers.get("location"))
    created_keys.add(f"{OAUTH_MOBILE_CODE_PREFIX}{query_of(r.headers.get('location', '')).get('code')}")
    for social_id in ("mobileauth-kakao", "mobileauth-naver"):
        user_id = await scalar(f"SELECT id FROM users WHERE social_id = '{social_id}'")
        if user_id:
            created_user_ids.add(user_id)
        check(f"{social_id}: 회원 가입됨", bool(user_id), user_id)
    c.cookies.clear()

    # ===== 5) 코드 -> 토큰 교환 (1회용) =====
    r = await c.post("/auth/mobile/token", json={"code": code})
    data = r.json().get("data") or {}
    access_token, refresh_token = data.get("accessToken"), data.get("refreshToken")
    check("코드 교환: 200 + accessToken·refreshToken (camelCase)",
          r.status_code == 200 and bool(access_token) and bool(refresh_token), r.text)
    check("코드 교환: 쿠키를 굽지 않음", not r.headers.get_list("set-cookie"), r.headers.get_list("set-cookie"))
    check("코드 교환: 교환 후 redis 키 삭제", not await redis_client.exists(code_key))
    mobile_sessions = await sessions_of(mobile_user_id)
    check("코드 교환: refresh_token 해시가 redis 세션(client=mobile)에 저장됨",
          [(v.get("hash"), v.get("client")) for v in mobile_sessions.values()] == [(sha256(refresh_token), "mobile")],
          mobile_sessions)
    r = await c.post("/auth/mobile/token", json={"code": code})
    check("코드 교환: 같은 코드 두 번째 -> 401",
          r.status_code == 401 and r.json().get("detail") == "exchange_mobile_login_code 유효하지 않은 코드", r.text)
    r = await c.post("/auth/mobile/token", json={"code": "no-such-code"})
    check("코드 교환: 없는 코드 -> 401", r.status_code == 401, r.status_code)
    r = await c.post("/auth/mobile/token", json={})
    check("코드 교환: code 누락 -> 422", r.status_code == 422, r.status_code)

    # ===== 6) Bearer 헤더 인증 =====
    c.cookies.clear()
    bearer = {"Authorization": f"Bearer {access_token}"}
    r = await c.get("/consents/me", headers=bearer)
    check("Bearer: get_current_user -> 200", r.status_code == 200, (r.status_code, r.text))
    r = await c.get("/consents/me")
    check("Bearer: 토큰 없음 -> 401", r.status_code == 401, r.status_code)
    r = await c.get("/consents/me", headers={"Authorization": f"Token {access_token}"})
    check("Bearer: 'Bearer '로 시작하지 않음 -> 401", r.status_code == 401, r.status_code)
    r = await c.get("/consents/me", headers={"Authorization": "Bearer not-a-jwt"})
    check("Bearer: 위조 토큰 -> 401", r.status_code == 401, r.status_code)
    r = await c.get("/consents/me", cookies={"access_token": access_token}, headers={"Authorization": "Bearer not-a-jwt"})
    check("Bearer: 쿠키가 있으면 쿠키 우선 -> 200", r.status_code == 200, r.status_code)

    check("헬퍼: 쿠키 우선", get_access_token_from_request(
        make_request(cookies={"access_token": "c"}, headers={"Authorization": "Bearer h"})) == "c")
    check("헬퍼: 쿠키 없으면 Bearer 값", get_access_token_from_request(
        make_request(headers={"Authorization": "Bearer h"})) == "h")
    check("헬퍼: 둘 다 없으면 None", get_access_token_from_request(make_request()) is None)

    optional = await get_optional_user(make_request(headers=bearer), service)
    check("Bearer: get_optional_user -> 회원", optional is not None and optional.id == mobile_user_id, optional)
    optional = await get_optional_user(make_request(), service)
    check("Bearer: get_optional_user 토큰 없음 -> None", optional is None, optional)

    # ===== 7) refresh =====
    r = await c.post("/auth/refresh", json={"refreshToken": refresh_token})
    data = r.json().get("data") or {}
    check("refresh(body): 200 + data.accessToken", r.status_code == 200 and bool(data.get("accessToken")), r.text)
    check("만료: 재발급 access JWT exp 30분",
          bool(data.get("accessToken")) and near(seconds_left(data["accessToken"]), ACCESS_TOKEN_EXPIRE_SECONDS))
    refresh_cookie = next((v for v in r.headers.get_list("set-cookie") if v.startswith("access_token=")), "")
    check("만료: 재발급 access 쿠키 max-age 30분",
          f"max-age={ACCESS_TOKEN_EXPIRE_SECONDS}" in refresh_cookie.lower(), refresh_cookie)
    check("refresh(body): 쿠키 굽기는 그대로", any(v.startswith("access_token=") for v in r.headers.get_list("set-cookie")))
    check("refresh(body): 모바일 회전 꺼짐(기본) -> data.refreshToken은 보낸 값 그대로",
          data.get("refreshToken") == refresh_token, data.get("refreshToken"))
    c.cookies.clear()  # 재발급 응답이 구운 access_token 쿠키
    r = await c.post("/auth/refresh")
    check("refresh: 쿠키·body 없음 -> 401", r.status_code == 401, r.status_code)
    r = await c.post("/auth/refresh", json={"refreshToken": "not-a-jwt"})
    check("refresh(body): 위조 토큰 -> 401", r.status_code == 401, r.status_code)
    r = await c.post("/auth/refresh", json={})
    check("refresh(body): refreshToken 없음 -> 401", r.status_code == 401, r.status_code)
    r = await c.post("/auth/refresh", cookies={"refresh_token": "not-a-jwt"})
    deleted = [v.lower() for v in r.headers.get_list("set-cookie")]
    check("refresh(쿠키): 거부된 토큰 -> 401 + access·refresh 쿠키 삭제",
          r.status_code == 401 and r.json().get("detail", "").startswith("refresh")
          and all(any(v.startswith(f"{name}=") and "max-age=0" in v for v in deleted) for name in ("access_token", "refresh_token")),
          (r.status_code, deleted))
    c.cookies.clear()
    r = await c.post("/auth/refresh", cookies={"refresh_token": refresh_token})
    check("refresh(쿠키): body 없이 200 (웹 방식 그대로)", r.status_code == 200, r.status_code)
    c.cookies.clear()
    r = await c.post("/auth/refresh", cookies={"refresh_token": refresh_token}, json={"refreshToken": "not-a-jwt"})
    check("refresh: 쿠키가 있으면 쿠키 우선 -> 200", r.status_code == 200, r.status_code)
    c.cookies.clear()

    # ===== 6-2) Bearer 로그아웃 =====
    created_keys.add(f"{TOKEN_BLACKLIST_PREFIX}{access_token}")
    r = await c.post("/auth/logout", headers=bearer)
    check("Bearer 로그아웃: 200", r.status_code == 200, r.text)
    ttl = await redis_client.ttl(f"{TOKEN_BLACKLIST_PREFIX}{access_token}")
    check("만료: 블랙리스트 TTL = access 30분", near(ttl, ACCESS_TOKEN_EXPIRE_SECONDS), ttl)
    check("Bearer 로그아웃: 그 세션 삭제", not await sessions_of(mobile_user_id))
    r = await c.get("/consents/me", headers=bearer)
    check("Bearer 로그아웃: 같은 토큰 -> 401 (블랙리스트)", r.status_code == 401, r.status_code)
    r = await c.post("/auth/refresh", json={"refreshToken": refresh_token})
    check("Bearer 로그아웃: refresh도 401", r.status_code == 401, r.status_code)

    # ===== 11) PKCE =====
    c.cookies.clear()
    check("PKCE: RFC 7636 부록 B 값", pkce_challenge(PKCE_VERIFIER) == PKCE_CHALLENGE)
    fake_userinfo = google_user("pkce")
    pkce = {"client": "mobile", "redirect_uri": MOBILE_REDIRECT,
            "code_challenge": PKCE_CHALLENGE, "code_challenge_method": "S256"}

    # PKCE로 로그인 -> 1회용 코드
    async def pkce_login(**params) -> str | None:
        _, _, state = await start("google", **params)
        r = await callback("google", code="provider-code", state=state)
        code = query_of(r.headers.get("location", "")).get("code")
        if code:
            created_keys.add(f"{OAUTH_MOBILE_CODE_PREFIX}{code}")
        return code

    s, _, state = await start("google", **pkce)
    saved = json.loads(await redis_client.get(f"{OAUTH_STATE_PREFIX}{state}"))
    check("PKCE 시작: state에 codeChallenge 저장", s == 307 and saved.get("codeChallenge") == PKCE_CHALLENGE, saved)
    r = await callback("google", code="provider-code", state=state)
    code = query_of(r.headers.get("location", "")).get("code")
    created_keys.add(f"{OAUTH_MOBILE_CODE_PREFIX}{code}")
    saved = json.loads(await redis_client.get(f"{OAUTH_MOBILE_CODE_PREFIX}{code}") or "{}")
    check("PKCE 콜백: 코드 값 = {tokens, codeChallenge}",
          set(saved) == {"tokens", "codeChallenge"} and saved["codeChallenge"] == PKCE_CHALLENGE
          and bool(saved["tokens"].get("access_token")), list(saved))
    pkce_user_id = await scalar("SELECT id FROM users WHERE social_id = 'mobileauth-pkce'")
    if pkce_user_id:
        created_user_ids.add(pkce_user_id)

    log_handler.messages.clear()
    r = await c.post("/auth/mobile/token", json={"code": code, "codeVerifier": PKCE_VERIFIER})
    data = r.json().get("data") or {}
    check("PKCE 교환: 올바른 verifier -> 200 + 토큰",
          r.status_code == 200 and bool(data.get("accessToken")) and bool(data.get("refreshToken")), r.text)

    code = await pkce_login(**pkce)
    wrong = "x" * 43
    r = await c.post("/auth/mobile/token", json={"code": code, "codeVerifier": wrong})
    check("PKCE 교환: 틀린 verifier -> 401 (같은 문구)",
          r.status_code == 401 and r.json().get("detail") == "exchange_mobile_login_code 유효하지 않은 코드", r.text)
    check("PKCE 교환: 틀린 verifier여도 코드 삭제", not await redis_client.exists(f"{OAUTH_MOBILE_CODE_PREFIX}{code}"))
    r = await c.post("/auth/mobile/token", json={"code": code, "codeVerifier": PKCE_VERIFIER})
    check("PKCE 교환: 그 뒤 맞는 verifier -> 401 (코드가 이미 사라짐)", r.status_code == 401, r.status_code)

    code = await pkce_login(**pkce)
    r = await c.post("/auth/mobile/token", json={"code": code})
    check("PKCE 교환: challenge 있는데 verifier 없음 -> 401", r.status_code == 401, r.status_code)

    code = await pkce_login(**pkce)
    r = await c.post("/auth/mobile/token", json={"code": code, "codeVerifier": "short"})
    check("PKCE 교환: verifier 형식 틀림(43자 미만) -> 401 (422 아님)", r.status_code == 401, r.status_code)
    for verifier in ("a" * 129, "a" * 42 + "!"):
        code = await pkce_login(**pkce)
        r = await c.post("/auth/mobile/token", json={"code": code, "codeVerifier": verifier})
        check(f"PKCE 교환: verifier 형식 틀림({len(verifier)}자) -> 401", r.status_code == 401, r.status_code)

    app_env.IS_PRODUCTION = True
    try:
        code = await pkce_login(**pkce)
        r = await c.post("/auth/mobile/token", json={"code": code})
        check("PKCE 교환(운영): challenge 있는데 verifier 없음 -> 401", r.status_code == 401, r.status_code)
    finally:
        app_env.IS_PRODUCTION = False
    c.cookies.clear()

    log = " | ".join(log_handler.messages)
    check("PKCE: 로그에 코드·verifier·challenge 값 없음",
          all(v not in log for v in (PKCE_VERIFIER, PKCE_CHALLENGE, wrong)), log)

    for label, params in (
        ("method=plain", {**pkce, "code_challenge_method": "plain"}),
        ("method 없음", {k: v for k, v in pkce.items() if k != "code_challenge_method"}),
        ("challenge 42자", {**pkce, "code_challenge": PKCE_CHALLENGE[:-1]}),
        ("challenge에 허용 안 된 문자", {**pkce, "code_challenge": PKCE_CHALLENGE[:-1] + "="}),
    ):
        s, _, _ = await start("google", **params)
        check(f"PKCE 시작: {label} -> 400", s == 400, s)

    # challenge 없이 시작: 개발은 경고 로그 + 통과 (옛 앱), 운영은 400
    service_logs = ListHandler()
    auth_service_module.logger.addHandler(service_logs)
    try:
        code = await pkce_login(client="mobile", redirect_uri=MOBILE_REDIRECT)
        check("PKCE 없음(개발): 시작·콜백 통과 + 경고 로그",
              bool(code) and any("PKCE 없음" in m for m in service_logs.messages), service_logs.messages)
        r = await c.post("/auth/mobile/token", json={"code": code})
        check("PKCE 없음(개발): verifier 없이 교환 200", r.status_code == 200, r.text)
        c.cookies.clear()

        app_env.IS_PRODUCTION = True
        try:
            s, _, _ = await start("google", client="mobile", redirect_uri=MOBILE_REDIRECT)
            check("PKCE 없음(운영): 시작 400", s == 400, s)
            s, _, _ = await start("google", **pkce)
            check("PKCE 있음(운영): 시작 307", s == 307, s)
            s, _, _ = await start("google")
            check("웹(운영): challenge 없어도 시작 307", s == 307, s)
        finally:
            app_env.IS_PRODUCTION = False
    finally:
        auth_service_module.logger.removeHandler(service_logs)

    # 웹: challenge를 보내도 받지 않고 저장하지 않음, 로그인은 그대로
    s, _, state = await start("google", code_challenge=PKCE_CHALLENGE, code_challenge_method="S256")
    saved = json.loads(await redis_client.get(f"{OAUTH_STATE_PREFIX}{state}"))
    check("PKCE 웹: state에 codeChallenge 없음", s == 307 and "codeChallenge" not in saved, saved)
    s, _, state = await start("google", code_challenge="bad", code_challenge_method="plain")
    check("PKCE 웹: 잘못된 challenge도 무시 -> 307", s == 307, s)

    # ===== 12) 레이트 리밋 초과 =====
    c.cookies.clear()
    original_is_limited = rate_limit_dependency.is_limited

    # 이름이 names에 있는 레이트 리밋만 초과로 만든다
    def force_limit(*names: str) -> None:
        async def fake(redis_repo, name, *args, **kwargs) -> bool:
            return name in names
        rate_limit_dependency.is_limited = fake

    async def state_keys() -> set[str]:
        return {k async for k in redis_client.scan_iter(f"{OAUTH_STATE_PREFIX}*")}

    try:
        force_limit("auth_start")
        before = await state_keys()
        for label, params, expected in (
            ("웹", {}, web_login_error("rate_limited")),
            ("모바일 허용된 redirect_uri", {"client": "mobile", "redirect_uri": MOBILE_REDIRECT, **pkce},
             f"{MOBILE_REDIRECT}?error=rate_limited"),
            ("모바일 허용 안 된 redirect_uri", {"client": "mobile", "redirect_uri": "https://evil.example/cb"},
             web_login_error("rate_limited")),
            ("모바일 redirect_uri 없음", {"client": "mobile"}, web_login_error("rate_limited")),
        ):
            r = await c.get("/auth/kakao", params=params)
            check(f"시작 레이트 리밋({label}) -> {expected}", is_redirect(r, expected),
                  (r.status_code, r.headers.get("location")))
        check("시작 레이트 리밋: state를 만들지 않음", await state_keys() == before)

        # 콜백: 모바일 state는 남기고 딥링크로
        rate_limit_dependency.is_limited = original_is_limited
        fake_userinfo = google_user("ratelimit")
        _, _, state = await start("google", **pkce)
        force_limit("auth_callback")
        r = await callback("google", code="provider-code", state=state)
        check("콜백 레이트 리밋(모바일 state) -> redirect_uri?error=rate_limited",
              is_redirect(r, f"{MOBILE_REDIRECT}?error=rate_limited"), (r.status_code, r.headers.get("location")))
        check("콜백 레이트 리밋: state를 지우지 않음", await redis_client.exists(f"{OAUTH_STATE_PREFIX}{state}") == 1)
        check("콜백 레이트 리밋: 회원을 만들지 않음",
              not await scalar("SELECT count(*) FROM users WHERE social_id = 'mobileauth-ratelimit'"))

        rate_limit_dependency.is_limited = original_is_limited
        r = await callback("google", code="provider-code", state=state)
        code = query_of(r.headers.get("location", "")).get("code")
        if code:
            created_keys.add(f"{OAUTH_MOBILE_CODE_PREFIX}{code}")
        check("콜백 레이트 리밋이 풀린 뒤: 같은 state로 로그인 이어짐 -> redirect_uri?code=...", bool(code), r.headers.get("location"))
        check("콜백 레이트 리밋이 풀린 뒤: state는 한 번 쓰고 삭제", not await redis_client.exists(f"{OAUTH_STATE_PREFIX}{state}"))
        user_id = await scalar("SELECT id FROM users WHERE social_id = 'mobileauth-ratelimit'")
        if user_id:
            created_user_ids.add(user_id)

        force_limit("auth_callback")
        for label, params in (("state 없음", {"code": "x"}), ("모르는 state", {"code": "x", "state": "no-such-state"})):
            r = await callback("naver", **params)
            check(f"콜백 레이트 리밋({label}) -> 웹 /login?error=rate_limited",
                  is_redirect(r, web_login_error("rate_limited")), (r.status_code, r.headers.get("location")))
        _, _, web_state = await start("google")
        r = await callback("google", code="x", state=web_state)
        check("콜백 레이트 리밋(웹 state) -> 웹 /login?error=rate_limited",
              is_redirect(r, web_login_error("rate_limited")), (r.status_code, r.headers.get("location")))

        # 앱·웹 코드가 직접 부르는 API는 그대로 JSON 429
        force_limit("auth_mobile_token", "auth_refresh")
        for path, body in (("/auth/mobile/token", {"code": "x", "codeVerifier": PKCE_VERIFIER}),
                           ("/auth/refresh", {"refreshToken": "x"})):
            r = await c.post(path, json=body)
            check(f"{path} 레이트 리밋 -> JSON 429 + Retry-After",
                  r.status_code == 429 and r.json().get("detail") == RATE_LIMITED_DETAIL
                  and int(r.headers.get("retry-after", "0")) >= 1, (r.status_code, r.text, r.headers.get("retry-after")))
    finally:
        rate_limit_dependency.is_limited = original_is_limited
        c.cookies.clear()


async def main() -> int:
    original_httpx = auth_api.httpx
    original_prefixes = auth_service_module.MOBILE_REDIRECT_URI_PREFIXES
    original_mobile_callbacks = {p: getattr(auth_api, f"{p.upper()}_MOBILE_REDIRECT_URI") for p in MOBILE_CALLBACK}
    for p, uri in MOBILE_CALLBACK.items():
        setattr(auth_api, f"{p.upper()}_MOBILE_REDIRECT_URI", uri)
    auth_api.httpx = FakeHttpx
    auth_api.logger.addHandler(log_handler)
    auth_service_module.MOBILE_REDIRECT_URI_PREFIXES = [TEST_PREFIX]

    async with app.router.lifespan_context(app):
        await delete_test_users()  # 이전 실행에서 남은 테스트 회원
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                await run(client)
        except Exception as e:  # 테스트 코드 자체가 깨져도 정리는 한다
            import traceback
            traceback.print_exc()
            check("테스트 실행 중 예외", False, repr(e))
        finally:
            auth_api.httpx = original_httpx
            auth_api.logger.removeHandler(log_handler)
            auth_service_module.MOBILE_REDIRECT_URI_PREFIXES = original_prefixes
            for p, uri in original_mobile_callbacks.items():
                setattr(auth_api, f"{p.upper()}_MOBILE_REDIRECT_URI", uri)
            await delete_test_users()
            if created_keys:
                await redis_client.delete(*created_keys)
            for user_id in created_user_ids:
                await AuthService(RedisRepository(redis_client), None).revoke_all_sessions(user_id)
            left = await scalar("SELECT count(*) FROM users WHERE social_id LIKE 'mobileauth-%'")
            print(f"\n정리: 테스트 회원·redis 키 {len(created_keys)}개 삭제, 남은 테스트 회원 {left}명")

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
