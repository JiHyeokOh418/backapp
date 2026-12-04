"""
로그인 세션 테스트 (실제 DB·Redis 사용): 관리자 웹 로그인, 세션별 refresh, 회전·재사용 감지, 관리자 세션·스크립트

실행 (backapp/src 에서):
    python ../tests/auth_session_api_test.py

- 제공처(구글)는 mobile_auth_api_test의 가짜 httpx 클라이언트를 그대로 쓴다. (그 뒤 회원 조회/가입은 실제 DB)
- 테스트 회원: social_id 'sessiontest-%'. 끝나면 회원·세션 키를 지운다. 실패한 케이스가 있으면 종료 코드 1.
- 확인 항목 (번호는 작업 프롬프트의 테스트 번호)
  1) 앱 가입 + admins -> 웹 로그인 성공, 앱 로그인도 성공      2) 앱 가입 + 관리자 아님 -> 웹 patient_account
  3) 웹 두 곳 로그인 -> 두 세션 모두 재발급                     4) 한 세션 로그아웃 -> 다른 세션은 재발급
  5) 탈퇴 -> 모든 세션 401                                       6) 재발급 -> access·refresh 새 값 (웹 쿠키 2개, 모바일 data.refreshToken)
  7) 교체된 옛 refresh를 유예 안에 -> 같은 묶음                 8) 유예 뒤 -> 401 + 최신 refresh도 401
  9) access로 재발급 401 / refresh로 API 401                    10) patient -> doctor 뒤 재발급 -> role doctor
  11) 세션 id 없는 옛 형식 refresh -> 401                        12) 관리자 웹 세션 TTL = 관리자 값, 일반은 14일
  13) 관리자 스크립트 add/remove/list, 없는 회원·탈퇴 회원
"""
import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from jose import jwt  # noqa: E402
from sqlalchemy import text  # noqa: E402
import mobile_auth_api_test as m  # noqa: E402  (가짜 제공처, 헬퍼)
from doctor_api_test import app, AsyncSessionLocal, results, check, scalar  # noqa: E402
from app.infrastructure.redis import redis_client  # noqa: E402
from app.api import auth_api  # noqa: E402
from app.service import auth_service as auth_service_module  # noqa: E402
from app.service.auth_service import (  # noqa: E402
    AuthService, OAUTH_STATE_PREFIX, OAUTH_MOBILE_CODE_PREFIX, ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS
)
from app.repository.redis_repository import RedisRepository  # noqa: E402
from app.util import jwt_token_util  # noqa: E402
from app.util.jwt_token_util import REFRESH_TOKEN_EXPIRE_SECONDS  # noqa: E402
import manage_admin  # noqa: E402

PREFIX = "sessiontest-"
EMAIL_DOMAIN = m.EMAIL_DOMAIN
created_keys: set[str] = set()
log_handler = m.ListHandler()


def payload(token: str) -> dict:
    return jwt.get_unverified_claims(token)


def set_cookie_of(r, name: str) -> str:
    return next((v.lower() for v in r.headers.get_list("set-cookie") if v.startswith(f"{name}=")), "")


async def user_id_of(key: str) -> int | None:
    return await scalar(f"SELECT id FROM users WHERE social_id = '{PREFIX}{key}'")


# 테스트 회원 조건: 탈퇴하면 social_id가 'withdrawn_{id}'로 바뀌므로 이메일로도 찾는다.
TEST_USERS_SQL = f"social_id LIKE '{PREFIX}%' OR email LIKE '{PREFIX}%{EMAIL_DOMAIN}'"


async def delete_test_users() -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(text(f"DELETE FROM users WHERE {TEST_USERS_SQL}"))
        await db.commit()


