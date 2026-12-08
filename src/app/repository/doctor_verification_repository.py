from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.dialects.postgresql import insert as pg_insert
from app.infrastructure.postgresql import get_postgresql_db
from fastapi import Depends

# 모델, ORM
from app.models.user_model import User
from app.models.admin_model import Admin
from app.models.hospital_model import Hospital
from app.models.doctor_profile_model import DoctorProfile
from app.models.doctor_verification_model import DoctorVerification
from app.models.user_consent_model import UserConsent
from app.models.hospital_owner_model import HospitalOwner
from app.models.owner_application_model import OwnerApplication
from app.models.member_action_log_model import MemberActionLog
from app.models.notification_model import Notification
from app.enums.admin_enum import VerificationRequestType, MemberActorType, MemberActionTargetType, MemberAction
from app.enums.user_enum import UserRole
from app.enums.doctor_verification_enum import DoctorVerificationStatus
from sqlalchemy import insert, select, update, exists

KST = timezone(timedelta(hours=9)) # UTC+9

# 신청 조회 결과 1행: (신청, 재직증명서 경로) - 재직증명서가 있으면(owner_applications 행) 오너 신청
VerificationRow = tuple[DoctorVerification, str | None]


class DoctorVerificationRepository:

    # 생성자 주입
    def __init__(self, db: AsyncSession):
        self.db = db


    # 신청 조회 공통 쿼리: 신청자·병원을 함께 읽고, owner_applications를 outer join해 재직증명서 경로를 같이 가져온다.
    # - 쿼리 1번(+selectinload 2번)이라 목록에서도 N+1이 생기지 않는다.
    @staticmethod
    def _verification_query():
        return (
            select(DoctorVerification, OwnerApplication.employment_file_url)
            .outerjoin(OwnerApplication, OwnerApplication.verification_id == DoctorVerification.id)
            .options(selectinload(DoctorVerification.user), selectinload(DoctorVerification.hospital))
        )


    # 1. 병원 검색 (이름 부분 일치) -> [(병원, 오너 유무)]
    async def find_hospitals(self, keyword: str, limit: int) -> list[tuple[Hospital, bool]]:
        query = (
            select(Hospital, HospitalOwner.id.is_not(None))
            .outerjoin(HospitalOwner, HospitalOwner.hospital_id == Hospital.hospital_id)
            .where(Hospital.name.ilike(f"%{keyword}%"))
            .order_by(Hospital.name)
            .limit(limit)
        )

        result = await self.db.execute(query)
        return [(hospital, has_owner) for hospital, has_owner in result.all()]


    # 1-1. 병원에 오너가 있는지
    async def exists_owner(self, hospital_id: int) -> bool:
        query = select(exists().where(HospitalOwner.hospital_id == hospital_id))
        result = await self.db.execute(query)
        return result.scalar()


    # 1-2. 병원 오너의 회원 id (없으면 None)
    async def find_owner_user_id(self, hospital_id: int) -> int | None:
        query = select(HospitalOwner.user_id).where(HospitalOwner.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 2. 병원 존재 확인
    async def exists_hospital(self, hospital_id: int) -> bool:
        query = select(exists().where(Hospital.hospital_id == hospital_id))
        result = await self.db.execute(query)
        return result.scalar()


    # 3. 대기 중인 신청이 있는지
    async def exists_pending(self, user_id: int) -> bool:
        query = select(exists().where(
            DoctorVerification.user_id == user_id,
            DoctorVerification.status == DoctorVerificationStatus.PENDING
        ))
        result = await self.db.execute(query)
        return result.scalar()


    # 4. 신청 저장 -> 새 신청 id
    # - consent_row: 의사 면허 정보 동의 행 {"consent_type", "version", "agreed", "created_at"}
    #   신청과 같은 트랜잭션(commit 1번)으로 user_consents에 저장한다. 예외가 나면 rollback 후 다시 던진다.
    # - employment_file_url: 오너 신청이면 owner_applications 행도 같은 트랜잭션으로 저장한다.
    async def create_verification(
        self, user_id: int, verification_data: dict, consent_row: dict | None = None,
        employment_file_url: str | None = None
    ) -> int:
        query = (
            insert(DoctorVerification)
            .values(user_id=user_id, **verification_data)
        ).returning(DoctorVerification.id)

        try:
            result = await self.db.execute(query)
            verification_id = result.scalar_one()

            if consent_row is not None:
                await self.db.execute(insert(UserConsent).values(user_id=user_id, **consent_row))

            if employment_file_url is not None:
                await self.db.execute(insert(OwnerApplication).values(
                    verification_id=verification_id, employment_file_url=employment_file_url
                ))

            await self.db.commit()
            return verification_id

        except Exception:
            await self.db.rollback()
            raise


    # 4-1. 대기 중 신청 수정 -> 바뀌었으면 True (그사이 승인·반려됐으면 False)
    # - status='pending'일 때만 UPDATE. 오너 신청이면 재직증명서(owner_applications)도 같은 트랜잭션으로 바꾼다.
    async def update_pending_verification(
        self, verification_id: int, verification_data: dict, employment_file_url: str | None = None
    ) -> bool:
        try:
            result = await self.db.execute(
                update(DoctorVerification)
                .where(DoctorVerification.id == verification_id, DoctorVerification.status == DoctorVerificationStatus.PENDING)
                .values(**verification_data)
            )
            if result.rowcount == 0:
                await self.db.rollback()
                return False

            if employment_file_url is not None:
                await self.db.execute(
                    update(OwnerApplication)
                    .where(OwnerApplication.verification_id == verification_id)
                    .values(employment_file_url=employment_file_url)
                )

            await self.db.commit()
            return True

        except Exception:
            await self.db.rollback()
            raise


    # 5. 신청 1건 조회 (신청자·병원 이름 포함)
    # - populate_existing: 승인·반려 직후 다시 조회할 때 세션에 남은 옛 값 대신 DB 값으로 덮어쓴다.
    async def find_verification_by_id(self, verification_id: int) -> VerificationRow | None:
        query = (
            self._verification_query()
            .where(DoctorVerification.id == verification_id)
            .execution_options(populate_existing=True)
        )

        result = await self.db.execute(query)
        row = result.first()
        return tuple(row) if row else None


    # 6. 내 최근 신청 1건
    async def find_latest_verification(self, user_id: int) -> VerificationRow | None:
        query = (
            self._verification_query()
            .where(DoctorVerification.user_id == user_id)
            .order_by(DoctorVerification.created_at.desc(), DoctorVerification.id.desc())
            .limit(1)
        )

        result = await self.db.execute(query)
        row = result.first()
        return tuple(row) if row else None


    # 7. 신청 목록 (관리자) - 상태 필터, 오래된 신청부터
    # - request_type, keyword(병원 이름 부분 일치)는 선택값이다. 안 주면 기존과 같은 결과.
    async def find_verifications(
        self, status: DoctorVerificationStatus | None,
        request_type: VerificationRequestType | None = None, keyword: str | None = None
    ) -> list[VerificationRow]:
        query = (
            self._verification_query()
            .order_by(DoctorVerification.created_at.asc(), DoctorVerification.id.asc())
        )

        if status is not None:
            query = query.where(DoctorVerification.status == status)

        if request_type == VerificationRequestType.OWNER:
            query = query.where(OwnerApplication.verification_id.is_not(None))
        elif request_type == VerificationRequestType.DOCTOR:
            query = query.where(OwnerApplication.verification_id.is_(None))

        if keyword:
            query = query.where(DoctorVerification.hospital_id.in_(
                select(Hospital.hospital_id).where(Hospital.name.ilike(f"%{keyword}%"))
            ))

        result = await self.db.execute(query)
        return [tuple(row) for row in result.all()]


    # 7-1. 같은 회원의 다른 신청 (최근 신청부터) - 신청 상세의 history
    async def find_user_history(self, user_id: int, exclude_id: int) -> list[VerificationRow]:
        query = (
            self._verification_query()
            .where(DoctorVerification.user_id == user_id, DoctorVerification.id != exclude_id)
            .order_by(DoctorVerification.created_at.desc(), DoctorVerification.id.desc())
        )

        result = await self.db.execute(query)
        return [tuple(row) for row in result.all()]


    # 8. 관리자 id 조회 (관리자가 아니면 None)
    async def find_admin_id(self, user_id: int) -> int | None:
        query = select(Admin.id).where(Admin.user_id == user_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 9. 승인 (한 트랜잭션)
    # - 대기 중인 신청만 승인 -> users.role=doctor -> doctor_profiles 생성(이미 있으면 병원·분야 갱신)
    # - 오너 신청(owner_applications 행 있음)이면 hospital_owners도 만든다. 병원에 이미 오너가 있거나
    #   신청자가 다른 병원의 오너면 unique 위반(IntegrityError) -> 전체 rollback 후 다시 던진다.
    # - member_action_logs에 처리 기록 1건 (action=approve)
    # - 처리자: 관리자면 reviewed_by=admin_id, 오너면 admin_id=None이라 reviewed_by는 NULL
    #   (reviewed_by는 admins.id FK라 오너 id를 넣을 수 없다. 오너 처리자는 처리 기록에 남는다)
    # - 이미 처리된 신청이면 False (동시에 두 관리자가 눌러도 한 번만 처리된다)
    async def approve_verification(
        self, verification_id: int, actor_user_id: int, actor_type: MemberActorType, admin_id: int | None
    ) -> bool:
        now = datetime.now(KST)
        query = (
            update(DoctorVerification)
            .where(
                DoctorVerification.id == verification_id,
                DoctorVerification.status == DoctorVerificationStatus.PENDING
            )
            .values(status=DoctorVerificationStatus.APPROVED, reviewed_by=admin_id, reviewed_at=now)
            .returning(DoctorVerification.user_id, DoctorVerification.hospital_id, DoctorVerification.specialty)
        )

        try:
            row = (await self.db.execute(query)).first()
            if not row:
                await self.db.rollback()
                return False

            user_id, hospital_id, specialty = row

            await self.db.execute(
                update(User).where(User.id == user_id).values(role=UserRole.DOCTOR)
            )

            profile_query = pg_insert(DoctorProfile).values(
                user_id=user_id, hospital_id=hospital_id, specialty=specialty, created_at=now
            )
            await self.db.execute(
                profile_query.on_conflict_do_update(
                    index_elements=[DoctorProfile.user_id],
                    set_={"hospital_id": hospital_id, "specialty": specialty}
                )
            )

            is_owner_request = (await self.db.execute(
                select(exists().where(OwnerApplication.verification_id == verification_id))
            )).scalar()
            if is_owner_request:
                await self.db.execute(insert(HospitalOwner).values(
                    hospital_id=hospital_id, user_id=user_id, assigned_by=admin_id, assigned_at=now
                ))

            await self.db.execute(insert(MemberActionLog).values(
                actor_user_id=actor_user_id, actor_type=actor_type,
                target_type=MemberActionTargetType.VERIFICATION, target_id=verification_id,
                action=MemberAction.APPROVE, created_at=now
            ))

            await self.db.commit()
            return True

        except Exception:
            await self.db.rollback()
            raise


    # 10. 반려 (대기 중인 신청만) + 처리 기록 (action=reject, reason=반려 사유)
    async def reject_verification(
        self, verification_id: int, actor_user_id: int, actor_type: MemberActorType, admin_id: int | None,
        reject_reason: str
    ) -> bool:
        now = datetime.now(KST)
        query = (
            update(DoctorVerification)
            .where(
                DoctorVerification.id == verification_id,
                DoctorVerification.status == DoctorVerificationStatus.PENDING
            )
            .values(
                status=DoctorVerificationStatus.REJECTED,
                reject_reason=reject_reason,
                reviewed_by=admin_id,
                reviewed_at=now
            )
        )

        try:
            result = await self.db.execute(query)
            if result.rowcount == 0:
                await self.db.rollback()
                return False

            await self.db.execute(insert(MemberActionLog).values(
                actor_user_id=actor_user_id, actor_type=actor_type,
                target_type=MemberActionTargetType.VERIFICATION, target_id=verification_id,
                action=MemberAction.REJECT, reason=reject_reason, created_at=now
            ))

            await self.db.commit()
            return True

        except Exception:
            await self.db.rollback()
            raise


    # 11. 알림 1건 저장 (승인·반려 결과를 신청자에게)
    async def create_notification(self, row: dict) -> None:
        try:
            await self.db.execute(insert(Notification).values(**row))
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise



# 주입 팩토리 메서드
def get_doctor_verification_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return DoctorVerificationRepository(db)
