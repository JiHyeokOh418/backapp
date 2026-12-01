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

    # ================= ③ 관리자 목록·상세·승인·반려 =================
    s, d = await call("POST", "/doctor/verifications", owner_body("h3"), cookies=AP[5])
    check("같은 병원(h3) 두 번째 owner 신청: 아직 오너가 없으니 201", s == 201, s)
    data["v_owner2"] = d and d["id"]

    s, d = await call("GET", "/admin/doctor-verifications")
    ids = [x["id"] for x in d or []]
    check("관리자 목록: 파라미터 없음 -> 배열, owner·doctor 신청 모두 포함",
          s == 200 and isinstance(d, list) and {data["v_owner1"], data["v_doc_h1"]} <= set(ids), d)
    s, d = await call("GET", "/admin/doctor-verifications", requestType="owner", q="[ADMINTEST]")
    check("관리자 목록: requestType=owner + q -> owner 신청만",
          s == 200 and {x["id"] for x in d} == {data["v_owner1"], data["v_owner2"]}, d)
    s, d = await call("GET", "/admin/doctor-verifications", requestType="doctor", q="빈병원")
    check("관리자 목록: requestType=doctor + q=빈병원 -> h3 일반 신청만",
          s == 200 and [x["id"] for x in d] == [data["v_doc_h3"]], d)
    s, _ = await call("GET", "/admin/doctor-verifications", cookies=P)
    check("8. 관리자 아닌 회원: 신청 목록 403", s == 403, s)

    s, d = await call("GET", f"/admin/doctor-verifications/{data['v_owner1']}")
    check("관리자 상세: verification·hospital(ownerId null)·history·보기 URL null",
          s == 200 and d["verification"]["requestType"] == "owner" and d["hospital"]["hospitalId"] == h["h3"]
          and d["hospital"]["ownerId"] is None and d["history"] == [] and d["licenseFileViewUrl"] is None, d)
    s, _ = await call("GET", "/admin/doctor-verifications/999999999")
    check("관리자 상세: 없는 신청 404", s == 404, s)
    s, _ = await call("GET", f"/admin/doctor-verifications/{data['v_owner1']}", cookies=P)
    check("8. 관리자 아닌 회원: 신청 상세 403", s == 403, s)

    ap1 = u["ap1"].id
    s, d = await call("POST", f"/admin/doctor-verifications/{data['v_owner1']}/approve")
    check("3. 관리자 owner 승인 200 approved", s == 200 and d["status"] == "approved", (s, d))
    role = await scalar("select role from users where id = :i", i=ap1)
    prof = await scalar("select hospital_id from doctor_profiles where user_id = :i", i=ap1)
    owner = await scalar("select user_id from hospital_owners where hospital_id = :h and assigned_by = :a",
                         h=h["h3"], a=data["admin_id"])
    reviewed_by = await scalar("select reviewed_by from doctor_verifications where id = :i", i=data["v_owner1"])
    check("3. DB: role=doctor, doctor_profiles(h3), hospital_owners(h3, assigned_by=관리자), reviewed_by=관리자",
          str(role).endswith("doctor") and prof == h["h3"] and owner == ap1 and reviewed_by == data["admin_id"],
          (role, prof, owner, reviewed_by))
    logs = await scalar("select count(*) from member_action_logs where target_type='verification' and target_id=:i "
                        "and action='approve' and actor_type='admin' and actor_user_id=:a",
                        i=data["v_owner1"], a=u["admin"].id)
    check("3. DB: 처리 기록 1건 (actor_type=admin)", logs == 1, logs)
    noti = await scalar("select count(*) from notifications where user_id=:i and notification_type='system'", i=ap1)
    check("3. DB: 신청자에게 system 알림 1건", noti == 1, noti)

    s, d = await call("POST", f"/admin/doctor-verifications/{data['v_owner2']}/approve")
    check("4. 같은 병원 owner 승인 두 번째 -> 409", s == 409, (s, d))
    st = await scalar("select status from doctor_verifications where id = :i", i=data["v_owner2"])
    role5 = await scalar("select role from users where id = :i", i=u["ap5"].id)
    prof5 = await scalar("select count(*) from doctor_profiles where user_id = :i", i=u["ap5"].id)
    owner = await scalar("select user_id from hospital_owners where hospital_id = :h", h=h["h3"])
    logs5 = await scalar("select count(*) from member_action_logs where target_id = :i and target_type='verification'",
                         i=data["v_owner2"])
    check("4. DB: 두 번째는 전부 롤백 (pending, patient, 프로필 없음, 오너는 첫 번째, 기록 없음)",
          str(st).endswith("pending") and str(role5).endswith("patient") and prof5 == 0 and owner == ap1 and logs5 == 0,
          (st, role5, prof5, owner, logs5))

    s, d = await call("POST", f"/admin/doctor-verifications/{data['v_owner2']}/reject", {"rejectReason": "오너 중복"})
    check("관리자 반려 200 rejected", s == 200 and d["status"] == "rejected", (s, d))
    reason = await scalar("select reason from member_action_logs where target_id=:i and action='reject' "
                          "and actor_type='admin'", i=data["v_owner2"])
    noti = await scalar("select count(*) from notifications where user_id=:i and notification_type='system'",
                        i=u["ap5"].id)
    check("반려 DB: 처리 기록(reason=반려 사유) + 알림 1건", reason == "오너 중복" and noti == 1, (reason, noti))
    s, d = await call("GET", f"/admin/doctor-verifications/{data['v_owner1']}")
    check("관리자 상세: 승인 후 hospital.ownerId = 신청자", s == 200 and d["hospital"]["ownerId"] == ap1, d)

    # 13. 알림 저장이 실패해도 승인은 유지 (레포지토리의 알림 저장 함수를 예외로 바꿔치기)
    from app.repository.doctor_verification_repository import DoctorVerificationRepository
    original = DoctorVerificationRepository.create_notification

    async def broken(self, row):
        raise RuntimeError("알림 저장 실패 (테스트)")

    DoctorVerificationRepository.create_notification = broken
    try:
        s, d = await call("POST", f"/admin/doctor-verifications/{data['v_doc_h3']}/approve")
    finally:
        DoctorVerificationRepository.create_notification = original
    st = await scalar("select status from doctor_verifications where id = :i", i=data["v_doc_h3"])
    noti = await scalar("select count(*) from notifications where user_id=:i", i=u["ap4"].id)
    check("13. 알림 저장 실패해도 승인 200, DB approved, 알림 0건",
          s == 200 and str(st).endswith("approved") and noti == 0, (s, st, noti))

    # ================= ④ 관리자 API (확인·병원 목록·정지·오너 재지정) =================
    s, d = await call("GET", "/admin/me")
    check("C1 /admin/me: 관리자 200 {adminId, userId, name}",
          s == 200 and d["adminId"] == data["admin_id"] and d["userId"] == u["admin"].id and d["name"] == "관리자", d)
    for who, ck in (("일반 회원", P), ("의사", A2), ("오너", OWNER)):
        s, _ = await call("GET", "/admin/me", cookies=ck)
        check(f"8. /admin/me: {who} 403", s == 403, s)
    for method, path in (("GET", "/admin/hospitals"), ("POST", f"/admin/doctors/{u['doc_b'].id}/suspend"),
                         ("POST", f"/admin/hospitals/{h['h2']}/resume"), ("PUT", f"/admin/hospitals/{h['h1']}/owner")):
        s, _ = await call(method, path, {"reason": "x", "doctorId": u["doc_b"].id}, cookies=P)
        check(f"8. 관리자 아닌 회원: {method} {path.split('/')[2]}/.../{path.split('/')[-1]} 403", s == 403, s)

    s, d = await call("GET", "/admin/hospitals", q="[ADMINTEST]")
    rows = {x["name"]: x for x in (d or {}).get("items", [])}
    h1row = rows.get("[ADMINTEST] 오너병원", {})
    check("C6 병원 목록: 페이지 형식, 3곳, h1 오너·의사 수",
          s == 200 and d["totalCount"] == 3 and d["totalPages"] == 1 and len(rows) == 3
          and h1row.get("ownerId") == u["owner_a"].id and h1row.get("ownerName") == "오너의사"
          and h1row.get("doctorCount") == 2 and h1row.get("isSuspended") is False, d)
    s, d = await call("GET", "/admin/hospitals", q="[ADMINTEST]", offset=1, limit=1)
    check("C6 병원 목록: offset·limit", s == 200 and d["totalCount"] == 3 and d["totalPages"] == 3 and len(d["items"]) == 1, d)

    # 11. 병원 정지·해제
    s, d = await call("POST", f"/admin/hospitals/{h['h2']}/suspend", {"reason": "민원"})
    check("11. 병원 정지 200", s == 200 and d["targetType"] == "hospital" and d["targetId"] == h["h2"]
          and d["liftedAt"] is None, (s, d))
    s, d = await call("GET", "/admin/hospitals", q="[ADMINTEST]", suspended="true")
    check("11. 병원 목록 suspended=true -> 다른병원만 isSuspended=true",
          s == 200 and [(x["name"], x["isSuspended"]) for x in d["items"]] == [("[ADMINTEST] 다른병원", True)], d)
    s, _ = await call("POST", f"/admin/hospitals/{h['h2']}/suspend", {"reason": "민원"})
    check("10. 같은 병원 두 번 정지 409", s == 409, s)
    s, _ = await call("POST", f"/admin/hospitals/{h['h2']}/suspend", {"reason": ""})
    check("정지 사유 빈 값 422", s == 422, s)
    s, _ = await call("POST", "/admin/hospitals/999999999/suspend", {"reason": "x"})
    check("없는 병원 정지 404", s == 404, s)
    s, d = await call("POST", f"/admin/hospitals/{h['h2']}/resume")
    check("11. 병원 정지 해제 200 liftedAt", s == 200 and d["liftedAt"] is not None, (s, d))
    s, d = await call("GET", "/admin/hospitals", q="[ADMINTEST]", suspended="false")
    check("11. 해제 후 suspended=false 목록에 3곳", s == 200 and d["totalCount"] == 3, d)
    s, _ = await call("POST", f"/admin/hospitals/{h['h2']}/resume")
    check("10. 정지 중 아닌 병원 해제 409", s == 409, s)
    logs = await scalar("select string_agg(action, ',' order by id) from member_action_logs "
                        "where target_type='hospital' and target_id=:i", i=h["h2"])
    check("DB: 병원 정지·해제 처리 기록 suspend,resume", logs == "suspend,resume", logs)

    # 10. 의사 정지 중복·해제
    s, d = await call("POST", f"/admin/doctors/{u['doc_b'].id}/suspend", {"reason": "면허 확인"})
    check("의사 정지 200", s == 200 and d["targetType"] == "doctor", (s, d))
    s, _ = await call("POST", f"/admin/doctors/{u['doc_b'].id}/suspend", {"reason": "면허 확인"})
    check("10. 같은 의사 두 번 정지 409", s == 409, s)
    s, _ = await call("POST", f"/admin/doctors/{u['patient'].id}/suspend", {"reason": "x"})
    check("의사 아닌 회원 정지 404", s == 404, s)
    s, _ = await call("POST", f"/admin/doctors/{u['doc_b'].id}/resume")
    check("의사 정지 해제 200", s == 200, s)
    s, _ = await call("POST", f"/admin/doctors/{u['doc_b'].id}/resume")
    check("10. 정지 중 아닌 의사 해제 409", s == 409, s)
    active = await scalar("select count(*) from suspensions where target_type='doctor' and target_id=:i", i=u["doc_b"].id)
    check("DB: 정지 기록은 지우지 않고 남음 (1행, 해제됨)", active == 1, active)

    # 12. 오너 재지정 (규칙 확인. 실제 교체와 이전 오너 403은 ⑤ 끝에서)
    s, _ = await call("PUT", f"/admin/hospitals/{h['h1']}/owner", {"doctorId": u["doc_b"].id})
    check("12. 다른 병원 의사를 오너로 지정 400", s == 400, s)
    s, _ = await call("PUT", "/admin/hospitals/999999999/owner", {"doctorId": u["doc_b"].id})
    check("C11 없는 병원 404", s == 404, s)
    s, d = await call("PUT", f"/admin/hospitals/{h['h3']}/owner", {"doctorId": u["ap1"].id})
    check("C11 이미 그 병원 오너 -> 200 그대로", s == 200 and d["ownerId"] == u["ap1"].id, (s, d))
    s, _ = await call("POST", f"/admin/doctors/{u['doc_a2'].id}/suspend", {"reason": "x"})
    s, _ = await call("PUT", f"/admin/hospitals/{h['h1']}/owner", {"doctorId": u["doc_a2"].id})
    check("C11 정지된 의사를 오너로 지정 400", s == 400, s)
    await call("POST", f"/admin/doctors/{u['doc_a2'].id}/resume")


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