async def run(c: httpx.AsyncClient) -> None:
    def use_user(key: str) -> None:
        m.fake_userinfo = {"email": f"{PREFIX}{key}{EMAIL_DOMAIN}", "sub": f"{PREFIX}{key}", "name": f"세션{key}"}

    # 구글 로그인 (웹/모바일) -> 응답. 쿠키 통은 비워 둔다.
    async def login(key: str, client: str = "web"):
        use_user(key)
        params = {"client": "mobile", "redirect_uri": m.MOBILE_REDIRECT} if client == "mobile" else {}
        r = await c.get("/auth/google", params=params)
        state = m.query_of(r.headers.get("location", "")).get("state")
        created_keys.add(f"{OAUTH_STATE_PREFIX}{state}")
        r = await c.get("/auth/google/callback", params={"code": "provider-code", "state": state})
        c.cookies.clear()
        return r

    # 웹 로그인 -> (access, refresh)
    async def web_login(key: str):
        r = await login(key)
        return r.cookies.get("access_token"), r.cookies.get("refresh_token")

    # 모바일 로그인 + 코드 교환 -> (access, refresh)
    async def mobile_login(key: str):
        r = await login(key, "mobile")
        code = m.query_of(r.headers.get("location", "")).get("code")
        created_keys.add(f"{OAUTH_MOBILE_CODE_PREFIX}{code}")
        data = (await c.post("/auth/mobile/token", json={"code": code})).json().get("data") or {}
        return data.get("accessToken"), data.get("refreshToken")

    async def web_refresh(refresh_token: str):
        r = await c.post("/auth/refresh", cookies={"refresh_token": refresh_token})
        c.cookies.clear()
        return r

    async def make_admin(user_id: int) -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(text("INSERT INTO admins (user_id, created_at) VALUES (:u, now())"), {"u": user_id})
            await db.commit()

    # ===== 1) 앱 가입 + 관리자 -> 웹·앱 모두 로그인 =====
    await mobile_login("admin")  # 앱으로 가입
    admin_id = await user_id_of("admin")
    await make_admin(admin_id)
    r = await login("admin")
    check("1) 앱 가입 관리자: 웹 로그인 성공 -> FRONTEND_URL + 쿠키",
          r.headers.get("location") == auth_api.FRONTEND_URL and bool(r.cookies.get("refresh_token")),
          r.headers.get("location"))
    admin_refresh = r.cookies.get("refresh_token")
    access, refresh = await mobile_login("admin")
    check("1) 앱 가입 관리자: 앱 로그인도 성공", bool(access and refresh))
    admin_mobile_refresh = refresh

    # ===== 12) 관리자 웹 세션 TTL, 로그 =====
    sessions = await m.sessions_of(admin_id)
    web_key = next((k for k, v in sessions.items() if v.get("client") == "web"), "none")
    ttl = await redis_client.ttl(web_key)
    check("12) 관리자 웹 세션: redis TTL = 관리자 값(8시간)", m.near(ttl, ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS), ttl)
    check("12) 관리자 웹 세션: refresh JWT exp = 관리자 값",
          m.near(m.seconds_left(admin_refresh), ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS))
    check("12) 관리자 웹 세션: 쿠키 max-age = 관리자 값",
          f"max-age={ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS}" in set_cookie_of(r, "refresh_token"), set_cookie_of(r, "refresh_token"))
    mobile_key = next((k for k, v in sessions.items() if v.get("client") == "mobile"), "none")
    check("12) 관리자의 앱 세션은 14일", m.near(await redis_client.ttl(mobile_key), REFRESH_TOKEN_EXPIRE_SECONDS))
    admin_logs = [msg for msg in log_handler.messages if msg.startswith("관리자 웹 로그인")]
    check("12) 관리자 웹 로그인 로그 1건: 회원 id·제공처, 이메일 없음",
          admin_logs == [f"관리자 웹 로그인: user_id={admin_id} provider=google"], admin_logs)
    r = await web_refresh(admin_refresh)
    check("12) 관리자 재발급: 쿠키 max-age가 남은 시간(8시간 이내)",
          r.status_code == 200 and "max-age=" in set_cookie_of(r, "refresh_token")
          and int(set_cookie_of(r, "refresh_token").split("max-age=")[1].split(";")[0]) <= ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS,
          set_cookie_of(r, "refresh_token"))

    # ===== 2) 앱 가입 + 관리자 아님 -> 웹 patient_account =====
    await mobile_login("patient")
    r = await login("patient")
    check("2) 앱 가입 환자: 웹 로그인 -> patient_account",
          m.is_redirect(r, m.web_login_error("patient_account")), r.headers.get("location"))

    # ===== 3) 웹 두 곳 로그인 -> 두 세션 =====
    access_a, refresh_a = await web_login("web")
    access_b, refresh_b = await web_login("web")
    web_id = await user_id_of("web")
    check("3) 같은 회원 웹 두 곳: 세션 2개", len(await m.sessions_of(web_id)) == 2)
    check("12) 일반 회원 웹 세션 TTL 14일",
          all([m.near(await redis_client.ttl(k), REFRESH_TOKEN_EXPIRE_SECONDS) for k in await m.sessions_of(web_id)]))
    r_a = await web_refresh(refresh_a)
    r_b = await web_refresh(refresh_b)
    check("3) 두 세션 모두 재발급 200", r_a.status_code == 200 and r_b.status_code == 200, (r_a.status_code, r_b.status_code))
    access_a, refresh_a = r_a.cookies.get("access_token"), r_a.cookies.get("refresh_token")
    refresh_b = r_b.cookies.get("refresh_token")

    # ===== 4) 한 세션 로그아웃 -> 다른 세션은 그대로 =====
    r = await c.post("/auth/logout", headers={"Authorization": f"Bearer {access_a}"})
    check("4) 세션 A 로그아웃 200", r.status_code == 200, r.text)
    r = await web_refresh(refresh_a)
    check("4) 로그아웃한 세션 A 재발급 401", r.status_code == 401, r.status_code)
    r = await web_refresh(refresh_b)
    check("4) 다른 세션 B 재발급 200", r.status_code == 200, r.status_code)
    old_b, refresh_b = refresh_b, r.cookies.get("refresh_token")
    new_access_b = r.cookies.get("access_token")
    data_b = r.json()["data"]

    # ===== 6) 회전: access·refresh 모두 새 값 =====
    check("6) 웹 재발급: access·refresh 쿠키 2개", bool(set_cookie_of(r, "access_token") and set_cookie_of(r, "refresh_token")))
    check("6) 웹 재발급: refresh가 새 값, 세션 id는 같음",
          refresh_b != old_b and payload(refresh_b)["sid"] == payload(old_b)["sid"])
    check("6) 재발급 refresh 만료는 처음 로그인 기준 그대로 (절대 만료)",
          payload(refresh_b)["exp"] == payload(old_b)["exp"], (payload(refresh_b)["exp"], payload(old_b)["exp"]))
    check("6) 응답 data에 accessToken·refreshToken", data_b.get("refreshToken") == refresh_b and data_b.get("accessToken") == new_access_b)

    auth_service_module.REFRESH_ROTATION_MOBILE = True
    try:
        _, mobile_refresh = await mobile_login("mobile")
        r = await c.post("/auth/refresh", json={"refreshToken": mobile_refresh})
        data = r.json().get("data") or {}
        check("6) 모바일 재발급(회전 켬): data.refreshToken이 새 값",
              r.status_code == 200 and data.get("refreshToken") and data["refreshToken"] != mobile_refresh, r.text)
        c.cookies.clear()
        r = await c.post("/auth/refresh", json={"refreshToken": data.get("refreshToken")})
        check("6) 모바일: 새 refreshToken으로 다시 재발급 200", r.status_code == 200, r.status_code)
        c.cookies.clear()
    finally:
        auth_service_module.REFRESH_ROTATION_MOBILE = False
    r = await c.post("/auth/refresh", json={"refreshToken": admin_mobile_refresh})
    check("6) 모바일(회전 끔, 기본): refreshToken 그대로",
          r.status_code == 200 and r.json()["data"]["refreshToken"] == admin_mobile_refresh, r.text)
    c.cookies.clear()

    # ===== 7) 유예 안에 옛 refresh -> 같은 묶음 =====
    r = await web_refresh(old_b)
    check("7) 교체된 옛 refresh를 유예 안에: 200 + 같은 토큰 묶음",
          r.status_code == 200 and r.cookies.get("refresh_token") == refresh_b
          and r.json()["data"]["accessToken"] == new_access_b, r.status_code)
    r = await web_refresh(refresh_b)
    check("7) 그 뒤 최신 refresh로 재발급 200", r.status_code == 200, r.status_code)
    old_b, refresh_b = refresh_b, r.cookies.get("refresh_token")

    # ===== 8) 유예 뒤 옛 refresh -> 재사용 감지 =====
    await redis_client.delete(f"refresh_grace:{web_id}:{payload(refresh_b)['sid']}")  # 유예 시간이 지난 상태
    r = await web_refresh(old_b)
    check("8) 유예 뒤 옛 refresh: 401", r.status_code == 401, r.status_code)
    check("8) 재사용 감지 로그 (토큰 없음)",
          any(msg == f"refresh 토큰 재사용 감지: user_id={web_id} -> 세션 삭제" for msg in log_handler.messages))
    r = await web_refresh(refresh_b)
    check("8) 그 세션의 최신 refresh도 401 (세션 삭제)", r.status_code == 401, r.status_code)

    # 진짜 유예 시간 경과 (짧은 유예 값으로)
    _, refresh_c = await web_login("web")
    original_grace = auth_service_module.REFRESH_REUSE_GRACE_SECONDS
    auth_service_module.REFRESH_REUSE_GRACE_SECONDS = 1
    try:
        r = await web_refresh(refresh_c)
        await asyncio.sleep(1.5)
        r2 = await web_refresh(refresh_c)
        check("8) 유예 1초 설정: 1.5초 뒤 옛 refresh 401", r.status_code == 200 and r2.status_code == 401, (r.status_code, r2.status_code))
    finally:
        auth_service_module.REFRESH_REUSE_GRACE_SECONDS = original_grace

    # 동시에 같은 refresh 두 번 -> 둘 다 200, 같은 묶음
    _, refresh_d = await web_login("web")
    r1, r2 = await asyncio.gather(
        c.post("/auth/refresh", cookies={"refresh_token": refresh_d}),
        c.post("/auth/refresh", cookies={"refresh_token": refresh_d}),
    )
    c.cookies.clear()
    check("7) 동시 재발급 두 번: 둘 다 200 + 같은 refresh",
          r1.status_code == r2.status_code == 200 and r1.cookies.get("refresh_token") == r2.cookies.get("refresh_token"),
          (r1.status_code, r2.status_code))
    refresh_d = r1.cookies.get("refresh_token")

    # ===== 9) 토큰 종류 =====
    access_e, refresh_e = await web_login("web")
    r = await web_refresh(access_e)
    check("9) access 토큰으로 재발급 -> 401", r.status_code == 401, r.status_code)
    r = await c.get("/users/me", headers={"Authorization": f"Bearer {refresh_e}"})
    check("9) refresh 토큰으로 API 호출 -> 401", r.status_code == 401, r.status_code)

    # ===== 10) 역할 변경 반영 =====
    async with AsyncSessionLocal() as db:
        await db.execute(text("UPDATE users SET role = 'doctor' WHERE id = :id"), {"id": web_id})
        await db.commit()
    check("10) 바꾸기 전 access의 role = patient", payload(access_e)["role"] == "patient")
    r = await web_refresh(refresh_e)
    check("10) 재발급한 access의 role = doctor",
          r.status_code == 200 and payload(r.cookies.get("access_token"))["role"] == "doctor", r.status_code)
    async with AsyncSessionLocal() as db:
        await db.execute(text("UPDATE users SET role = 'patient' WHERE id = :id"), {"id": web_id})
        await db.commit()

    # ===== 11) 옛 형식 토큰 =====
    claims = jwt_token_util.parse_token(access_e).model_dump(mode="json")
    exp = datetime.now(timezone.utc) + timedelta(days=1)
    old_style = jwt.encode({**claims, "exp": exp}, jwt_token_util.SECRET_KEY, algorithm=jwt_token_util.ALGORITHM)
    r = await web_refresh(old_style)
    check("11) 세션 id·typ 없는 옛 형식 refresh -> 401 + 쿠키 삭제",
          r.status_code == 401 and "max-age=0" in set_cookie_of(r, "refresh_token"), r.status_code)
    r = await c.get("/users/me", headers={"Authorization": f"Bearer {old_style}"})
    check("11) 옛 형식 access -> 401", r.status_code == 401, r.status_code)
    no_sid = jwt.encode({**claims, "typ": "refresh", "exp": exp}, jwt_token_util.SECRET_KEY, algorithm=jwt_token_util.ALGORITHM)
    r = await web_refresh(no_sid)
    check("11) typ=refresh지만 세션 id 없음 -> 401", r.status_code == 401, r.status_code)

    # ===== 5) 탈퇴 -> 모든 세션 401 =====
    access_f, _ = await web_login("web")
    live = [refresh_d, refresh_e]
    r = await c.delete("/users/me", headers={"Authorization": f"Bearer {access_f}"})
    check("5) 탈퇴 200", r.status_code == 200, r.text)
    codes = [(await web_refresh(t)).status_code for t in live]
    check("5) 탈퇴 뒤 다른 세션 재발급 모두 401", codes == [401, 401], codes)
    check("5) 탈퇴 뒤 세션 키 0개", not await m.sessions_of(web_id))

    # 세션 상한: 상한+2번 로그인 -> 상한 개수만 남고 가장 오래된 것부터 지워진다
    original_max = auth_service_module.MAX_SESSIONS_PER_USER
    auth_service_module.MAX_SESSIONS_PER_USER = 3
    try:
        refreshes = [(await web_login("cap"))[1] for _ in range(5)]
        cap_id = await user_id_of("cap")
        codes = [(await web_refresh(t)).status_code for t in refreshes]
        check("세션 상한 3: 남은 세션 3개, 가장 오래된 2개 401",
              len(await m.sessions_of(cap_id)) == 3 and codes == [401, 401, 200, 200, 200], codes)
    finally:
        auth_service_module.MAX_SESSIONS_PER_USER = original_max

    # ===== 13) 관리자 스크립트 =====
    await web_login("script")
    script_id = await user_id_of("script")
    script_email = f"{PREFIX}script{EMAIL_DOMAIN}"
    sessions_service = AuthService(RedisRepository(redis_client), None)

    async def admin_count(user_id: int) -> int:
        return await scalar(f"SELECT count(*) FROM admins WHERE user_id = {user_id}")

    async with AsyncSessionLocal() as db:
        code = await manage_admin.add_admin(db, script_email)
    check("13) add(이메일): 관리자 지정", code == 0 and await admin_count(script_id) == 1, code)
    async with AsyncSessionLocal() as db:
        code = await manage_admin.add_admin(db, str(script_id))
    check("13) add(이미 관리자, id): 변경 없음", code == 0 and await admin_count(script_id) == 1, code)
    async with AsyncSessionLocal() as db:
        code = await manage_admin.list_admins(db)
    check("13) list 성공", code == 0, code)
    async with AsyncSessionLocal() as db:
        code = await manage_admin.add_admin(db, f"nobody-{PREFIX}{EMAIL_DOMAIN}")
    check("13) add(없는 회원): 1, 변경 없음", code == 1, code)
    async with AsyncSessionLocal() as db:
        code = await manage_admin.add_admin(db, str(web_id))
    check("13) add(탈퇴 회원): 1, 변경 없음", code == 1 and await admin_count(web_id) == 0, code)

    # 해제: 웹 세션만 끊고 앱 세션은 남는다 (앱 가입 관리자로 확인)
    async with AsyncSessionLocal() as db:
        code = await manage_admin.remove_admin(db, str(admin_id), sessions_service)
    clients = sorted(v.get("client") for v in (await m.sessions_of(admin_id)).values())
    check("13) remove: 관리자 해제 + 웹 세션만 삭제", code == 0 and await admin_count(admin_id) == 0 and clients and set(clients) == {"mobile"}, clients)
    async with AsyncSessionLocal() as db:
        code = await manage_admin.remove_admin(db, str(admin_id), sessions_service)
    check("13) remove(관리자 아님): 변경 없음", code == 0, code)
    r = await login("admin")
    check("13) 해제된 앱 가입 회원은 다시 웹 patient_account",
          m.is_redirect(r, m.web_login_error("patient_account")), r.headers.get("location"))
    async with AsyncSessionLocal() as db:
        code = await manage_admin.remove_admin(db, script_email, sessions_service)
    check("13) remove(이메일)", code == 0 and await admin_count(script_id) == 0, code)


