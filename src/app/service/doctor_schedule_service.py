from datetime import datetime
from fastapi import Depends, HTTPException, status
from app.repository.doctor_schedule_repository import (
    DoctorScheduleRepository,
    get_doctor_schedule_repository,
    DOCTOR_SCHEDULE_TYPES,
)
from app.models.schedule_model import Schedule
from app.schema.doctor_schedule_schema import (
    DoctorScheduleResponseDTO,
    DoctorScheduleCreateDTO,
    DoctorScheduleUpdateDTO,
)
from app.util.date_util import KST, kst_day_range, today_kst, month_range


# 내가 고칠 수 있는 일정인지 (임의 결정 D-39: 내가 등록, 예약과 무관, 상담·공지·검사)
def is_editable(schedule: Schedule, doctor_id: int) -> bool:
    return (
        schedule.created_by == doctor_id
        and schedule.appointment_id is None
        and schedule.schedule_type in DOCTOR_SCHEDULE_TYPES
    )


# 의사가 담당 환자에게 정기 상담·병원 공지·검사 일정을 등록·조회·수정·삭제 (일정-01·04, 결정-23)
class DoctorScheduleService:

    def __init__(self, repo: DoctorScheduleRepository):
        self.repo = repo


    # 담당 환자가 아니면 403
    async def _check_in_charge(self, doctor_id: int, patient_id: int) -> None:
        if not await self.repo.is_in_charge(doctor_id, patient_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="담당 환자가 아닙니다."
            )


    # 시각 확인: 끝 > 시작, 알림 < 시작, (시작을 정할 때) 시작 > 지금 (임의 결정 D-40)
    @staticmethod
    def _check_times(
        start_at: datetime, end_at: datetime | None, remind_at: datetime | None, check_future: bool
    ) -> None:
        if check_future and start_at <= datetime.now(KST):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="지난 시각으로는 일정을 등록할 수 없습니다."
            )

        if end_at is not None and end_at <= start_at:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="끝 시각은 시작 시각보다 뒤여야 합니다."
            )

        if remind_at is not None and remind_at >= start_at:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="알림 시각은 시작 시각보다 앞이어야 합니다."
            )


    # 고칠 수 있는 일정 가져오기 - 없으면 404, 내 일정이 아니거나 담당이 끝났으면 403
    async def _get_editable_schedule(self, doctor_id: int, schedule_id: int) -> Schedule:
        schedule = await self.repo.find_schedule(schedule_id)
        if not schedule:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="일정이 존재하지 않습니다."
            )

        if not is_editable(schedule, doctor_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="내가 등록한 상담·공지·검사 일정만 바꿀 수 있습니다."
            )

        await self._check_in_charge(doctor_id, schedule.user_id)
        return schedule


    # ORM -> DTO
    @staticmethod
    def _to_response(schedule: Schedule, doctor_id: int) -> DoctorScheduleResponseDTO:
        return DoctorScheduleResponseDTO(
            schedule_id=schedule.schedule_id,
            schedule_type=schedule.schedule_type,
            title=schedule.title,
            memo=schedule.memo,
            start_at=schedule.start_at,
            end_at=schedule.end_at,
            remind_at=schedule.remind_at,
            appointment_id=schedule.appointment_id,
            created_by=schedule.created_by,
            editable=is_editable(schedule, doctor_id)
        )


    # 1. 환자 일정 조회 (그 달, 상담·공지·검사만)
    async def get_patient_schedules(
        self, doctor_id: int, patient_id: int, month: str | None
    ) -> list[DoctorScheduleResponseDTO]:
        await self._check_in_charge(doctor_id, patient_id)

        first_day, next_day = month_range(month or today_kst().strftime("%Y-%m"))
        schedules = await self.repo.find_patient_schedules(
            patient_id, kst_day_range(first_day)[0], kst_day_range(next_day)[0]
        )
        return [self._to_response(s, doctor_id) for s in schedules]


    # 2. 일정 등록
    async def create_schedule(
        self, doctor_id: int, patient_id: int, request: DoctorScheduleCreateDTO
    ) -> DoctorScheduleResponseDTO:
        await self._check_in_charge(doctor_id, patient_id)
        self._check_times(request.start_at, request.end_at, request.remind_at, check_future=True)

        schedule_id = await self.repo.create_schedule(doctor_id, patient_id, request.model_dump())
        return self._to_response(await self.repo.find_schedule(schedule_id), doctor_id)


    # 3. 일정 수정 (보낸 값만, 바뀐 뒤의 시각으로 다시 확인)
    async def update_schedule(
        self, doctor_id: int, schedule_id: int, request: DoctorScheduleUpdateDTO
    ) -> DoctorScheduleResponseDTO:
        schedule = await self._get_editable_schedule(doctor_id, schedule_id)

        values = request.model_dump(exclude_unset=True)
        for required in ("schedule_type", "title", "start_at"):  # 필수 컬럼은 null로 지울 수 없다
            if required in values and values[required] is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{required}는 비울 수 없습니다."
                )

        # 시작 시각을 새로 보냈을 때만 "지난 시각" 검사 (지난 일정의 메모 수정은 허용)
        self._check_times(
            values.get("start_at", schedule.start_at),
            values.get("end_at", schedule.end_at),
            values.get("remind_at", schedule.remind_at),
            check_future="start_at" in values
        )

        if values:
            await self.repo.update_schedule(schedule_id, values)

        return self._to_response(await self.repo.find_schedule(schedule_id), doctor_id)


    # 4. 일정 삭제
    async def delete_schedule(self, doctor_id: int, schedule_id: int) -> None:
        await self._get_editable_schedule(doctor_id, schedule_id)
        await self.repo.delete_schedule(schedule_id)



# 레포지토리 주입 팩토리 함수
def get_doctor_schedule_service(repo: DoctorScheduleRepository = Depends(get_doctor_schedule_repository)):
    return DoctorScheduleService(repo)
