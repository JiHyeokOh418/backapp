"""
관리자 기능(병원 오너·정지) 테스트 데이터 넣기 / 지우기

실행 (backapp/src 에서, 서버와 같은 .env 설정으로 연결된다):
    python ../tests/seed_admin_test_data.py          # 지우고 다시 넣기
    python ../tests/seed_admin_test_data.py --reset  # 지우기만

- 테스트 데이터 표시: 이메일 '@admintest.mindbridge', 병원 이름 '[ADMINTEST]' (seed_doctor_test_data와 겹치지 않게 따로 둔다)
- 병원 3곳: h1 오너 있음(owner_a), h2 오너 없음(의사 doc_b 소속), h3 오너·의사 없음
- 신청은 테스트에서 API로 만든다.
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy import delete, select, or_, and_  # noqa: E402

import app.models  # noqa: E402,F401  (모든 모델 등록)
from app.infrastructure.postgresql import engine, Base, AsyncSessionLocal  # noqa: E402
from app.models.user_model import User  # noqa: E402
from app.models.admin_model import Admin  # noqa: E402
from app.models.hospital_model import Hospital  # noqa: E402
from app.models.doctor_profile_model import DoctorProfile  # noqa: E402
from app.models.hospital_owner_model import HospitalOwner  # noqa: E402
from app.models.suspension_model import Suspension  # noqa: E402
from app.enums.admin_enum import SuspensionTargetType  # noqa: E402
from seed_doctor_test_data import consent_rows  # noqa: E402

KST = timezone(timedelta(hours=9))
EMAIL_DOMAIN = "@admintest.mindbridge"
HOSPITAL_PREFIX = "[ADMINTEST]"


async def reset(db) -> None:
    # suspensions.created_by -> admins는 RESTRICT라 회원(관리자)보다 먼저 지운다. target_id는 FK가 아니라서 대상 기준으로도 지운다.
    # hospital_owners·doctor_verifications(->owner_applications)·member_action_logs·admins는 회원과 함께 CASCADE.
    test_users = select(User.id).where(User.email.like(f"%{EMAIL_DOMAIN}"))
    test_hospitals = select(Hospital.hospital_id).where(Hospital.name.like(f"{HOSPITAL_PREFIX}%"))
    test_admins = select(Admin.id).where(Admin.user_id.in_(test_users))

    await db.execute(delete(Suspension).where(or_(
        Suspension.created_by.in_(test_admins),
        and_(Suspension.target_type == SuspensionTargetType.DOCTOR, Suspension.target_id.in_(test_users)),
        and_(Suspension.target_type == SuspensionTargetType.HOSPITAL, Suspension.target_id.in_(test_hospitals)),
    )))
    await db.execute(delete(User).where(User.id.in_(test_users)))
    await db.execute(delete(Hospital).where(Hospital.hospital_id.in_(test_hospitals)))
    await db.commit()


async def seed(db) -> dict:
    now = datetime.now(KST)

    hospitals = {
        "h1": Hospital(name=f"{HOSPITAL_PREFIX} 오너병원", address="서울 마포구 1", sido="서울", sigungu="마포구"),
        "h2": Hospital(name=f"{HOSPITAL_PREFIX} 다른병원", address="서울 종로구 1", sido="서울", sigungu="종로구"),
        "h3": Hospital(name=f"{HOSPITAL_PREFIX} 빈병원", address="서울 중구 1", sido="서울", sigungu="중구"),
    }
    db.add_all(hospitals.values())
    await db.flush()

    def user(key: str, name: str, role: str) -> User:
        return User(email=f"{key}{EMAIL_DOMAIN}", name=name, role=role, social_provider="google", social_id=f"admintest-{key}")

    users = {
        "admin": user("admin", "관리자", "patient"),          # admins에 등록 (role은 patient)
        "owner_a": user("owner_a", "오너의사", "doctor"),      # h1 오너
        "doc_a2": user("doc_a2", "h1의사", "doctor"),          # h1 일반 의사
        "doc_b": user("doc_b", "h2의사", "doctor"),            # h2 일반 의사 (오너 아님)
        "patient": user("patient", "일반환자", "patient"),      # 관리자·의사 아님 (403 확인용)
        **{f"ap{i}": user(f"ap{i}", f"신청자{i}", "patient") for i in range(1, 8)},  # 신청자
    }
    db.add_all(users.values())
    await db.flush()
    db.add_all(row for u in users.values() for row in consent_rows(u, now))

    h1, h2 = hospitals["h1"].hospital_id, hospitals["h2"].hospital_id
    db.add_all([
        DoctorProfile(user_id=users["owner_a"].id, hospital_id=h1, specialty="정신건강의학과"),
        DoctorProfile(user_id=users["doc_a2"].id, hospital_id=h1, specialty="정신건강의학과"),
        DoctorProfile(user_id=users["doc_b"].id, hospital_id=h2, specialty="정신건강의학과"),
    ])
    admin = Admin(user_id=users["admin"].id)
    db.add(admin)
    await db.flush()
    db.add(HospitalOwner(hospital_id=h1, user_id=users["owner_a"].id, assigned_by=admin.id))
    await db.commit()

    return {"users": users, "hospitals": {k: h.hospital_id for k, h in hospitals.items()}, "admin_id": admin.id}


async def main(reset_only: bool) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await reset(db)
        if not reset_only:
            data = await seed(db)
            print(f"관리자 테스트 데이터 생성: 회원 {len(data['users'])}명, 병원 {len(data['hospitals'])}곳")
        else:
            print("관리자 테스트 데이터 삭제 완료")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main("--reset" in sys.argv))
