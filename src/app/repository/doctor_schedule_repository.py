from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from app.infrastructure.postgresql import get_postgresql_db
from fastapi import Depends

# 모델, ORM
from app.models.care_relation_model import CareRelation
from app.models.schedule_model import Schedule
from app.enums.schedule_enum import ScheduleType
from app.repository.doctor_repository import care_patient_ids
from sqlalchemy import select, insert, update, delete

KST = timezone(timedelta(hours=9)) # UTC+9

# 의사가 등록·조회하는 일정 종류 (결정-23)
DOCTOR_SCHEDULE_TYPES = (ScheduleType.COUNSELING, ScheduleType.NOTICE, ScheduleType.EXAM)


class DoctorScheduleRepository:

    # 생성자 주입
    def __init__(self, db: AsyncSession):
        self.db = db


    # 1. 지금 담당 중인 환자인지 (담당이 끝난 관계 제외)
    async def is_in_charge(self, doctor_id: int, patient_id: int) -> bool:
        query = care_patient_ids(doctor_id).where(CareRelation.patient_id == patient_id).limit(1)
        result = await self.db.execute(query)
        return result.scalar_one_or_none() is not None


    # 2. 환자의 상담·공지·검사 일정 (시작 시각 [start_at, end_at), 시작 시각순)
    # - 환자 개인 일정(personal)과 진료 예약 일정(appointment)은 넣지 않는다.
    async def find_patient_schedules(self, patient_id: int, start_at: datetime, end_at: datetime) -> list[Schedule]:
        query = (
            select(Schedule)
            .where(
                Schedule.user_id == patient_id,
                Schedule.schedule_type.in_(DOCTOR_SCHEDULE_TYPES),
                Schedule.start_at >= start_at,
                Schedule.start_at < end_at
            )
            .order_by(Schedule.start_at, Schedule.schedule_id)
        )

        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 3. 일정 1건
    # - populate_existing: 수정 직후 다시 조회할 때 DB 값으로 덮어쓴다.
    async def find_schedule(self, schedule_id: int) -> Schedule | None:
        query = (
            select(Schedule)
            .where(Schedule.schedule_id == schedule_id)
            .execution_options(populate_existing=True)
        )

        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 4. 일정 등록 (환자 캘린더에만 1건) -> 새 일정 id
    async def create_schedule(self, doctor_id: int, patient_id: int, values: dict) -> int:
        result = await self.db.execute(
            insert(Schedule)
            .values(
                user_id=patient_id,
                created_by=doctor_id,
                appointment_id=None,
                created_at=datetime.now(KST),
                **values
            )
            .returning(Schedule.schedule_id)
        )
        schedule_id = result.scalar_one()
        await self.db.commit()
        return schedule_id


    # 5. 일정 수정 (권한 확인은 서비스에서)
    async def update_schedule(self, schedule_id: int, values: dict) -> None:
        await self.db.execute(
            update(Schedule)
            .where(Schedule.schedule_id == schedule_id)
            .values(**values, updated_at=datetime.now(KST))
        )
        await self.db.commit()


    # 6. 일정 삭제 (실제 삭제, schedules에 deleted_at 없음)
    async def delete_schedule(self, schedule_id: int) -> None:
        await self.db.execute(delete(Schedule).where(Schedule.schedule_id == schedule_id))
        await self.db.commit()



# 주입 팩토리 메서드
def get_doctor_schedule_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return DoctorScheduleRepository(db)
