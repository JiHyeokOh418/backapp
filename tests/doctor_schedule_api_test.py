"""
의사용 정기 상담·병원 공지·검사 일정 API 통합 테스트 (실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/doctor_schedule_api_test.py

흐름: 서버 시작(lifespan) -> 테스트 데이터 넣기 -> HTTP로 API 호출 -> DB 행 확인 -> 테스트 데이터 정리.
결과 출력·토큰·DB 조회 도우미는 doctor_api_test.py의 것을 같이 쓴다.
"""
import asyncio
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from doctor_api_test import app, AsyncSessionLocal, KST, results, check, token_for, scalar  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402
from app.models.schedule_model import Schedule  # noqa: E402


async def run(c: httpx.AsyncClient, users: dict) -> None:
    a, b = users["doctor_a"], users["doctor_b"]
    p1, p3, p4 = users["p1"], users["p3"], users["p4"]
    A = {"access_token": token_for(a)}
    now = datetime.now(KST)
    today = now.date()
    tomorrow = today + timedelta(days=1)
    at = lambda day, hour: datetime.combine(day, time(hour), tzinfo=KST).isoformat()

    async def call(method, path, body=None, cookies=A, **params):
        r = await c.request(method, path, cookies=cookies, json=body, params=params)
        return r.status_code, r.json().get("data")

    new = {
        "scheduleType": "counseling", "title": "  정기 상담  ", "startAt": at(tomorrow, 15),
        "endAt": at(tomorrow, 16), "memo": "2주 간격", "remindAt": at(tomorrow, 13)
    }

    # ===== 권한 =====
    r = await c.post(f"/doctor/patients/{p1.id}/schedules", json=new)
    check("권한: 쿠키 없음 -> 401", r.status_code == 401, r.status_code)
    s, _ = await call("POST", f"/doctor/patients/{p1.id}/schedules", new, cookies={"access_token": token_for(users["patient_x"])})
    check("권한: 의사 아님 -> 403", s == 403, s)
    s, _ = await call("POST", f"/doctor/patients/{p4.id}/schedules", new)
    check("권한: 다른 의사의 환자 -> 403", s == 403, s)
    s, _ = await call("POST", f"/doctor/patients/{p3.id}/schedules", new)
    check("권한: 담당 끝난 환자 -> 403", s == 403, s)
    s, _ = await call("GET", f"/doctor/patients/{p4.id}/schedules")
    check("조회: 다른 의사의 환자 -> 403", s == 403, s)

    # ===== 등록 =====
    s, d = await call("POST", f"/doctor/patients/{p1.id}/schedules", new)
    check("등록: 201, 제목 공백 제거, 내가 등록, 수정 가능",
          s == 201 and d["title"] == "정기 상담" and d["scheduleType"] == "counseling"
          and d["createdBy"] == a.id and d["editable"] and d["appointmentId"] is None, d)
    new_id = d["scheduleId"]
    row = await scalar("select concat(user_id, '/', created_by, '/', coalesce(appointment_id::text, '-')) from schedules where schedule_id = :i", i=new_id)
    check("DB: 환자 캘린더 1건 (user=환자, created_by=의사, 예약 없음)", row == f"{p1.id}/{a.id}/-", row)
    n = await scalar("select count(*) from schedules where title = '정기 상담'")
    check("DB: 의사 캘린더 복사본 없음", n == 1, n)

    s, d = await call("GET", f"/calendar/days/{tomorrow}", cookies={"access_token": token_for(p1)})
    mine = [x for x in (d or {}).get("schedules", []) if x["scheduleId"] == new_id]
    check("환자 캘린더: 등록한 상담이 editable=false로 보임", len(mine) == 1 and mine[0]["editable"] is False, mine)

    bad = {
        "종류 personal -> 422": ({**new, "scheduleType": "personal"}, 422),
        "종류 appointment -> 422": ({**new, "scheduleType": "appointment"}, 422),
        "시간대 없음 -> 422": ({**new, "startAt": f"{tomorrow}T15:00:00"}, 422),
        "빈 제목 -> 422": ({**new, "title": "   "}, 422),
        "지난 시각 -> 400": ({**new, "startAt": (now - timedelta(hours=1)).isoformat(), "endAt": None, "remindAt": None}, 400),
        "끝 <= 시작 -> 400": ({**new, "endAt": at(tomorrow, 15)}, 400),
        "알림 >= 시작 -> 400": ({**new, "remindAt": at(tomorrow, 15)}, 400),
    }
    for name, (body, code) in bad.items():
        s, _ = await call("POST", f"/doctor/patients/{p1.id}/schedules", body)
        check(f"등록: {name}", s == code, s)

    # ===== 조회 =====
    s, d = await call("GET", f"/doctor/patients/{p1.id}/schedules", month=tomorrow.strftime("%Y-%m"))
    check("조회: 등록한 상담이 나오고 개인 일정은 없음",
          s == 200 and new_id in [x["scheduleId"] for x in d] and all(x["scheduleType"] != "personal" for x in d), d)
    s, d = await call("GET", f"/doctor/patients/{p1.id}/schedules", month=today.strftime("%Y-%m"))
    types = {x["scheduleType"] for x in d}
    check("조회: 이번 달 공지는 나오고 개인 일정(친구 만나기)은 없음",
          s == 200 and "notice" in types and "personal" not in types, types)
    s, _ = await call("GET", f"/doctor/patients/{p1.id}/schedules", month="2026-13")
    check("조회: month=2026-13 -> 422", s == 422, s)

    # ===== 고칠 수 없는 일정들 (DB에 직접 넣기) =====
    appt_id = await scalar("select appointment_id from appointments where patient_id = :p and kind = 'psych_test'", p=p1.id)
    async with AsyncSessionLocal() as db:
        by_b = Schedule(user_id=p1.id, created_by=b.id, schedule_type="notice", title="B 의사 공지", start_at=now + timedelta(days=2), created_at=now)
        from_appt = Schedule(user_id=p1.id, created_by=a.id, schedule_type="exam", title="심리검사 예약", start_at=now + timedelta(days=1),
                             appointment_id=appt_id, created_at=now)
        ended = Schedule(user_id=p3.id, created_by=a.id, schedule_type="counseling", title="끝난 환자 상담", start_at=now + timedelta(days=3), created_at=now)
        db.add_all([by_b, from_appt, ended])
        await db.commit()
        ids = {"다른 의사가 등록": by_b.schedule_id, "예약에서 생긴 일정": from_appt.schedule_id, "담당 끝난 환자": ended.schedule_id}
    ids["환자 개인 일정"] = await scalar("select schedule_id from schedules where user_id = :p and schedule_type = 'personal'", p=p1.id)

    for name, sid in ids.items():
        s1, _ = await call("PUT", f"/doctor/schedules/{sid}", {"title": "바꿈"})
        s2, _ = await call("DELETE", f"/doctor/schedules/{sid}")
        check(f"수정·삭제: {name} -> 403", (s1, s2) == (403, 403), (s1, s2))
    n = await scalar("select count(*) from schedules where schedule_id = any(:ids) and title <> '바꿈'", ids=list(ids.values()))
    check("DB: 거절된 일정은 그대로", n == 4, n)

    s, d = await call("GET", f"/doctor/patients/{p1.id}/schedules", month=(today + timedelta(days=2)).strftime("%Y-%m"))
    b_row = [x for x in d if x["scheduleId"] == ids["다른 의사가 등록"]]
    check("조회: 다른 의사가 등록한 일정은 editable=false", len(b_row) == 1 and b_row[0]["editable"] is False, b_row)

    s1, _ = await call("PUT", "/doctor/schedules/999999999", {"title": "x"})
    s2, _ = await call("DELETE", "/doctor/schedules/999999999")
    check("수정·삭제: 없는 일정 -> 404", (s1, s2) == (404, 404), (s1, s2))

    # ===== 수정 =====
    s, d = await call("PUT", f"/doctor/schedules/{new_id}", {"title": "정기 상담 (변경)", "memo": None})
    check("수정: 보낸 값만 (제목 변경, 메모 지움, 시각·알림 유지)",
          s == 200 and d["title"] == "정기 상담 (변경)" and d["memo"] is None
          and d["startAt"].startswith(f"{tomorrow}T15:00") and d["remindAt"].startswith(f"{tomorrow}T13:00"), d)
    s, d = await call("PUT", f"/doctor/schedules/{new_id}", {"scheduleType": "notice"})
    check("수정: 종류 counseling -> notice", s == 200 and d["scheduleType"] == "notice", d)

    bad = {
        "제목 null -> 400": ({"title": None}, 400),
        "종류 null -> 400": ({"scheduleType": None}, 400),
        "시작 null -> 400": ({"startAt": None}, 400),
        "종류 personal -> 422": ({"scheduleType": "personal"}, 422),
        "끝 <= 시작 (기존 시작과 합쳐서) -> 400": ({"endAt": at(tomorrow, 14)}, 400),
        "알림 >= 새 시작 (기존 알림과 합쳐서) -> 400": ({"startAt": at(tomorrow, 12), "endAt": None}, 400),
        "지난 시각으로 옮김 -> 400": ({"startAt": (now - timedelta(hours=1)).isoformat(), "endAt": None, "remindAt": None}, 400),
    }
    for name, (body, code) in bad.items():
        s, _ = await call("PUT", f"/doctor/schedules/{new_id}", body)
        check(f"수정: {name}", s == code, s)
    title = await scalar("select title from schedules where schedule_id = :i", i=new_id)
    check("DB: 거절된 수정은 반영 안 됨", title == "정기 상담 (변경)", title)

    # ===== 삭제 =====
    s, _ = await call("DELETE", f"/doctor/schedules/{new_id}")
    check("삭제: 내가 등록한 일정 -> 200", s == 200, s)
    n = await scalar("select count(*) from schedules where schedule_id = :i", i=new_id)
    check("DB: 삭제됨", n == 0, n)
    s, _ = await call("DELETE", f"/doctor/schedules/{new_id}")
    check("삭제: 두 번 -> 404", s == 404, s)


async def main() -> int:
    async with app.router.lifespan_context(app):
        async with AsyncSessionLocal() as db:
            await seed_module.reset(db)
            users = await seed_module.seed(db)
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
                await seed_module.reset(db)
            print("\n정리: 테스트 데이터 삭제")

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
