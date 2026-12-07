"""
의사 웹 'AI 상담 전체 대화 기록' 화면 테스트 데이터 넣기 / 지우기

실행 (backapp/src 에서, 서버와 같은 .env 설정으로 연결된다):
    python ../tests/seed_chat_history_test_data.py                 # 지우고 다시 넣기
    python ../tests/seed_chat_history_test_data.py --reset         # 지우기만
    python ../tests/seed_chat_history_test_data.py --doctor-id 12  # 내 의사 계정(id 12)에도 테스트 환자를 담당으로 연결

- 테스트 데이터 표시: 이메일 '@test-chat.mindbridge', 병원 이름 '[TEST-CHAT]'
  (seed_doctor_test_data.py의 '@test.mindbridge'·'[TEST]'와 겹치지 않게 따로 둔다. 그쪽 테스트 건수에 영향 없음)
- 지우기: 표시가 붙은 사용자 -> 병원 순. 세션·메시지·감정·위험 알림·담당 관계는 사용자와 함께 CASCADE로 지워진다.
  (--doctor-id로 연결한 실제 의사 계정은 지우지 않는다)
- 시각은 실행한 날(KST) 기준으로 만든다.

경우별 상담 (환자 윤서아)
  A. 자정을 넘긴 밤 상담: 날짜 구분선, 한 메시지에 위험 알림 2건(high·medium -> high 표시), 다른 메시지 low, 안전 종료
  B. 긴 상담 (메시지 24개): 스크롤, 검색('회사'), 줄바꿈이 있는 긴 메시지, 모든 환자 발화에 감정
  C. 진행 중 상담: 종료 시각·요약 없음
  D. 중단된 상담: 메시지 0개
  E. 요약 실패 상담: 요약 없음, 감정 분석 없음
  F. 요약에 주제·주호소가 없는 상담
그 외: 강도현 = 상담 기록 없음, 오지민 = 다른 의사 담당 (403 확인용)
"""
import asyncio
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sqlalchemy import delete, select  # noqa: E402

import app.models  # noqa: E402,F401  (모든 모델 등록)
from app.infrastructure.postgresql import engine, Base, AsyncSessionLocal  # noqa: E402
from app.models.user_model import User  # noqa: E402
from app.models.hospital_model import Hospital  # noqa: E402
from app.models.doctor_profile_model import DoctorProfile  # noqa: E402
from app.models.care_relation_model import CareRelation  # noqa: E402
from app.models.chat_session_model import ChatSession  # noqa: E402
from app.models.message_model import Message  # noqa: E402
from app.models.emotion_analysis_model import EmotionAnalysis  # noqa: E402
from app.models.session_summary_model import SessionSummary  # noqa: E402
from app.models.risk_event_model import RiskEvent  # noqa: E402
from app.schema.user_schema import UserClaimDTO  # noqa: E402
from app.util.jwt_token_util import generate_access_token  # noqa: E402
from seed_doctor_test_data import consent_rows  # noqa: E402

KST = timezone(timedelta(hours=9))
EMAIL_DOMAIN = "@test-chat.mindbridge"
HOSPITAL_PREFIX = "[TEST-CHAT]"

EMOTIONS = ("anger", "joy", "anxiety", "embarrassment", "sadness", "hurt")

# 대사: (시작 후 분, 역할, 내용, 환자 발화 감정 dominant 또는 None)
NIGHT_LINES = [
    (0, "assistant", "오늘 하루는 어떠셨어요?", None),
    (2, "user", "회사에서 실수를 해서 계속 그 생각만 나요.", "anxiety"),
    (4, "assistant", "어떤 일이 있었는지 이야기해 주실 수 있나요?", None),
    (7, "user", "보고서 숫자를 잘못 넣었는데 팀장님이 회의에서 지적했어요.", "embarrassment"),
    (10, "assistant", "여러 사람 앞이라 더 당황스러우셨겠어요.", None),
    (14, "user", "네, 너무 창피해서 얼굴을 못 들겠더라고요.", "hurt"),
    (18, "assistant", "지금은 그 생각이 얼마나 자주 떠오르세요?", None),
    (22, "user", "자려고 누우면 계속 떠올라요. 이럴 바엔 사라지고 싶다는 생각도 했어요.", "sadness"),  # 위험 high + medium
    (24, "assistant", "그런 생각까지 드셨다니 많이 힘드셨겠어요. 지금 안전한 곳에 계신가요?", None),
    (27, "user", "네, 집이에요. 실제로 뭘 하려는 건 아니에요.", "sadness"),
    (30, "assistant", "말씀해 주셔서 고마워요. 힘들 때 연락할 수 있는 곳도 알려 드릴게요.", None),
    (33, "user", "화가 나기도 해요. 왜 나만 이러는지 모르겠어요.", "anger"),  # 위험 low
    (34, "assistant", "그 마음도 자연스러운 감정이에요. 다음 진료 때 선생님께도 꼭 이야기해 보세요.", None),
]