async def main() -> int:
    original_httpx = auth_api.httpx
    original_prefixes = auth_service_module.MOBILE_REDIRECT_URI_PREFIXES
    original_callback = auth_api.GOOGLE_MOBILE_REDIRECT_URI
    auth_api.httpx = m.FakeHttpx
    auth_api.GOOGLE_MOBILE_REDIRECT_URI = m.MOBILE_CALLBACK["google"]
    auth_service_module.MOBILE_REDIRECT_URI_PREFIXES = [m.TEST_PREFIX]
    auth_service_module.logger.addHandler(log_handler)
    auth_service_module.logger.setLevel(logging.INFO)

    async with app.router.lifespan_context(app):
        await delete_test_users()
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
            auth_api.GOOGLE_MOBILE_REDIRECT_URI = original_callback
            auth_service_module.MOBILE_REDIRECT_URI_PREFIXES = original_prefixes
            auth_service_module.logger.removeHandler(log_handler)
            async with AsyncSessionLocal() as db:
                rows = await db.execute(text(f"SELECT id FROM users WHERE {TEST_USERS_SQL}"))
                user_ids = [row[0] for row in rows]
            sessions = AuthService(RedisRepository(redis_client), None)
            for user_id in user_ids:
                await sessions.revoke_all_sessions(user_id)
            await delete_test_users()
            if created_keys:
                await redis_client.delete(*created_keys)
            left = await scalar(f"SELECT count(*) FROM users WHERE {TEST_USERS_SQL}")
            print(f"\n정리: 테스트 회원·세션 키 삭제, 남은 테스트 회원 {left}명")

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
