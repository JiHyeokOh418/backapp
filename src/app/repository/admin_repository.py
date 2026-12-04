from datetime import datetime, timedelta, timezone
from fastapi import Depends
from sqlalchemy import select, insert, update, exists, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.postgresql import get_postgresql_db
from app.models.user_model import User
from app.models.hospital_model import Hospital
from app.models.doctor_profile_model import DoctorProfile
from app.models.hospital_owner_model import HospitalOwner
from app.models.suspension_model import Suspension
from app.models.member_action_log_model import MemberActionLog
from app.enums.admin_enum import (
    SuspensionTargetType, MemberActorType, MemberActionTargetType, MemberAction
)
from app.repository.active_condition import active_doctor_condition, hospital_suspended

KST = timezone(timedelta(hours=9)) # UTC+9

# 정지 대상 종류 -> 처리 기록 대상 종류
ACTION_TARGET = {
    SuspensionTargetType.DOCTOR: MemberActionTargetType.DOCTOR,
    SuspensionTargetType.HOSPITAL: MemberActionTargetType.HOSPITAL,
}


# 관리자 기능 DB 접근 (병원 목록, 정지·해제, 오너 재지정)
class AdminRepository:

    def __init__(self, db: AsyncSession):
        self.db = db


    # 관리자 처리 기록 1건 (commit은 호출한 함수에서)
    async def _log(self, actor_user_id: int, target_type: MemberActionTargetType, target_id: int,
                   action: MemberAction, reason: str | None, now: datetime) -> None:
        await self.db.execute(insert(MemberActionLog).values(
            actor_user_id=actor_user_id, actor_type=MemberActorType.ADMIN,
            target_type=target_type, target_id=target_id, action=action, reason=reason, created_at=now
        ))


    # 1. 회원 1명 (관리자 확인 C1)
    async def find_user(self, user_id: int) -> User | None:
        return await self.db.get(User, user_id)


    # 2. 활동 중인 오너의 병원 id (오너가 아니거나 정지·소속 없음이면 None) - get_hospital_owner
    async def find_active_owner_hospital_id(self, user_id: int) -> int | None:
        query = select(HospitalOwner.hospital_id).where(
            HospitalOwner.user_id == user_id,
            active_doctor_condition(HospitalOwner.user_id)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 병원 한 줄 조회 (C6 목록·C12 상세가 같이 쓴다)
    # - 행: hospital_id, name, address, owner_id, owner_name, doctor_count, is_suspended
    @staticmethod
    def _hospital_query():
        doctor_count = (
            select(func.count()).select_from(DoctorProfile)
            .where(DoctorProfile.hospital_id == Hospital.hospital_id)
            .scalar_subquery()
        )
        return (
            select(
                Hospital.hospital_id, Hospital.name, Hospital.address,
                HospitalOwner.user_id.label("owner_id"), User.name.label("owner_name"),
                doctor_count.label("doctor_count"), hospital_suspended(Hospital.hospital_id).label("is_suspended")
            )
            .outerjoin(HospitalOwner, HospitalOwner.hospital_id == Hospital.hospital_id)
            .outerjoin(User, User.id == HospitalOwner.user_id)
        )


    # 3. 병원 목록 (C6) -> (행 목록, 전체 개수)
    async def find_hospitals(
        self, keyword: str | None, suspended: bool | None, offset: int, limit: int
    ) -> tuple[list, int]:
        is_suspended = hospital_suspended(Hospital.hospital_id)

        conditions = []
        if keyword:
            conditions.append(Hospital.name.ilike(f"%{keyword}%"))
        if suspended is True:
            conditions.append(is_suspended)
        elif suspended is False:
            conditions.append(~is_suspended)

        total = (await self.db.execute(
            select(func.count()).select_from(Hospital).where(*conditions)
        )).scalar_one()

        query = (
            self._hospital_query()
            .where(*conditions)
            .order_by(Hospital.name, Hospital.hospital_id)
            .offset(offset)
            .limit(limit)
        )
        rows = (await self.db.execute(query)).mappings().all()
        return list(rows), total


    # 3-1. 병원 1곳 (C12) -> 행 (없으면 None)
    async def find_hospital(self, hospital_id: int):
        query = self._hospital_query().where(Hospital.hospital_id == hospital_id)
        return (await self.db.execute(query)).mappings().one_or_none()


    # 4. 병원이 있는지
    async def exists_hospital(self, hospital_id: int) -> bool:
        return (await self.db.execute(select(exists().where(Hospital.hospital_id == hospital_id)))).scalar()


    # 5. 의사 프로필 (정지 대상 확인·오너 재지정 소속 확인)
    async def find_doctor_profile(self, user_id: int) -> DoctorProfile | None:
        return await self.db.get(DoctorProfile, user_id)


    # 6. 활동 중인 의사인지 (프로필 있음 + 본인·병원 정지 없음)
    async def is_active_doctor(self, user_id: int) -> bool:
        return (await self.db.execute(select(active_doctor_condition(User.id)).where(User.id == user_id))).scalar() or False


    # 7. 정지 (한 트랜잭션: suspensions 1행 + 처리 기록 suspend)
    # - 이미 정지 중이면 부분 unique 인덱스 위반(IntegrityError) -> rollback 후 다시 던진다.
    async def create_suspension(
        self, target_type: SuspensionTargetType, target_id: int, reason: str, admin_id: int, actor_user_id: int
    ) -> Suspension:
        now = datetime.now(KST)
        try:
            suspension = (await self.db.execute(
                insert(Suspension)
                .values(target_type=target_type, target_id=target_id, reason=reason, created_by=admin_id, created_at=now)
                .returning(Suspension)
            )).scalar_one()
            await self._log(actor_user_id, ACTION_TARGET[target_type], target_id, MemberAction.SUSPEND, reason, now)
            await self.db.commit()
            return suspension
        except Exception:
            await self.db.rollback()
            raise


    # 8. 정지 해제 (한 트랜잭션: 진행 중 정지에 lifted_at·lifted_by + 처리 기록 resume)
    # - 정지 중이 아니면 None
    async def lift_suspension(
        self, target_type: SuspensionTargetType, target_id: int, admin_id: int, actor_user_id: int
    ) -> Suspension | None:
        now = datetime.now(KST)
        try:
            suspension = (await self.db.execute(
                update(Suspension)
                .where(
                    Suspension.target_type == target_type,
                    Suspension.target_id == target_id,
                    Suspension.lifted_at.is_(None)
                )
                .values(lifted_at=now, lifted_by=admin_id)
                .returning(Suspension)
            )).scalar_one_or_none()
            if suspension is None:
                await self.db.rollback()
                return None

            await self._log(actor_user_id, ACTION_TARGET[target_type], target_id, MemberAction.RESUME, None, now)
            await self.db.commit()
            return suspension
        except Exception:
            await self.db.rollback()
            raise


    # 9. 병원 오너 (없으면 None)
    async def find_owner(self, hospital_id: int) -> HospitalOwner | None:
        query = select(HospitalOwner).where(HospitalOwner.hospital_id == hospital_id)
        return (await self.db.execute(query)).scalar_one_or_none()


    # 10. 오너 지정·재지정 (한 트랜잭션: hospital_owners upsert + 처리 기록 assign_owner)
    # - 병원에 오너 행이 있으면 새 의사로 바꾸고, 없으면 만든다.
    # - 그 의사가 다른 병원의 오너면 user_id unique 위반(IntegrityError) -> rollback 후 다시 던진다.
    async def assign_owner(self, hospital_id: int, user_id: int, admin_id: int, actor_user_id: int) -> HospitalOwner:
        now = datetime.now(KST)
        query = pg_insert(HospitalOwner).values(
            hospital_id=hospital_id, user_id=user_id, assigned_by=admin_id, assigned_at=now
        )
        try:
            owner = (await self.db.execute(
                query.on_conflict_do_update(
                    index_elements=[HospitalOwner.hospital_id],
                    set_={"user_id": user_id, "assigned_by": admin_id, "assigned_at": now}
                ).returning(HospitalOwner)
                .execution_options(populate_existing=True)  # find_owner로 읽은 옛 값 대신 새 값
            )).scalar_one()
            await self._log(actor_user_id, MemberActionTargetType.HOSPITAL, hospital_id, MemberAction.ASSIGN_OWNER, None, now)
            await self.db.commit()
            return owner
        except Exception:
            await self.db.rollback()
            raise



# 주입 팩토리 메서드
def get_admin_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return AdminRepository(db)
