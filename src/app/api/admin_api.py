from fastapi import APIRouter, Depends, Query

from app.service.admin_service import AdminService, get_admin_service
from app.dependencie.admin_dependency import get_admin
from app.enums.admin_enum import SuspensionTargetType
from app.schema.common_schema import ApiResponseDTO, PageRequestDTO, PageResponseDTO
from app.schema.admin_schema import (
    AdminClaimDTO,
    AdminMeResponseDTO,
    AdminHospitalResponseDTO,
    SuspendRequestDTO,
    SuspensionResponseDTO,
    OwnerAssignRequestDTO,
    OwnerAssignResponseDTO,
)
from app.schema.hospital_owner_schema import HospitalDoctorResponseDTO
from app.util.api_doc_util import error_example
from app.api.doctor_verification_api import NOT_ADMIN


# 플랫폼 관리자 (C1, C6~C13) - main.py에서 prefix="/admin"으로 등록한다.
# - 의사 승인 신청 관련 /admin/doctor-verifications/*는 doctor_verification_api.admin_router에 있다.
# - 정지는 기록·조회만 한다. /doctor/*와 매칭을 막는 연결은 협의 후 별도 작업이다.
router = APIRouter()

HOSPITAL_NOT_FOUND = error_example("병원이 없음", "병원이 존재하지 않습니다.")
DOCTOR_NOT_FOUND = error_example("의사가 아님", "의사가 존재하지 않습니다.")
ALREADY_SUSPENDED = error_example("이미 정지 중", "이미 정지 중입니다.")
NOT_SUSPENDED = error_example("정지 중이 아님", "정지 중이 아닙니다.")


# C1. 관리자 확인 (관리자 웹에 들어갈 때)
@router.get(
    "/me",
    summary="관리자 확인",
    response_model=ApiResponseDTO[AdminMeResponseDTO],
    responses={403: NOT_ADMIN}
)
async def get_me(
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    return ApiResponseDTO(success=True, message="관리자 확인 완료", data=await service.get_me(admin))


# C6. 병원 목록
@router.get(
    "/hospitals",
    summary="병원 목록 (관리자)",
    response_model=ApiResponseDTO[PageResponseDTO[AdminHospitalResponseDTO]],
    responses={403: NOT_ADMIN}
)
async def get_hospitals(
    q: str | None = Query(default=None, max_length=100, description="병원 이름 검색어"),
    suspended: bool | None = Query(default=None, description="true: 정지된 병원만, false: 정지 안 된 병원만, 없으면 전체"),
    page: PageRequestDTO = Depends(),
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    hospitals = await service.get_hospitals(q, suspended, page.offset, page.limit)
    return ApiResponseDTO(success=True, message="병원 목록 조회 완료", data=hospitals)


# C12. 병원 상세 (C6 목록의 한 줄과 같은 값)
@router.get(
    "/hospitals/{hospital_id}",
    summary="병원 상세 (관리자)",
    response_model=ApiResponseDTO[AdminHospitalResponseDTO],
    responses={403: NOT_ADMIN, 404: HOSPITAL_NOT_FOUND}
)
async def get_hospital(
    hospital_id: int,
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    return ApiResponseDTO(success=True, message="병원 상세 조회 완료", data=await service.get_hospital(hospital_id))


# C13. 병원 소속 의사 목록 (오너용 B5와 같은 항목·순서, 정지된 병원도 조회)
# - doctorId(users.id)는 C9·C10 의사 정지·해제, C11 오너 재지정의 doctorId로 그대로 쓴다.
@router.get(
    "/hospitals/{hospital_id}/doctors",
    summary="병원 소속 의사 목록 (관리자)",
    response_model=ApiResponseDTO[PageResponseDTO[HospitalDoctorResponseDTO]],
    responses={403: NOT_ADMIN, 404: HOSPITAL_NOT_FOUND}
)
async def get_hospital_doctors(
    hospital_id: int,
    page: PageRequestDTO = Depends(),
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    doctors = await service.get_hospital_doctors(hospital_id, page.offset, page.limit)
    return ApiResponseDTO(success=True, message="병원 소속 의사 목록 조회 완료", data=doctors)


# C7. 병원 정지
@router.post(
    "/hospitals/{hospital_id}/suspend",
    summary="병원 정지",
    response_model=ApiResponseDTO[SuspensionResponseDTO],
    responses={403: NOT_ADMIN, 404: HOSPITAL_NOT_FOUND, 409: ALREADY_SUSPENDED}
)
async def suspend_hospital(
    hospital_id: int,
    body: SuspendRequestDTO,
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    suspension = await service.suspend(admin, SuspensionTargetType.HOSPITAL, hospital_id, body.reason)
    return ApiResponseDTO(success=True, message="병원 정지 완료", data=suspension)


# C8. 병원 정지 해제
@router.post(
    "/hospitals/{hospital_id}/resume",
    summary="병원 정지 해제",
    response_model=ApiResponseDTO[SuspensionResponseDTO],
    responses={403: NOT_ADMIN, 404: HOSPITAL_NOT_FOUND, 409: NOT_SUSPENDED}
)
async def resume_hospital(
    hospital_id: int,
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    suspension = await service.resume(admin, SuspensionTargetType.HOSPITAL, hospital_id)
    return ApiResponseDTO(success=True, message="병원 정지 해제 완료", data=suspension)


# C9. 의사 정지 (doctorId = 의사 회원 id, doctor_profiles가 있어야 한다)
@router.post(
    "/doctors/{doctor_id}/suspend",
    summary="의사 정지",
    response_model=ApiResponseDTO[SuspensionResponseDTO],
    responses={403: NOT_ADMIN, 404: DOCTOR_NOT_FOUND, 409: ALREADY_SUSPENDED}
)
async def suspend_doctor(
    doctor_id: int,
    body: SuspendRequestDTO,
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    suspension = await service.suspend(admin, SuspensionTargetType.DOCTOR, doctor_id, body.reason)
    return ApiResponseDTO(success=True, message="의사 정지 완료", data=suspension)


# C10. 의사 정지 해제
@router.post(
    "/doctors/{doctor_id}/resume",
    summary="의사 정지 해제",
    response_model=ApiResponseDTO[SuspensionResponseDTO],
    responses={403: NOT_ADMIN, 404: DOCTOR_NOT_FOUND, 409: NOT_SUSPENDED}
)
async def resume_doctor(
    doctor_id: int,
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    suspension = await service.resume(admin, SuspensionTargetType.DOCTOR, doctor_id)
    return ApiResponseDTO(success=True, message="의사 정지 해제 완료", data=suspension)


# C11. 오너 재지정 (같은 병원 소속의 활동 중인 의사로)
@router.put(
    "/hospitals/{hospital_id}/owner",
    summary="병원 오너 재지정",
    response_model=ApiResponseDTO[OwnerAssignResponseDTO],
    responses={
        400: error_example("그 병원 소속 의사가 아님", "그 병원 소속 의사가 아닙니다."),
        403: NOT_ADMIN,
        404: HOSPITAL_NOT_FOUND,
        409: error_example("다른 병원의 오너", "다른 병원의 오너인 의사입니다.")
    }
)
async def assign_owner(
    hospital_id: int,
    body: OwnerAssignRequestDTO,
    admin: AdminClaimDTO = Depends(get_admin),
    service: AdminService = Depends(get_admin_service)
):
    owner = await service.assign_owner(admin, hospital_id, body.doctor_id)
    return ApiResponseDTO(success=True, message="병원 오너 지정 완료", data=owner)
