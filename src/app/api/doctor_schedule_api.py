from fastapi import APIRouter, Depends, Query, status
from app.service.doctor_schedule_service import get_doctor_schedule_service, DoctorScheduleService
from app.schema.user_schema import UserClaimDTO
from app.schema.doctor_schedule_schema import (
    DoctorScheduleResponseDTO,
    DoctorScheduleCreateDTO,
    DoctorScheduleUpdateDTO,
)
from app.schema.common_schema import ApiResponseDTO
from app.dependencie.auth_dependency import get_current_doctor
from app.util.api_doc_util import error_example
from app.api.doctor_api import NOT_IN_CHARGE, MONTH_PATTERN


# 의사가 담당 환자에게 정기 상담·병원 공지·검사 일정 등록 (일정-01·04, 결정-23)
# - main.py에서 prefix="/doctor"로 등록한다.
# - 환자 캘린더에만 1건 생기고, 환자 화면에서는 editable=false로 보인다.
# - 진료 예약 일정은 예약 API(/doctor/appointments)가 만든다.
router = APIRouter()

SCHEDULE_NOT_FOUND = error_example("일정 없음", "일정이 존재하지 않습니다.")
NOT_EDITABLE = error_example(
    "내가 등록한 일정이 아니거나 예약 일정이거나 담당 환자가 아님",
    "내가 등록한 상담·공지·검사 일정만 바꿀 수 있습니다."
)
BAD_TIME = error_example("시각 오류 (지난 시각, 끝 <= 시작, 알림 >= 시작)", "끝 시각은 시작 시각보다 뒤여야 합니다.")


# 1. 환자 일정 조회
@router.get(
    "/patients/{patient_id}/schedules",
    summary="환자의 정기 상담·병원 공지·검사 일정 (월별, 개인 일정 제외)",
    response_model=ApiResponseDTO[list[DoctorScheduleResponseDTO]],
    responses={403: NOT_IN_CHARGE}
)
async def get_patient_schedules(
    patient_id: int,
    month: str | None = Query(default=None, pattern=MONTH_PATTERN, description="YYYY-MM (없으면 이번 달)"),
    current_doctor: UserClaimDTO = Depends(get_current_doctor),
    service: DoctorScheduleService = Depends(get_doctor_schedule_service)
):
    schedules = await service.get_patient_schedules(current_doctor.id, patient_id, month)

    return ApiResponseDTO(
        success=True,
        message="환자 일정 조회 완료",
        data=schedules
    )


# 2. 일정 등록
@router.post(
    "/patients/{patient_id}/schedules",
    summary="정기 상담·병원 공지·검사 일정 등록",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiResponseDTO[DoctorScheduleResponseDTO],
    responses={400: BAD_TIME, 403: NOT_IN_CHARGE}
)
async def create_schedule(
    patient_id: int,
    request: DoctorScheduleCreateDTO,
    current_doctor: UserClaimDTO = Depends(get_current_doctor),
    service: DoctorScheduleService = Depends(get_doctor_schedule_service)
):
    schedule = await service.create_schedule(current_doctor.id, patient_id, request)

    return ApiResponseDTO(
        success=True,
        message="일정 등록 완료",
        data=schedule
    )


# 3. 일정 수정 (보낸 값만 수정)
@router.put(
    "/schedules/{schedule_id}",
    summary="정기 상담·병원 공지·검사 일정 수정",
    response_model=ApiResponseDTO[DoctorScheduleResponseDTO],
    responses={400: BAD_TIME, 403: NOT_EDITABLE, 404: SCHEDULE_NOT_FOUND}
)
async def update_schedule(
    schedule_id: int,
    request: DoctorScheduleUpdateDTO,
    current_doctor: UserClaimDTO = Depends(get_current_doctor),
    service: DoctorScheduleService = Depends(get_doctor_schedule_service)
):
    schedule = await service.update_schedule(current_doctor.id, schedule_id, request)

    return ApiResponseDTO(
        success=True,
        message="일정 수정 완료",
        data=schedule
    )


# 4. 일정 삭제
@router.delete(
    "/schedules/{schedule_id}",
    summary="정기 상담·병원 공지·검사 일정 삭제",
    response_model=ApiResponseDTO,
    responses={403: NOT_EDITABLE, 404: SCHEDULE_NOT_FOUND}
)
async def delete_schedule(
    schedule_id: int,
    current_doctor: UserClaimDTO = Depends(get_current_doctor),
    service: DoctorScheduleService = Depends(get_doctor_schedule_service)
):
    await service.delete_schedule(current_doctor.id, schedule_id)

    return ApiResponseDTO(
        success=True,
        message="일정 삭제 완료"
    )