LONG_LINES = [
    (0, "assistant", "좋은 아침이에요. 어젯밤에는 잘 주무셨어요?", None),
    (1, "user", "네, 어제보다는 조금 나았어요.", "joy"),
    (2, "assistant", "다행이에요. 오늘 계획은 어떻게 되세요?", None),
    (3, "user", "회사에 가야 하는데 벌써부터 긴장돼요.", "anxiety"),
    (4, "assistant", "어떤 부분이 가장 긴장되세요?", None),
    (6, "user", "오늘 팀장님과 1:1 면담이 있어요.\n지난번 실수 이야기가 나올 것 같아서요.\n준비를 해도 말이 잘 안 나올까 봐 걱정이에요.", "anxiety"),
    (8, "assistant", "면담 전에 하고 싶은 말을 세 가지만 적어 보면 어떨까요?", None),
    (10, "user", "좋아요. 실수 인정, 재발 방지 방법, 도움이 필요한 부분이요.", "joy"),
    (11, "assistant", "아주 잘 정리하셨어요. 그중 가장 말하기 어려운 건 무엇인가요?", None),
    (13, "user", "도움이 필요하다고 말하는 거요. 약해 보일까 봐요.", "embarrassment"),
    (14, "assistant", "도움을 요청하는 건 약함이 아니라 일을 잘하려는 노력이에요.", None),
    (16, "user", "그렇게 생각하니까 조금 편해지네요.", "joy"),
    (17, "assistant", "출근길에는 보통 어떤 생각을 하세요?", None),
    (19, "user", "회사 생각만 해요. 메일이 몇 개 와 있을지, 누가 뭐라고 할지.", "anxiety"),
    (20, "assistant", "오늘은 출근길에 좋아하는 음악을 들어 보는 건 어떨까요?", None),
    (21, "user", "요즘 음악을 거의 안 들었네요. 한번 해볼게요.", "sadness"),
    (23, "assistant", "아침 식사는 하셨어요?", None),
    (24, "user", "아니요, 입맛이 없어서 커피만 마셨어요.", "sadness"),
    (25, "assistant", "간단하게라도 드시면 오후에 덜 지치실 거예요. 바나나 하나도 좋아요.", None),
    (27, "user", "회사 앞 편의점에서 하나 사 갈게요.", "joy"),
    (28, "assistant", "좋아요. 면담 끝나고 어땠는지 저녁에 들려주세요.", None),
    (29, "user", "네, 고마워요. 조금 힘이 나요.", "joy"),
    (30, "assistant", "오늘도 잘 해내실 거예요. 다녀오세요.", None),
    (31, "user", "다녀올게요!", "joy"),
]

ACTIVE_LINES = [
    (0, "assistant", "점심은 드셨어요?", None),
    (1, "user", "방금 먹었어요. 면담은 생각보다 괜찮았어요.", "joy"),
    (2, "assistant", "다행이에요! 어떤 이야기가 오갔는지 궁금해요.", None),
    (4, "user", "팀장님이 오히려 도와주겠다고 하셨어요.", "joy"),
]

NO_EMOTION_LINES = [
    (0, "assistant", "저녁 시간이에요. 오늘 기분을 한 단어로 표현한다면요?", None),
    (1, "user", "피곤함이요.", None),
    (2, "assistant", "많이 바쁘셨나 봐요. 쉬는 시간은 있었나요?", None),
    (4, "user", "거의 없었어요. 그래도 내일은 쉬는 날이라 괜찮아요.", None),
]

SHORT_LINES = [
    (0, "assistant", "주말 잘 보내고 계세요?", None),
    (2, "user", "친구랑 공원에 다녀왔어요. 오랜만에 웃었어요.", "joy"),
    (3, "assistant", "정말 좋은 시간이었네요. 어떤 이야기를 나누셨어요?", None),
    (5, "user", "별 얘기 안 했는데 그냥 같이 걸은 게 좋았어요.", "joy"),
]


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=KST)


async def reset(db) -> None:
    test_users = select(User.id).where(User.email.like(f"%{EMAIL_DOMAIN}"))
    test_hospitals = select(Hospital.hospital_id).where(Hospital.name.like(f"{HOSPITAL_PREFIX}%"))

    await db.execute(delete(User).where(User.id.in_(test_users)))  # 나머지는 CASCADE
    await db.execute(delete(Hospital).where(Hospital.hospital_id.in_(test_hospitals)))
    await db.commit()


