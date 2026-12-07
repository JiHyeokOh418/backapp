"""
회원가입 정보제공 동의 API 통합 테스트 (실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/consent_api_test.py

흐름: 서버 시작(lifespan) -> seed_doctor_test_data로 테스트 데이터 넣기 -> 동의 없는 새 회원 추가 -> HTTP로 API 호출
     -> DB 행 확인 -> 정리(reset, user_consents가 CASCADE로 지워졌는지 확인). 실패한 케이스가 있으면 종료 코드 1.
"""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from doctor_api_test import app, AsyncSessionLocal, KST, results, check, token_for, scalar  # noqa: E402
from app.llm_call import llm_call  # noqa: E402
from app.models.user_model import User  # noqa: E402
from app.models.chat_session_model import ChatSession  # noqa: E402
from app.models.care_request_model import CareRequest  # noqa: E402
from app.enums.consent_enum import ConsentType  # noqa: E402
from app.schema.llm_schema import LlmReplyOutput  # noqa: E402
from app.service.consent_service import CONSENT_POLICIES  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402

# 타입별 최신 행 중 agreed=True인 개수 (현재 동의 상태 수)
LATEST_AGREED_SQL = """
    select count(*) from (
        select distinct on (consent_type) agreed from user_consents
        where user_id = :u order by consent_type, created_at desc, id desc
    ) t where agreed
"""
REQUIRED_PATIENT = ["terms_of_service", "privacy_collection", "health_info", "age_14_over"]


# llm_call.call_reply 대신 쓰는 가짜 LLM (해외 AI API를 실제로 호출하지 않는다)
class FakeLlm:
    async def __call__(self, context):
        output = LlmReplyOutput(
            reply_text="이야기해 줘서 고마워요.", expression="default",
            checklist_changes=[], asked_item_ids=[], counsel_end=False, end_reason=None,
        )
        record = {
            "purpose": llm_call.LlmCallPurpose.REPLY, "model": "fake-model", "prompt_version": "consent-test",
            "attempt": context.attempt, "tokens_in": None, "tokens_out": None, "latency_ms": 0,
            "status": llm_call.STATUS_SUCCESS, "error": None,
        }
        return output, record


async def add_user(key: str, name: str) -> User:
    """동의 행이 없는 새 환자 (seed의 이메일 도메인을 써서 reset()으로 함께 지운다)"""
    async with AsyncSessionLocal() as db:
        user = User(email=f"{key}{seed_module.EMAIL_DOMAIN}", name=name, role="patient",
                    social_provider="google", social_id=f"test-{key}")
        db.add(user)
        await db.commit()
        return user


def items_of(*pairs) -> dict:
    return {"items": [{"consentType": t, "agreed": a} for t, a in pairs]}


