"""
PHQ-9 결과 저장 + 위험 감지 배치 테스트 (순수 함수 + 실제 DB)

실행 (backapp/src 에서):
    python ../tests/risk_batch_test.py

흐름: 테스트 환자·의사를 직접 만든다(이메일 @riskbatch.test) -> 케이스 실행 -> 사용자 삭제(CASCADE)로 정리.
     배치 대상 조회는 테스트 환자로만 좁힌다. (개발 DB의 다른 환자에게 행이 생기지 않게)
     실패한 케이스가 있으면 종료 코드 1.
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sqlalchemy import delete, select, text  # noqa: E402

import app.models  # noqa: E402,F401
from app.infrastructure.postgresql import engine, AsyncSessionLocal  # noqa: E402
from app.models.user_model import User  # noqa: E402
from app.models.chat_session_model import ChatSession  # noqa: E402
from app.models.session_checklist_model import SessionChecklist  # noqa: E402
from app.models.care_relation_model import CareRelation  # noqa: E402
from app.models.assessment_result_model import AssessmentResult  # noqa: E402
from app.models.risk_event_model import RiskEvent  # noqa: E402
from app.enums.common_enum import Instrument, ChecklistStatus  # noqa: E402
from app.enums.message_enum import MessageRole  # noqa: E402
from app.schema.llm_schema import LlmReplyOutput  # noqa: E402
from app.repository.llm_repository import LlmRepository  # noqa: E402
from app.service.llm_service import LlmService, PHQ_CHECKLIST_ITEM_IDS, phq9_severity, phq9_total  # noqa: E402
from app.enums.risk_event_enum import RiskEventLevel as L  # noqa: E402
from app.repository.risk_batch_repository import RiskBatchRepository, RISK_BATCH_LOCK_KEY  # noqa: E402
from app.service.risk_batch_service import RiskBatchService, day_score, is_jump, mean_diff  # noqa: E402

KST = timezone(timedelta(hours=9))
EMAIL_DOMAIN = "@riskbatch.test"
NOW = datetime(2026, 12, 9, 10, 0, tzinfo=KST)   # 배치 기준일(어제 서비스 하루) = 12-08
BASE = datetime(2026, 12, 8, 4, 0, tzinfo=KST)   # 12-08 서비스 하루 시작
test_patient_ids: set[int] = set()
engine.echo = False

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail="") -> None:
    results.append((name, bool(ok), str(detail)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  -> {detail}"))


async def scalar(sql: str, **params):
    async with AsyncSessionLocal() as db:
        return (await db.execute(text(sql), params)).scalar()


# ===== 순수 함수 =====
def test_pure() -> None:
    # 1. PHQ-9 중증도 경계
    pairs = [(4, "minimal"), (5, "mild"), (9, "mild"), (10, "moderate"), (14, "moderate"),
             (15, "moderately_severe"), (19, "moderately_severe"), (20, "severe")]
    check("1 phq9_severity 경계", all(phq9_severity(t) == s for t, s in pairs), [(t, phq9_severity(t)) for t, _ in pairs])

    # 2. PHQ-9 총점
    def row(value, status=ChecklistStatus.DONE, instrument=Instrument.PHQ9):
        return SimpleNamespace(item=SimpleNamespace(instrument=instrument), status=status, value=value)

    full = [row({"answer": 2}) for _ in range(9)]
    one_skip = [row({"answer": 2}) for _ in range(7)] + [row({"answer": 3}), row(None, ChecklistStatus.SKIPPED)]
    two_skip = [row({"answer": 2}) for _ in range(7)] + [row(None, ChecklistStatus.SKIPPED)] * 2
    no_phq = [row({"answer": 2}, instrument=None) for _ in range(9)]
    seed_int = [row(1) for _ in range(9)]
    check("2 phq9_total 9개 합", phq9_total(full) == 18, phq9_total(full))
    check("2 phq9_total skip 1개 환산 (17/8*9=19.1)", phq9_total(one_skip) == 19, phq9_total(one_skip))
    check("2 phq9_total skip 2개 None", phq9_total(two_skip) is None, phq9_total(two_skip))
    check("2 phq9_total PHQ 없음 None", phq9_total(no_phq) is None, phq9_total(no_phq))
    check("2 phq9_total 시드 int 형식", phq9_total(seed_int) == 9, phq9_total(seed_int))

    # 3. 일 점수
    check("3 day_score([]) == 0", day_score([]) == 0, day_score([]))
    check("3 day_score([HIGH]) == 100", day_score([L.HIGH]) == 100, day_score([L.HIGH]))
    check("3 day_score([MEDIUM, LOW, LOW]) == 70", day_score([L.MEDIUM, L.LOW, L.LOW]) == 70, day_score([L.MEDIUM, L.LOW, L.LOW]))
    check("3 day_score 상한 100", day_score([L.HIGH, L.MEDIUM, L.LOW]) == 100, day_score([L.HIGH, L.MEDIUM, L.LOW]))

    # 4. 자가검사 급상승
    check("4 is_jump(11,15) False / (11,16) True", not is_jump(11, 15) and is_jump(11, 16))

    # 5. 7일 평균 변화
    check("5 mean_diff 13개 None", mean_diff([50] * 13) is None, mean_diff([50] * 13))
    check("5 mean_diff 직전 50·최근 60 -> 10", mean_diff([50] * 7 + [60] * 7) == 10, mean_diff([50] * 7 + [60] * 7))
    rising = [f["category"] for f in RiskBatchService._check_trend(12, 10, [[], [], []])]
    one_day = RiskBatchService._check_trend(12, 9.9, [[], [], []])
    check("5 2일 연속 +10 -> rising, 하루만이면 없음", rising == ["rising"] and one_day == [], (rising, one_day))


# ===== 테스트 데이터 =====
async def make_user(db, key: str, role: str = "patient") -> User:
    user = User(email=f"{key}{EMAIL_DOMAIN}", name=key, role=role, social_provider="google", social_id=f"riskbatch-{key}")
    db.add(user)
    await db.flush()
    if role == "patient":
        test_patient_ids.add(user.id)
    return user


# 배치 대상을 테스트 환자로만 좁힌다.
_find_targets = RiskBatchRepository.find_target_patient_ids


async def _test_targets(self, base_start):
    return [u for u in await _find_targets(self, base_start) if u in test_patient_ids]


RiskBatchRepository.find_target_patient_ids = _test_targets


async def run_batch(now: datetime = NOW):
    async with AsyncSessionLocal() as db:
        return await RiskBatchService(RiskBatchRepository(db), LlmRepository(db)).run(now)


async def count(sql: str, **params) -> int:
    return await scalar(f"SELECT count(*) FROM {sql}", **params)


# 담당 의사 doctor_count명이 붙은 환자
async def make_patient_with_doctors(db, key: str, doctor_count: int) -> User:
    patient = await make_user(db, key)
    for i in range(doctor_count):
        doctor = await make_user(db, f"{key}-doc{i}", role="doctor")
        db.add(CareRelation(doctor_id=doctor.id, patient_id=patient.id, started_at=NOW - timedelta(days=60)))
    return patient


# 환자의 배치 위험 기록 [(origin, level, category, 대응)]
async def batch_events(user_id: int) -> list[tuple]:
    async with AsyncSessionLocal() as db:
        rows = await db.execute(text(
            "SELECT e.origin, e.level, e.category, a.action FROM risk_events e "
            "JOIN risk_event_actions a ON a.risk_event_id=e.id WHERE e.user_id=:u AND e.origin<>'chat' ORDER BY e.id"
        ), {"u": user_id})
        return [tuple(r) for r in rows.all()]


async def reset() -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(delete(User).where(User.email.like(f"%{EMAIL_DOMAIN}")))  # 나머지는 CASCADE
        await db.commit()


# 6. PHQ 세션 9문항 done -> 종료 확정 경로에서 assessment_results 1행
async def test_phq_save() -> None:
    now = datetime.now(KST)
    async with AsyncSessionLocal() as db:
        patient = await make_user(db, "phq")
        session = ChatSession(user_id=patient.id, status="active", session_type="assessment",
                              scheduled_at=now - timedelta(hours=1), started_at=now - timedelta(minutes=10),
                              expires_at=now + timedelta(hours=3))
        db.add(session)
        await db.flush()
        db.add_all([
            SessionChecklist(session_id=session.id, item_id=item_id, required=True, sort_order=i,
                             status="done", value={"answer": 2})
            for i, item_id in enumerate(PHQ_CHECKLIST_ITEM_IDS, start=1)
        ])
        repo = LlmRepository(db)
        for i in range(3):
            await repo.create_message(session.id, MessageRole.USER, f"답변 {i}")
        await db.commit()

        output = LlmReplyOutput(reply_text="오늘 이야기 고마워요.", expression="default", checklist_changes=[],
                                asked_item_ids=[], counsel_end=True, end_reason="completed")
        await LlmService(repo, None)._save_turn_result(session, output, [])

    row = await scalar("SELECT json_build_object('n', count(*), 'total', max(total_score), 'sev', max(severity), "
                       "'src', max(source)) FROM assessment_results WHERE session_id=:s", s=session.id)
    check("6 PHQ 완료 -> assessment_results 1행 (18점 moderately_severe, self)",
          row == {"n": 1, "total": 18, "sev": "moderately_severe", "src": "self"}, row)


# 8. 같은 now로 두 번 -> 두 번째 0건, 일 점수 1행 / 11. 다른 연결이 잠금을 쥐면 None, 아무것도 안 씀
async def test_rerun_and_lock() -> None:
    async with AsyncSessionLocal() as db:
        patient = await make_user(db, "rerun")
        await db.commit()

    async with AsyncSessionLocal() as holder:
        await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": RISK_BATCH_LOCK_KEY})
        locked = await run_batch()
        await holder.rollback()
    rows = await count("daily_risk_scores WHERE user_id=:u", u=patient.id)
    check("11 잠금 중 run -> None, 아무것도 안 씀", locked is None and rows == 0, (locked, rows))

    await run_batch()
    second = await run_batch()
    rows = await count("daily_risk_scores WHERE user_id=:u AND base_date=:b", u=patient.id, b=BASE)
    check("8 두 번째 run 0건, 일 점수 1행", second == 0 and rows == 1, (second, rows))


# 7. PHQ 11(이틀 전) -> 18(어제): assessment medium 1건, 알림 수 = 담당 의사 수
async def test_assessment_jump() -> None:
    async with AsyncSessionLocal() as db:
        patient = await make_patient_with_doctors(db, "jump", 2)
        db.add_all([
            AssessmentResult(user_id=patient.id, instrument="phq9", total_score=11, severity="moderate", source="self",
                             assessed_at=BASE - timedelta(days=1, hours=-10)),
            AssessmentResult(user_id=patient.id, instrument="phq9", total_score=18, severity="moderately_severe",
                             source="self", assessed_at=BASE + timedelta(hours=10)),
        ])
        await db.commit()

    created = await run_batch()
    events = await batch_events(patient.id)
    evidence = await scalar("SELECT evidence FROM risk_events WHERE user_id=:u AND origin='assessment'", u=patient.id)
    alerts = await count("notifications n JOIN risk_events e ON e.id=n.risk_event_id "
                         "WHERE e.user_id=:u AND n.notification_type='crisis'", u=patient.id)
    check("7 급상승 -> assessment medium review 1건",
          created == 1 and events == [("assessment", "medium", "assessment_jump", "review")], (created, events))
    check("7 근거 문구", evidence == "PHQ-9 11 → 18점", evidence)
    check("7 알림 수 = 담당 의사 수(2)", alerts == 2, alerts)

    second = await run_batch()
    rows = await count("daily_risk_scores WHERE user_id=:u", u=patient.id)
    check("8 이벤트가 난 날도 두 번째 run 0건, 일 점수 1행",
          second == 0 and rows == 1 and len(await batch_events(patient.id)) == 1, (second, rows))


# 접속 기록(started_at)만 있는 지난 세션
def past_session(user_id: int, started_at: datetime) -> ChatSession:
    return ChatSession(user_id=user_id, status="ended", session_type="evening", scheduled_at=started_at,
                       started_at=started_at, expires_at=started_at + timedelta(hours=1))


# 상담 위험 기록 (message_id 없이)
def chat_event(user_id: int, level: str, created_at: datetime) -> RiskEvent:
    return RiskEvent(user_id=user_id, level=level, source="rule", origin="chat", status="open", created_at=created_at)


# 10. 위험 이력 O + 마지막 접속 8일 전 -> inactive 1건 / 이력 X -> 0건
async def test_inactive() -> None:
    last = NOW - timedelta(days=8)
    async with AsyncSessionLocal() as db:
        risky = await make_patient_with_doctors(db, "inactive", 1)
        calm = await make_user(db, "calm")
        db.add_all([past_session(risky.id, last), past_session(calm.id, last),
                    chat_event(risky.id, "medium", last + timedelta(minutes=5))])
        await db.commit()

    await run_batch()
    flag = await scalar("SELECT trend_flag FROM daily_risk_scores WHERE user_id=:u", u=risky.id)
    evidence = await scalar("SELECT evidence FROM risk_events WHERE user_id=:u AND origin='inactive'", u=risky.id)
    check("10 이력 O·8일 미접속 -> inactive medium escalate 1건",
          await batch_events(risky.id) == [("inactive", "medium", "inactive_7days", "escalate")], await batch_events(risky.id))
    check("10 trend_flag inactive_7days, 근거 문구", flag == "inactive_7days" and evidence == "마지막 접속 12-01 (8일 전)",
          (flag, evidence))
    check("10 이력 X -> 0건", await batch_events(calm.id) == [], await batch_events(calm.id))

    # 다음 날도 미접속: 마지막 접속 이후 기록이 있으니 다시 만들지 않는다.
    await run_batch(NOW + timedelta(days=1))
    check("10 다음 날 재경보 없음", len(await batch_events(risky.id)) == 1, await batch_events(risky.id))


# 9. medium 상담 위험 3일 연속 -> trend high medium_3days + escalate
async def test_medium_streak() -> None:
    async with AsyncSessionLocal() as db:
        patient = await make_patient_with_doctors(db, "streak", 1)
        for days_ago in (2, 1, 0):
            at = BASE - timedelta(days=days_ago) + timedelta(hours=10)
            db.add_all([past_session(patient.id, at), chat_event(patient.id, "medium", at + timedelta(minutes=5))])
        await db.commit()

    await run_batch()
    score = await scalar("SELECT json_build_object('score', score, 'flag', trend_flag) FROM daily_risk_scores "
                         "WHERE user_id=:u", u=patient.id)
    check("9 3일 연속 medium -> trend high medium_3days escalate",
          await batch_events(patient.id) == [("trend", "high", "medium_3days", "escalate")], await batch_events(patient.id))
    check("9 일 점수 60, trend_flag medium_3days", score == {"score": 60, "flag": "medium_3days"}, score)


async def main() -> int:
    test_pure()
    await reset()
    try:
        await test_phq_save()
        await test_rerun_and_lock()
        await test_assessment_jump()
        await test_inactive()
        await test_medium_streak()
    except Exception as e:
        import traceback
        traceback.print_exc()
        check("테스트 실행 중 예외", False, repr(e))
    finally:
        await reset()
        print("\n정리: 테스트 데이터 삭제")

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