async def seed(db, doctor_id: int | None) -> dict:
    today = datetime.now(KST).date()
    now = datetime.now(KST)

    # ===== 병원·사용자 =====
    hospital = Hospital(name=f"{HOSPITAL_PREFIX} 대화기록병원", address="서울 종로구 종로 1", sido="서울", sigungu="종로구")
    db.add(hospital)

    def user(key: str, name: str, role: str, gender: str | None = None, birth: date | None = None) -> User:
        return User(
            email=f"{key}{EMAIL_DOMAIN}", name=name, role=role, social_provider="google",
            social_id=f"test-chat-{key}", gender=gender, birth_date=birth
        )

    users = {
        "doctor": user("doctor", "서지우", "doctor", "female", date(1983, 4, 12)),
        "other_doctor": user("other_doctor", "문태현", "doctor", "male", date(1979, 9, 30)),
        "c1": user("c1", "윤서아", "patient", "female", date(1997, 6, 21)),        # 경우별 상담이 모두 있는 환자
        "c2": user("c2", "강도현", "patient", "male", date(2000, 12, 5)),          # 상담 기록 없음
        "c_other": user("c_other", "오지민", "patient", "female", date(1994, 3, 17)),  # 다른 의사 담당 (403)
    }
    db.add_all(users.values())
    await db.flush()
    db.add_all(row for u in users.values() for row in consent_rows(u, now))
    doctor, other_doctor = users["doctor"], users["other_doctor"]
    c1, c2, c_other = users["c1"], users["c2"], users["c_other"]

    db.add_all([
        DoctorProfile(user_id=doctor.id, hospital_id=hospital.hospital_id, specialty="정신건강의학과"),
        DoctorProfile(user_id=other_doctor.id, hospital_id=hospital.hospital_id, specialty="정신건강의학과"),
    ])

    # ===== 담당 관계 (--doctor-id면 그 의사에게도 윤서아·강도현을 연결) =====
    started = now - timedelta(days=90)
    relations = [
        CareRelation(doctor_id=doctor.id, patient_id=c1.id, started_at=started),
        CareRelation(doctor_id=doctor.id, patient_id=c2.id, started_at=started),
        CareRelation(doctor_id=other_doctor.id, patient_id=c_other.id, started_at=started),
    ]
    if doctor_id is not None:
        relations += [
            CareRelation(doctor_id=doctor_id, patient_id=c1.id, started_at=started),
            CareRelation(doctor_id=doctor_id, patient_id=c2.id, started_at=started),
        ]
    db.add_all(relations)
    await db.flush()

    # ===== 상담 세션 =====
    async def chat(patient: User, session_type: str, start: datetime, lines: list, minutes: int | None, status: str = "ended",
                   end_reason: str | None = "completed", summary_status: str | None = "ready") -> tuple[ChatSession, list[Message]]:
        session = ChatSession(
            user_id=patient.id, status=status, end_reason=end_reason, summary_status=summary_status, session_type=session_type,
            scheduled_at=start, started_at=start, ended_at=start + timedelta(minutes=minutes) if minutes is not None else None
        )
        db.add(session)
        await db.flush()
        messages = [
            Message(session_id=session.id, seq=i + 1, role=role, content=content, created_at=start + timedelta(minutes=m))
            for i, (m, role, content, _) in enumerate(lines)
        ]
        db.add_all(messages)
        await db.flush()
        db.add_all(
            EmotionAnalysis(message_id=msg.id, model_version="v2", dominant=dominant,
                            **{e: 0.7 if e == dominant else 0.06 for e in EMOTIONS})
            for msg, (_, _, _, dominant) in zip(messages, lines) if dominant
        )
        return session, messages

    # A. 자정을 넘긴 밤 상담 (4일 전 23:40 ~ 다음날 00:16)
    night, night_msgs = await chat(c1, "night", at(today - timedelta(days=4), 23, 40), NIGHT_LINES, 36, end_reason="safety")
    db.add(SessionSummary(
        session_id=night.id,
        context_summary="회사에서의 실수와 공개 지적 이후 수치심·불안을 반복 호소. 취침 시 반추가 심하고 소멸 사고를 표현했으나 "
                        "실행 의도는 부인함. 분노 감정도 함께 나타남.",
        mood_summary={"dominant": "sadness", "start": "anxiety", "end": "anger"},
        topics=["직장", "수치심", "수면"], chief_complaint="직장 내 실수 후 반추와 소멸 사고"
    ))
    db.add_all([
        RiskEvent(user_id=c1.id, message_id=night_msgs[7].id, level="high", source="rule", origin="chat", status="open",
                  evidence="소멸 사고 표현", matched_terms=["사라지고 싶다"], context_judgement="실행 의도는 부인했으나 확인 필요",
                  category="소멸 사고", score=0.91, model_version="v2", created_at=night_msgs[7].created_at),
        RiskEvent(user_id=c1.id, message_id=night_msgs[7].id, level="medium", source="classifier", origin="chat", status="reviewed",
                  evidence="무망감", category="무망감", score=0.64, model_version="v2", reviewed_by=doctor.id,
                  reviewed_at=now - timedelta(days=3), created_at=night_msgs[7].created_at),
        RiskEvent(user_id=c1.id, message_id=night_msgs[11].id, level="low", source="classifier", origin="chat", status="open",
                  evidence="분노 표현", category="분노", score=0.42, model_version="v2", created_at=night_msgs[11].created_at),
    ])

    # B. 긴 상담 (3일 전 아침)
    long_session, _ = await chat(c1, "morning", at(today - timedelta(days=3), 7, 30), LONG_LINES, 32)
    db.add(SessionSummary(
        session_id=long_session.id,
        context_summary="팀장 면담을 앞두고 긴장을 호소. 하고 싶은 말을 정리하며 도움 요청에 대한 부담을 다룸. 식사·음악 등 자기 돌봄 계획을 세움.",
        mood_summary={"dominant": "joy", "start": "anxiety", "end": "joy"},
        topics=["직장", "면담", "자기 돌봄"], chief_complaint="면담 전 긴장"
    ))

    # C. 진행 중 상담 (오늘 점심, 종료·요약 없음)
    active, _ = await chat(c1, "lunch", now - timedelta(minutes=5), ACTIVE_LINES, None, status="active", end_reason=None, summary_status=None)

    # D. 중단된 상담 (2일 전 저녁, 메시지 0개)
    abandoned, _ = await chat(c1, "evening", at(today - timedelta(days=2), 20), [], 10, status="abandoned", end_reason="timeout",
                              summary_status="skipped")

    # E. 요약 실패 + 감정 분석 없음 (1일 전 저녁)
    failed, _ = await chat(c1, "evening", at(today - timedelta(days=1), 19, 10), NO_EMOTION_LINES, 6, summary_status="failed")

    # F. 요약은 있지만 주제·주호소 없음 (6일 전 점심)
    short, _ = await chat(c1, "lunch", at(today - timedelta(days=6), 12, 40), SHORT_LINES, 8, end_reason="user")
    db.add(SessionSummary(session_id=short.id, context_summary="친구와 공원 산책 후 긍정적인 경험을 이야기함.",
                          mood_summary={"dominant": "joy"}))

    # 다른 의사 환자 상담 -> 서지우로 열면 403
    other, _ = await chat(c_other, "night", at(today - timedelta(days=1), 22), SHORT_LINES, 8)

    await db.commit()
    return {
        "users": users,
        "sessions": {
            "A 자정 넘김·위험": night.id, "B 긴 상담·검색": long_session.id, "C 진행 중": active.id,
            "D 메시지 0개": abandoned.id, "E 요약 실패·감정 없음": failed.id, "F 주제 없음": short.id, "다른 의사 환자(403)": other.id,
        },
    }