async def run(c: httpx.AsyncClient, users: dict) -> None:
    a, x, p1 = users["doctor_a"], users["patient_x"], users["p1"]

    async def call(method, path, user, body=None):
        r = await c.request(method, path, cookies={"access_token": token_for(user)}, json=body)
        body_json = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return r.status_code, body_json

    async def latest(user_id: int, consent_type: str):
        return await scalar(
            "select agreed from user_consents where user_id = :u and consent_type = :t "
            "order by created_at desc, id desc limit 1", u=user_id, t=consent_type)

    # ===== [정책] =====
    r = await c.get("/consents/policies")
    d = r.json().get("data") or []
    types = [p["consentType"] for p in d]
    check("[정책] GET /consents/policies 200, 9개", r.status_code == 200 and len(d) == 9, (r.status_code, len(d)))
    check("[정책] doctor_license 없음", "doctor_license" not in types, types)
    check("[정책] 민감정보 5개", sum(p["isSensitive"] for p in d) == 5, [p["consentType"] for p in d if p["isSensitive"]])
    check("[정책] 비로그인 -> 환자 기준 필수 4개 (health_info 필수)",
          sorted(p["consentType"] for p in d if p["isRequired"]) == sorted(REQUIRED_PATIENT), d)
    r = await c.get("/consents/policies", cookies={"access_token": token_for(a)})
    d = r.json().get("data") or []
    check("[정책] 의사 로그인 -> health_info 선택",
          r.status_code == 200 and not next(p for p in d if p["consentType"] == "health_info")["isRequired"], d)

    # ===== [가입] 동의 없는 새 환자 =====
    new = await add_user("consent_new", "동의신규")
    s, body = await call("GET", "/diaries", new)
    check("[가입] 동의 전 GET /diaries -> 403 CONSENT_REQUIRED",
          s == 403 and str(body.get("detail", "")).startswith("CONSENT_REQUIRED"), (s, body))
    s, _ = await call("GET", "/users/me", new)
    check("[가입] 동의 전 GET /users/me -> 200", s == 200, s)
    s, body = await call("GET", "/consents/me", new)
    d = body.get("data") or {}
    check("[가입] 동의 전 requiredCompleted false, 9개 모두 agreed false",
          s == 200 and d.get("requiredCompleted") is False and len(d["items"]) == 9
          and not any(i["agreed"] for i in d["items"]), d)

    s, body = await call("POST", "/consents/me", new, items_of(*[(t, True) for t in REQUIRED_PATIENT]))
    d = body.get("data") or {}
    check("[가입] 필수 4개만 동의 -> requiredCompleted true",
          s == 200 and d.get("requiredCompleted") is True
          and sorted(i["consentType"] for i in d["items"] if i["agreed"]) == sorted(REQUIRED_PATIENT), (s, d))
    check("[가입] agreedVersion = 현재 정책 version",
          all(i["agreedVersion"] == CONSENT_POLICIES[ConsentType(i["consentType"])]["version"]
              for i in d.get("items", []) if i["agreed"]), d)
    s, _ = await call("GET", "/diaries", new)
    check("[가입] 동의 후 GET /diaries -> 200", s == 200, s)

    # ===== [검증] 실패하면 아무것도 저장하지 않음 =====
    before = await scalar("select count(*) from user_consents where user_id = :u", u=new.id)
    s, _ = await call("POST", "/consents/me", new, items_of(("location", True), ("location", False)))
    check("[검증] 같은 항목 중복 -> 400", s == 400, s)
    s, body = await call("POST", "/consents/me", new, items_of(("location", True), ("terms_of_service", False)))
    check("[검증] 필수 항목 철회 -> 400 (회원 탈퇴 안내)", s == 400 and "회원 탈퇴" in body.get("detail", ""), (s, body))
    s, _ = await call("POST", "/consents/me", new, items_of(("doctor_license", True)))
    check("[검증] doctor_license 요청 -> 400", s == 400, s)
    s, _ = await call("POST", "/consents/me", new, items_of(("ai_analysis", True)))
    check("[검증] ai_analysis만 동의 (overseas_transfer 없음) -> 400", s == 400, s)
    s, _ = await call("POST", "/consents/me", new, {"items": []})
    check("[검증] items 비어 있음 -> 422", s == 422, s)
    after = await scalar("select count(*) from user_consents where user_id = :u", u=new.id)
    check("[검증] 실패한 요청은 행을 저장하지 않음 (location 동의도 저장 안 됨)", before == after, (before, after))

    first = await add_user("consent_refuse", "첫거부")
    s, body = await call("POST", "/consents/me", first, items_of(("health_info", False)))
    n = await scalar("select count(*) from user_consents where user_id = :u", u=first.id)
    check("[검증] 처음 필수 거부 -> 400 '필수 동의 항목입니다.', 저장 없음",
          s == 400 and body.get("detail") == "필수 동의 항목입니다." and n == 0, (s, body, n))

    # ===== [선택] AI 상담 =====
    async with AsyncSessionLocal() as db:
        now = datetime.now(KST)
        session = ChatSession(user_id=new.id, status="active", session_type="counseling",
                              scheduled_at=now - timedelta(minutes=1), started_at=now, expires_at=now + timedelta(hours=1))
        db.add(session)
        await db.commit()
        sid = session.id

    s, body = await call("POST", f"/chat/sessions/{sid}/messages", new, {"clientMessageId": "cs-1", "content": "안녕"})
    check("[선택] AI 동의 없이 상담 메시지 전송 -> 403 CONSENT_REQUIRED",
          s == 403 and str(body.get("detail", "")).startswith("CONSENT_REQUIRED"), (s, body))
    s, _ = await call("GET", f"/chat/sessions/{sid}/messages", new)
    check("[선택] AI 동의 없어도 대화 기록 조회는 200", s == 200, s)

    s, body = await call("POST", "/consents/me", new, items_of(("ai_analysis", True), ("overseas_transfer", True)))
    check("[선택] ai_analysis + overseas_transfer 함께 동의 -> 200", s == 200, (s, body))
    original_call_reply = llm_call.call_reply
    llm_call.call_reply = FakeLlm()
    try:
        s, body = await call("POST", f"/chat/sessions/{sid}/messages", new, {"clientMessageId": "cs-2", "content": "안녕"})
        check("[선택] 동의 후 상담 메시지 전송 통과 -> 200", s == 200, (s, body))
    finally:
        llm_call.call_reply = original_call_reply

    s, body = await call("POST", "/consents/me", new, items_of(("overseas_transfer", False)))
    d = body.get("data") or {}
    ai_item = next((i for i in d.get("items", []) if i["consentType"] == "ai_analysis"), {})
    check("[선택] overseas_transfer 철회 -> ai_analysis 철회 행도 생성",
          s == 200 and await latest(new.id, "ai_analysis") is False and ai_item.get("agreed") is False, (s, ai_item))
    s, _ = await call("POST", f"/chat/sessions/{sid}/messages", new, {"clientMessageId": "cs-3", "content": "안녕"})
    check("[선택] 철회 후 상담 메시지 전송 -> 403", s == 403, s)

    # ===== [철회] 담당 관계 / 진료 요청 (P1: 의사 A의 담당 환자) =====
    async with AsyncSessionLocal() as db:
        request = CareRequest(patient_id=p1.id, request_mode="nearby", request_type="consult", status="requested")
        db.add(request)
        await db.commit()
        request_id = request.request_id

    n = await scalar("select count(*) from care_relations where patient_id = :p and ended_at is null", p=p1.id)
    check("[철회] 준비: P1 진행 중인 담당 관계 있음", n >= 1, n)
    s, _ = await call("POST", "/consents/me", p1, items_of(("medical_staff_sharing", False)))
    n = await scalar("select count(*) from care_relations where patient_id = :p and ended_at is null", p=p1.id)
    check("[철회] medical_staff_sharing 철회 -> care_relations.ended_at 기록", s == 200 and n == 0, (s, n))
    s2, body = await call("GET", "/doctor/patients", a)
    ids = [p["id"] for p in body.get("data") or []]
    check("[철회] 의사 A 환자 목록에서 P1 빠짐", s2 == 200 and p1.id not in ids, ids)
    s, body = await call("POST", "/care-requests/direct", p1, {"requestType": "consult"})
    check("[철회] 의료진 제공 철회 후 빠른 진료 요청 -> 403 CONSENT_REQUIRED",
          s == 403 and str(body.get("detail", "")).startswith("CONSENT_REQUIRED"), (s, body))

    s, _ = await call("POST", "/consents/me", p1, items_of(("nearby_hospital_sharing", False)))
    status_ = await scalar("select status from care_requests where request_id = :i", i=request_id)
    check("[철회] nearby_hospital_sharing 철회 -> 진행 중 care_requests cancelled",
          s == 200 and status_ == "cancelled", (s, status_))

    # ===== [버전] 동의서 버전이 올라가면 다시 동의 =====
    old_version = CONSENT_POLICIES[ConsentType.TERMS_OF_SERVICE]["version"]
    CONSENT_POLICIES[ConsentType.TERMS_OF_SERVICE]["version"] = "2099-01-01"
    try:
        s, body = await call("GET", "/consents/me", new)
        d = body.get("data") or {}
        terms = next((i for i in d.get("items", []) if i["consentType"] == "terms_of_service"), {})
        check("[버전] TERMS_OF_SERVICE version 변경 -> requiredCompleted false, agreedVersion은 이전 버전",
              s == 200 and d.get("requiredCompleted") is False and terms.get("agreed") is False
              and terms.get("agreedVersion") == old_version, terms)
        s, _ = await call("GET", "/diaries", new)
        check("[버전] 다시 동의 전 GET /diaries -> 403", s == 403, s)
        s, body = await call("POST", "/consents/me", new, items_of(("terms_of_service", True)))
        check("[버전] 새 버전 다시 동의 -> requiredCompleted true",
              s == 200 and (body.get("data") or {}).get("requiredCompleted") is True, body)
    finally:
        CONSENT_POLICIES[ConsentType.TERMS_OF_SERVICE]["version"] = old_version

    # ===== [의사] 의사 승인 신청 =====
    h1 = await scalar("select hospital_id from doctor_profiles where user_id = :i", i=a.id)
    # 서류 키는 신청자 본인의 업로드 키 형식이어야 한다 (licenseFileUrl 필수). S3에는 올리지 않는다.
    def license_key(user) -> str:
        return f"verifications/{user.id}/license/00000000-0000-0000-0000-000000000000.pdf"

    apply_body = {"hospitalId": h1, "licenseNumber": "TEST-CONSENT-1", "specialty": "정신건강의학과",
                  "licenseFileUrl": license_key(x)}
    s, body = await call("POST", "/doctor/verifications", x, {**apply_body, "licenseConsent": False})
    check("[의사] licenseConsent=false -> 400", s == 400 and "의사 면허 정보" in body.get("detail", ""), (s, body))
    s, _ = await call("POST", "/doctor/verifications", x, apply_body)
    check("[의사] licenseConsent 없음 -> 400", s == 400, s)
    n = await scalar("select count(*) from doctor_verifications where user_id = :u", u=x.id)
    check("[의사] 실패하면 신청 저장 안 됨", n == 0, n)
    before = await scalar("select count(*) from user_consents where user_id = :u and consent_type = 'doctor_license'", u=x.id)
    s, body = await call("POST", "/doctor/verifications", x, {**apply_body, "licenseConsent": True})
    after = await scalar("select count(*) from user_consents where user_id = :u and consent_type = 'doctor_license'", u=x.id)
    check("[의사] licenseConsent=true -> 201, doctor_license 행 생성",
          s == 201 and after == before + 1 and await latest(x.id, "doctor_license") is True, (s, before, after))
    s, _ = await call("POST", "/doctor/verifications", first,
                      {**apply_body, "licenseFileUrl": license_key(first), "licenseConsent": True})
    check("[의사] 가입 필수 동의 없는 회원 신청 -> 403", s == 403, s)

    # ===== [탈퇴] 모든 동의 철회 행 =====
    n_before = await scalar(LATEST_AGREED_SQL, u=new.id)
    s, _ = await call("DELETE", "/users/me", new)
    n_after = await scalar(LATEST_AGREED_SQL, u=new.id)
    rows = await scalar("select count(*) from user_consents where user_id = :u", u=new.id)
    check("[탈퇴] 탈퇴 후 모든 동의의 최신 행 agreed=false (행은 남음)",
          s == 200 and n_before > 0 and n_after == 0 and rows > 0, (s, n_before, n_after, rows))
    same_time = await scalar(
        "select count(distinct u.created_at) from user_consents c join users u on u.id = c.user_id "
        "where c.user_id = :u and not c.agreed and c.created_at = u.deleted_at", u=new.id)
    check("[탈퇴] 철회 행 created_at = users.deleted_at", same_time == 1, same_time)


async def main() -> int:
    test_user_ids: list[int] = []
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
            test_user_ids = [int(i) for i in (await _test_user_ids())]
            async with AsyncSessionLocal() as db:
                await seed_module.reset(db)
            # reset()은 users만 지운다. user_consents가 CASCADE로 함께 지워졌는지 확인
            left = await scalar("select count(*) from user_consents where user_id = any(:ids)", ids=test_user_ids)
            check("[정리] reset 후 테스트 회원 user_consents 남은 행 0", left == 0, left)

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


async def _test_user_ids() -> list[int]:
    from sqlalchemy import text
    async with AsyncSessionLocal() as db:
        rows = await db.execute(text("select id from users where email like :d"), {"d": f"%{seed_module.EMAIL_DOMAIN}"})
        return [r[0] for r in rows.all()]


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
