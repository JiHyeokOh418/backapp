"""
정지된 의사 차단 테스트 (get_current_doctor, 실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/doctor_suspension_api_test.py

흐름: 서버 시작(lifespan) -> seed_admin_test_data로 테스트 데이터 넣기 -> 관리자 API로 정지·해제 -> 의사 API 호출 -> 정리.
- 확인 항목
  1) 의사 본인 정지 -> 의사 API 403 DOCTOR_SUSPENDED, 다른 병원 의사는 그대로 200, 해제 -> 다시 200
  2) 소속 병원 정지 -> 그 병원 의사 403 DOCTOR_SUSPENDED, 해제 -> 다시 200
  3) 오너 API(get_hospital_owner)도 병원 정지면 403 DOCTOR_SUSPENDED, 해제 -> 200
  4) 환자 -> 기존 그대로 403 "의사만"
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from doctor_api_test import app, AsyncSessionLocal, results, check, token_for  # noqa: E402
import seed_admin_test_data as seed_module  # noqa: E402

DOCTOR_API = "/doctor/dashboard/summary"
OWNER_API = "/doctor/hospital/doctors"
SUSPENDED = "DOCTOR_SUSPENDED"


async def run(c: httpx.AsyncClient, data: dict) -> None:
    u, h = data["users"], data["hospitals"]
    admin = {"access_token": token_for(u["admin"])}

    async def get(path: str, key: str):
        r = await c.get(path, cookies={"access_token": token_for(u[key])})
        detail = r.json().get("detail", "") if r.status_code >= 400 else ""
        return r.status_code, detail

    async def admin_post(path: str, body: dict | None = None) -> int:
        r = await c.post(path, cookies=admin, json=body)
        return r.status_code

    def is_suspended(result) -> bool:
        status_code, detail = result
        return status_code == 403 and detail.startswith(SUSPENDED)

    check("기본: 정지 없는 의사 -> 200", (await get(DOCTOR_API, "doc_b"))[0] == 200)

    # 1) 의사 본인 정지
    s = await admin_post(f"/admin/doctors/{u['doc_b'].id}/suspend", {"reason": "테스트"})
    check("1) 의사 정지 처리 201/200", s in (200, 201), s)
    result = await get(DOCTOR_API, "doc_b")
    check("1) 정지된 의사 -> 403 DOCTOR_SUSPENDED", is_suspended(result), result)
    check("1) 다른 병원 의사는 그대로 200", (await get(DOCTOR_API, "doc_a2"))[0] == 200)
    s = await admin_post(f"/admin/doctors/{u['doc_b'].id}/resume")
    result = await get(DOCTOR_API, "doc_b")
    check("1) 정지 해제 -> 다시 200", s == 200 and result[0] == 200, (s, result))

    # 2) 소속 병원 정지
    s = await admin_post(f"/admin/hospitals/{h['h2']}/suspend", {"reason": "테스트"})
    result = await get(DOCTOR_API, "doc_b")
    check("2) 소속 병원 정지 -> 403 DOCTOR_SUSPENDED", s in (200, 201) and is_suspended(result), (s, result))
    s = await admin_post(f"/admin/hospitals/{h['h2']}/resume")
    result = await get(DOCTOR_API, "doc_b")
    check("2) 병원 정지 해제 -> 다시 200", s == 200 and result[0] == 200, (s, result))

    # 3) 오너 API
    check("3) 오너 API 기본 200", (await get(OWNER_API, "owner_a"))[0] == 200)
    await admin_post(f"/admin/hospitals/{h['h1']}/suspend", {"reason": "테스트"})
    result = await get(OWNER_API, "owner_a")
    check("3) 병원 정지 -> 오너 API도 403 DOCTOR_SUSPENDED", is_suspended(result), result)
    await admin_post(f"/admin/hospitals/{h['h1']}/resume")
    check("3) 해제 -> 오너 API 다시 200", (await get(OWNER_API, "owner_a"))[0] == 200)

    # 4) 환자는 기존 그대로
    result = await get(DOCTOR_API, "patient")
    check("4) 환자 -> 403 의사만 (DOCTOR_SUSPENDED 아님)",
          result[0] == 403 and result[1] == "get_current_doctor 의사만 사용할 수 있습니다.", result)


async def main() -> int:
    async with app.router.lifespan_context(app):
        async with AsyncSessionLocal() as db:
            await seed_module.reset(db)
            data = await seed_module.seed(db)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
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