async def main(reset_only: bool, doctor_id: int | None) -> None:
    # 서버 시작 때와 같이 테이블이 없으면 만든다.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        await reset(db)
        if reset_only:
            print("테스트 데이터를 지웠습니다.")
            await engine.dispose()
            return
        data = await seed(db, doctor_id)

    users, sessions = data["users"], data["sessions"]
    print("테스트 데이터를 넣었습니다. (브라우저 쿠키 access_token에 아래 의사 토큰을 넣고 접속)")
    u = users["doctor"]
    token = generate_access_token(UserClaimDTO(id=u.id, email=u.email, role=u.role, social_provider=u.social_provider))
    print(f"\n[doctor] id={u.id} {u.name}\n{token}")

    c1 = users["c1"]
    print(f"\n환자 id: 윤서아={c1.id}, 강도현={users['c2'].id}, 오지민(다른 의사)={users['c_other'].id}")
    print("전체 대화 기록 주소:")
    for label, session_id in sessions.items():
        patient_id = users["c_other"].id if label.startswith("다른 의사") else c1.id
        print(f"  {label}: /dashboard/patients/{patient_id}/counsel/{session_id}")

    await engine.dispose()


if __name__ == "__main__":
    args = sys.argv[1:]
    asyncio.run(main("--reset" in args, int(args[args.index("--doctor-id") + 1]) if "--doctor-id" in args else None))
