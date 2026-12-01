"""
관리자 기능 API 통합 테스트 (실제 DB·Redis 사용, S3는 호출하지 않음)

대상: 오너 신청, 관리자 신청 목록·상세·승인·반려, 처리 기록·알림, 정지·해제, 오너 재지정, 오너 API(/doctor/hospital/*)

실행 (backapp/src 에서):
    python ../tests/admin_api_test.py

흐름: 서버 시작(lifespan) -> seed_admin_test_data로 테스트 데이터 넣기 -> HTTP로 API 호출 -> DB 행 확인 -> 정리.
- 결과 출력·토큰·DB 조회 도우미는 doctor_api_test.py의 것을 같이 쓴다.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from doctor_api_test import app, AsyncSessionLocal, results, check, token_for, scalar  # noqa: E402
import seed_admin_test_data as seed_module  # noqa: E402


def cookie(user, role: str | None = None) -> dict:
    # role: 승인 뒤 다시 로그인한 것처럼 토큰의 role만 바꿀 때
    if role is not None:
        user = type("U", (), {"id": user.id, "email": user.email, "role": role, "social_provider": user.social_provider})
    return {"access_token": token_for(user)}


async def run(c: httpx.AsyncClient, data: dict) -> None:
    u, h = data["users"], data["hospitals"]
    ADMIN, OWNER, A2, B, P = (cookie(u[k]) for k in ("admin", "owner_a", "doc_a2", "doc_b", "patient"))
    AP = {i: cookie(u[f"ap{i}"]) for i in range(1, 8)}

    async def call(method, path, body=None, cookies=ADMIN, **params):
        r = await c.request(method, path, cookies=cookies, json=body, params=params)
        try:
            d = r.json().get("data") if r.headers.get("content-type", "").startswith("application/json") else None
        except Exception:
            d = None
        return r.status_code, d

    def body(hospital_key: str, **extra) -> dict:
        return {"hospitalId": h[hospital_key], "licenseNumber": "ADM-1", "specialty": "정신건강의학과",
                "licenseFileUrl": "verifications/x/license.pdf", "licenseConsent": True, **extra}

    owner_body = lambda key: body(key, requestType="owner", employmentFileUrl="verifications/x/employment.pdf")  # noqa: E731

    # ================= ② 신청 =================
    s, d = await call("GET", "/doctor/hospitals", cookies=P, q="[ADMINTEST]")
    owners = {x["name"]: x["hasOwner"] for x in d or []}
    check("병원 검색: hasOwner (오너병원 true, 빈병원 false)",
          s == 200 and owners.get("[ADMINTEST] 오너병원") is True and owners.get("[ADMINTEST] 빈병원") is False, d)

    s, d = await call("POST", "/doctor/verifications", owner_body("h3"), cookies=AP[1])
    check("1. owner 신청: 오너 없는 병원 201, requestType=owner, employmentFileUrl",
          s == 201 and d["requestType"] == "owner" and d["employmentFileUrl"] == "verifications/x/employment.pdf", (s, d))
    data["v_owner1"] = d and d["id"]
    rows = await scalar("select count(*) from owner_applications where verification_id = :i", i=data["v_owner1"])
    check("DB: owner 신청이면 owner_applications 1행", rows == 1, rows)

    s, d = await call("POST", "/doctor/verifications", owner_body("h1"), cookies=AP[2])
    check("1. owner 신청: 오너 있는 병원 409", s == 409 and d is None, s)
    s, _ = await call("POST", "/doctor/verifications", body("h3", requestType="owner"), cookies=AP[2])
    check("1. owner 신청: 재직증명서 없음 400", s == 400, s)
    cnt = await scalar("select count(*) from doctor_verifications where user_id = :i", i=u["ap2"].id)
    check("DB: 실패한 owner 신청은 저장되지 않음", cnt == 0, cnt)

    s, d = await call("POST", "/doctor/verifications", body("h1"), cookies=AP[3])
    check("2. 일반 신청(오너 필드 없음) 201, requestType=doctor, employmentFileUrl null",
          s == 201 and d["requestType"] == "doctor" and d["employmentFileUrl"] is None, (s, d))
    data["v_doc_h1"] = d and d["id"]
    s, d = await call("POST", "/doctor/verifications", body("h3"), cookies=AP[4])
    check("2. 일반 신청: 오너 없는 병원도 201", s == 201, s)
    data["v_doc_h3"] = d and d["id"]

    s, d = await call("GET", "/doctor/verifications/me", cookies=AP[4])
    check("내 신청 상태: 오너 없는 병원 hospitalHasOwner=false", s == 200 and d["hospitalHasOwner"] is False, d)
    s, d = await call("GET", "/doctor/verifications/me", cookies=AP[3])
    check("내 신청 상태: 오너 있는 병원 hospitalHasOwner=true", s == 200 and d["hospitalHasOwner"] is True, d)


async def main() -> int:
    async with app.router.lifespan_context(app):
        async with AsyncSessionLocal() as db:
            await seed_module.reset(db)
            data = await seed_module.seed(db)
        try:
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=120) as client:
                await run(client, data)
        except Exception as e:  # 테스트 코드 자체가 깨져도 정리는 한다
            import traceback
            traceback.print_exc()
            check("테스트 실행 중 예외", False, repr(e))
        finally:
            async with AsyncSessionLocal() as db:
                await seed_module.reset(db)
            print("\n정리: 관리자 테스트 데이터 삭제")

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
