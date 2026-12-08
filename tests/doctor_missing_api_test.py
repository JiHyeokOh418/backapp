"""
의사 웹 빈 API 통합 테스트 (실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/doctor_missing_api_test.py

흐름: 서버 시작(lifespan) -> 테스트 데이터 넣기(seed_doctor_test_data) + 이 테스트용 행 추가 -> HTTP로 API 호출
     -> 테스트 데이터 정리. 실패한 케이스가 있으면 종료 코드 1.
"""
import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from jose import jwt  # noqa: E402
from sqlalchemy import text  # noqa: E402

from main import app  # noqa: E402
from app.infrastructure.postgresql import engine, AsyncSessionLocal  # noqa: E402
from app.schema.user_schema import UserClaimDTO  # noqa: E402
from app.util import jwt_token_util  # noqa: E402
from app.models.user_model import User  # noqa: E402
from app.models.care_request_model import CareRequest  # noqa: E402
from app.models.request_contact_model import RequestContact  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402
from app.dependencie import rate_limit_dependency  # noqa: E402


# 레이트 리밋은 끈다.
async def _no_rate_limit(*args, **kwargs) -> bool:
    return False


rate_limit_dependency.is_limited = _no_rate_limit

KST = timezone(timedelta(hours=9))
engine.echo = False

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail="") -> None:
    results.append((name, bool(ok), str(detail)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  -> {detail}"))


def token_for(user) -> str:
    claims = UserClaimDTO(id=user.id, email=user.email, role=user.role, social_provider=user.social_provider).model_dump(mode="json")
    exp = datetime.now(timezone.utc) + timedelta(days=1)
    return jwt.encode({**claims, "typ": jwt_token_util.TOKEN_TYPE_ACCESS, "exp": exp}, jwt_token_util.SECRET_KEY, algorithm=jwt_token_util.ALGORITHM)


async def scalar(sql: str, **params):
    async with AsyncSessionLocal() as db:
        return (await db.execute(text(sql), params)).scalar()


async def execute(sql: str, **params) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(text(sql), params)
        await db.commit()


# 프로필 없는 의사 (seed reset이 이메일 도메인으로 같이 지운다)
async def make_doctor_without_profile() -> User:
    async with AsyncSessionLocal() as db:
        user = User(email=f"noprofile{seed_module.EMAIL_DOMAIN}", name="프로필없음", role="doctor",
                    social_provider="google", social_id="test-noprofile")
        db.add(user)
        await db.flush()
        db.add_all(seed_module.consent_rows(user, datetime.now(KST)))  # 필수 동의가 없으면 403
        await db.commit()
        return user


async def run(c: httpx.AsyncClient, users: dict) -> None:
    A = {"access_token": token_for(users["doctor_a"])}
    today = datetime.now(KST).date()

    async def get(path, cookies=A, **params):
        r = await c.get(path, cookies=cookies, params=params)
        return r.status_code, r.json().get("data") if r.headers.get("content-type", "").startswith("application/json") else None

    # ===== 1. A: 환자 요약에 성별·생년월일 =====
    s, d = await get("/doctor/appointments", date=today.isoformat())
    p1 = next((a["patient"] for a in d or [] if a["patient"]["id"] == users["p1"].id), None)
    check("1 A 예약 patient에 gender·birthDate", s == 200 and p1 and p1["gender"] == "male" and p1["birthDate"] == "1998-05-14", (s, p1))

    # ===== 2. B: 내 정보 =====
    s, d = await get("/doctor/me")
    check("2 B /doctor/me 200 이름·진료과·병원",
          s == 200 and d == {"name": "이은솔", "specialty": "정신건강의학과", "hospitalName": "[TEST] 마음병원"}, (s, d))
    s, _ = await get("/doctor/me", cookies={"access_token": token_for(await make_doctor_without_profile())})
    check("2 B 프로필 없는 의사 404", s == 404, s)

    # ===== 3. C: 진료 요청 목록 requestMode·isNewPatient =====
    h1 = await scalar("SELECT hospital_id FROM doctor_profiles WHERE user_id=:a", a=users["doctor_a"].id)
    now = datetime.now(KST)
    async with AsyncSessionLocal() as db:
        pending = CareRequest(patient_id=users["p2"].id, request_mode="nearby", request_type="consult", status="contacting")
        connected = CareRequest(patient_id=users["patient_x"].id, request_mode="direct", request_type="treatment",
                                status="connected", matched_hospital_id=h1)
        db.add_all([pending, connected])
        await db.flush()
        db.add_all([
            RequestContact(request_id=pending.request_id, hospital_id=h1, status="sent", sent_at=now),
            RequestContact(request_id=connected.request_id, hospital_id=h1, status="available", sent_at=now - timedelta(minutes=5),
                           responded_at=now - timedelta(minutes=4)),
        ])
        await db.commit()
    s, d = await get("/doctor/care-requests", tab="pending")
    row = next((r for r in d or [] if r["requestId"] == pending.request_id), None)
    check("3 C 연결 전: requestMode 있음, patient·isNewPatient null",
          s == 200 and row and row["requestMode"] == "nearby" and row["patient"] is None and row["isNewPatient"] is None, (s, row))
    s, d = await get("/doctor/care-requests", tab="connected")
    row = next((r for r in d or [] if r["requestId"] == connected.request_id), None)
    check("3 C 연결 후: 진료 완료 0회 -> isNewPatient True",
          s == 200 and row and row["requestMode"] == "direct" and row["isNewPatient"] is True and row["patient"]["id"] == users["patient_x"].id,
          (s, row))

    # ===== 4·5. D: 의사 메인 통계 =====
    # PHQ-9: p1은 시드에 12 -> 9 (개선), p2에 12 -> 18 (악화) 추가
    await execute(
        "INSERT INTO assessment_results (user_id, instrument, total_score, severity, source, assessed_at) VALUES "
        "(:p, 'phq9', 12, 'moderate', 'self', now() - interval '2 days'), "
        "(:p, 'phq9', 18, 'moderately_severe', 'self', now() - interval '1 day')", p=users["p2"].id)
    s, d = await get("/doctor/dashboard/stats")
    d = d or {}
    check("4 D PHQ-9 변화 improved 1·notImproved 1", s == 200 and d.get("phq9Change") == {"improved": 1, "notImproved": 1}, (s, d.get("phq9Change")))
    check("4 D 위험도 분포 4등급 (high 1·medium 1·low 0·none 1)",
          d.get("riskDistribution") == [{"grade": "high", "count": 1}, {"grade": "medium", "count": 1},
                                        {"grade": "low", "count": 0}, {"grade": "none", "count": 1}], d.get("riskDistribution"))
    weeks = d.get("weeklyVisits") or []
    check("4 D weeklyVisits 8개, 오래된 순, 완료 2건",
          len(weeks) == 8 and weeks == sorted(weeks, key=lambda w: w["weekStart"]) and sum(w["count"] for w in weeks) == 2, weeks)
    check("4 D 성별·중증도",
          d.get("gender") == {"female": 2, "male": 1}
          and d.get("phq9Severity") == [{"label": "mild", "count": 1}, {"label": "moderately_severe", "count": 1}],
          (d.get("gender"), d.get("phq9Severity")))
    check("4 D riskEventCount7d (p1 high·medium, p2 medium·low = 4)", d.get("riskEventCount7d") == 4, d.get("riskEventCount7d"))
    check("5 D 담당 종료 1 -> patientCount.ended 1", d.get("patientCount") == {"active": 3, "ended": 1}, d.get("patientCount"))

    # ===== 6·7. E: 환자 목록 필드 =====
    other_hospital = await scalar("SELECT hospital_id FROM doctor_profiles WHERE user_id=:b", b=users["doctor_b"].id)
    await execute("INSERT INTO patient_charts (patient_id, hospital_id, chart_no, created_at) VALUES (:p, :h, '113912', now()), (:p, :o, '999999', now())",
                  p=users["p1"].id, h=h1, o=other_hospital)
    s, d = await get("/doctor/patients")
    rows = {r["id"]: r for r in d or []}
    p1, p2, p5 = (rows.get(users[k].id, {}) for k in ("p1", "p2", "p5"))
    at = seed_module.at
    now = datetime.now(KST)
    expected_next = min(t for t in (at(today, 10), at(today + timedelta(days=1), 14)) if t > now)
    parse = lambda v: datetime.fromisoformat(v) if v else None
    check("6 E p1 chartNo(내 병원)·latestPhq9 9·phq9Change -3·openRiskCount 2·chatCount7d 1",
          s == 200 and (p1.get("chartNo"), p1.get("latestPhq9"), p1.get("phq9Change"), p1.get("openRiskCount"), p1.get("chatCount7d"))
          == ("113912", 9, -3, 2, 1), p1)
    check("6 E p1 lastVisitAt·nextAppointmentAt",
          parse(p1.get("lastVisitAt")) == at(today - timedelta(days=30), 10, 30) and parse(p1.get("nextAppointmentAt")) == expected_next,
          (p1.get("lastVisitAt"), p1.get("nextAppointmentAt"), expected_next))
    check("6 E 값 없는 환자 기본값 (p5: chartNo·PHQ null, 위험 0)",
          (p5.get("chartNo"), p5.get("latestPhq9"), p5.get("phq9Change"), p5.get("openRiskCount")) == (None, None, None, 0), p5)
    check("7 E 진료 완료 0회 + 다음 예약 -> first_scheduled (p2), 완료 있음 -> active (p1·p5)",
          (p2.get("careStatus"), p1.get("careStatus"), p5.get("careStatus")) == ("first_scheduled", "active", "active"),
          (p2.get("careStatus"), p1.get("careStatus"), p5.get("careStatus")))

    # ===== 8·9. F: 예약 월 목록·단건 =====
    month = today.strftime("%Y-%m")
    s, d = await get("/doctor/appointments", month=month)
    statuses = [a["status"] for a in d or []]
    check("8 F ?month= 취소 예약 포함", s == 200 and "cancelled" in statuses, (s, statuses))
    s, d = await get("/doctor/appointments", date=today.isoformat())
    check("8 F ?date= 는 그대로 취소 제외", s == 200 and "cancelled" not in [a["status"] for a in d], s)
    s, _ = await get("/doctor/appointments", date=today.isoformat(), month=month)
    check("8 F date와 month 같이 -> 422", s == 422, s)

    rescheduled = await scalar(
        "SELECT a.appointment_id FROM appointments a JOIN appointment_changes c ON c.appointment_id=a.appointment_id "
        "WHERE a.patient_id=:p", p=users["p2"].id)
    others = await scalar("SELECT appointment_id FROM appointments WHERE doctor_id=:b LIMIT 1", b=users["doctor_b"].id)
    s, d = await get(f"/doctor/appointments/{rescheduled}")
    check("9 F 단건 200, 변경 이력 포함",
          s == 200 and d["appointmentId"] == rescheduled and len(d["changes"]) == 1 and d["patient"]["gender"] == "female", (s, d))
    s, _ = await get(f"/doctor/appointments/{others}")
    check("9 F 다른 의사 예약 403", s == 403, s)
    s, _ = await get("/doctor/appointments/999999999")
    check("9 F 없는 예약 404", s == 404, s)

    # ===== 10. G: 메모 요약 =====
    written = now - timedelta(days=1)
    await execute(
        "INSERT INTO doctor_memos (patient_id, doctor_id, category, content, is_pinned, created_at, updated_at, deleted_at) VALUES "
        "(:p, :a, 'clinic', '남은 메모', false, :w, :w, NULL), (:p, :a, 'clinic', '지운 메모', false, :n, :n, :n)",
        p=users["p2"].id, a=users["doctor_a"].id, w=written, n=now)
    s, d = await get("/doctor/memos/summary")
    rows = {r["patientId"]: r for r in d or []}
    p2_memo = rows.get(users["p2"].id) or {}
    check("10 G 메모 2개(1개 삭제) -> count 1, lastWrittenAt",
          s == 200 and p2_memo.get("count") == 1 and parse(p2_memo.get("lastWrittenAt")) == written,
          (s, p2_memo, written))
    check("10 G 시드 메모 p1 2개, 메모 없는 환자 없음",
          (rows.get(users["p1"].id) or {}).get("count") == 2 and users["p5"].id not in rows, rows)

    # ===== 11. H: 위험 알림 전체 상태 =====
    counts = {}
    for st in ("open", "on_hold", "reviewed", "escalated"):
        _, d = await get("/doctor/risk-events", status=st)
        counts[st] = len(d or [])
    s, d = await get("/doctor/risk-events", status="all")
    check("11 H status=all 건수 = 상태별 합", s == 200 and len(d) == sum(counts.values()) and len(d) > counts["open"], (s, len(d or []), counts))
    s, _ = await get("/doctor/risk-events", status="nope")
    check("11 H 잘못된 status -> 422", s == 422, s)

    # ===== 12. I: 승인 대기 중 신청 수정 =====
    x = users["patient_x"]
    X = {"access_token": token_for(x)}
    key = lambda kind: f"verifications/{x.id}/{kind}/{uuid.uuid4()}.pdf"
    body = {"hospitalId": h1, "licenseNumber": "11111", "specialty": "정신건강의학과",
            "licenseFileUrl": key("license"), "licenseConsent": True}

    r = await c.put("/doctor/verifications/me", cookies=X, json=body)
    check("12 I 신청 없음 -> 404", r.status_code == 404, r.status_code)
    r = await c.post("/doctor/verifications", cookies=X, json=body)
    check("12 I (준비) 신청 201", r.status_code == 201, r.text)
    consents = await scalar("SELECT count(*) FROM user_consents WHERE user_id=:u AND consent_type='doctor_license'", u=x.id)

    new_key = key("license")
    r = await c.put("/doctor/verifications/me", cookies=X, json={**body, "licenseNumber": "22222", "specialty": None, "licenseFileUrl": new_key})
    d = r.json().get("data") or {}
    check("12 I pending 수정 200 (면허번호·진료과·서류 바뀜)",
          r.status_code == 200 and (d.get("licenseNumber"), d.get("specialty"), d.get("licenseFileUrl"), d.get("status"))
          == ("22222", None, new_key, "pending"), (r.status_code, d))
    after = await scalar("SELECT count(*) FROM user_consents WHERE user_id=:u AND consent_type='doctor_license'", u=x.id)
    check("12 I 동의는 다시 저장하지 않음", after == consents, (consents, after))

    r = await c.put("/doctor/verifications/me", cookies=X,
                    json={**body, "requestType": "owner", "employmentFileUrl": key("employment")})
    check("12 I 신청 종류 변경 -> 400", r.status_code == 400 and "종류" in r.json().get("detail", ""), r.text)

    await execute("UPDATE doctor_verifications SET status='approved' WHERE user_id=:u", u=x.id)
    r = await c.put("/doctor/verifications/me", cookies=X, json=body)
    check("12 I approved 신청 수정 -> 409", r.status_code == 409, r.status_code)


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
