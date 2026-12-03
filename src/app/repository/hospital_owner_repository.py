from fastapi import Depends
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.postgresql import get_postgresql_db
from app.models.user_model import User
from app.models.doctor_profile_model import DoctorProfile
from app.models.doctor_verification_model import DoctorVerification
from app.models.hospital_owner_model import HospitalOwner
from app.models.owner_application_model import OwnerApplication
from app.enums.doctor_verification_enum import DoctorVerificationStatus
from app.repository.doctor_verification_repository import DoctorVerificationRepository, VerificationRow
from app.repository.active_condition import doctor_suspended


# 병원 오너 기능 DB 접근 (자기 병원 신청 목록, 소속 의사 목록)
# - 신청 1건 조회·승인·반려는 DoctorVerificationRepository를 그대로 쓴다.
class HospitalOwnerRepository:

    def __init__(self, db: AsyncSession):
        self.db = db


    # 1. 자기 병원의 일반 의사 신청(doctor) 목록 -> (행 목록, 전체 개수), 오래된 신청부터
    # - 오너 신청(owner_applications 행 있음)은 관리자만 처리하므로 빼고 보여 준다.
    async def find_verifications(
        self, hospital_id: int, status: DoctorVerificationStatus | None, offset: int, limit: int
    ) -> tuple[list[VerificationRow], int]:
        conditions = [
            DoctorVerification.hospital_id == hospital_id,
            OwnerApplication.verification_id.is_(None),
        ]
        if status is not None:
            conditions.append(DoctorVerification.status == status)

        total = (await self.db.execute(
            select(func.count())
            .select_from(DoctorVerification)
            .outerjoin(OwnerApplication, OwnerApplication.verification_id == DoctorVerification.id)
            .where(*conditions)
        )).scalar_one()

        query = (
            DoctorVerificationRepository._verification_query()
            .where(*conditions)
            .order_by(DoctorVerification.created_at.asc(), DoctorVerification.id.asc())
            .offset(offset)
            .limit(limit)
        )
        rows = [tuple(row) for row in (await self.db.execute(query)).all()]
        return rows, total


    # 2. 소속 의사 목록 -> (행 목록, 전체 개수), 등록 순
    # - 행: doctor_id, name, email, specialty, is_owner, is_suspended, joined_at
    async def find_doctors(self, hospital_id: int, offset: int, limit: int) -> tuple[list, int]:
        total = (await self.db.execute(
            select(func.count()).select_from(DoctorProfile).where(DoctorProfile.hospital_id == hospital_id)
        )).scalar_one()

        query = (
            select(
                DoctorProfile.user_id.label("doctor_id"), User.name, User.email, DoctorProfile.specialty,
                HospitalOwner.id.is_not(None).label("is_owner"),
                doctor_suspended(DoctorProfile.user_id).label("is_suspended"),
                DoctorProfile.created_at.label("joined_at")
            )
            .join(User, User.id == DoctorProfile.user_id)
            .outerjoin(HospitalOwner, HospitalOwner.user_id == DoctorProfile.user_id)
            .where(DoctorProfile.hospital_id == hospital_id)
            .order_by(DoctorProfile.created_at.asc(), DoctorProfile.user_id.asc())
            .offset(offset)
            .limit(limit)
        )
        rows = (await self.db.execute(query)).mappings().all()
        return list(rows), total



# 주입 팩토리 메서드
def get_hospital_owner_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return HospitalOwnerRepository(db)
