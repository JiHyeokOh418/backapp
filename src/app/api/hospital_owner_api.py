from fastapi import APIRouter, Depends, Query

from app.service.hospital_owner_service import HospitalOwnerService, get_hospital_owner_service
from app.dependencie.admin_dependency import get_hospital_owner
from app.enums.doctor_verification_enum import DoctorVerificationStatus
from app.schema.common_schema import ApiResponseDTO, PageRequestDTO, PageResponseDTO
from app.schema.admin_schema import HospitalOwnerClaimDTO
from app.schema.doctor_verification_schema import (
    DoctorVerificationRejectDTO,
    DoctorVerificationResponseDTO,
    VerificationDetailResponseDTO,
)
from app.schema.hospital_owner_schema import HospitalDoctorResponseDTO
from app.util.api_doc_util import error_example
from app.api.doctor_verification_api import NOT_FOUND, ALREADY_REVIEWED


# 병원 오너 (B1~B5) - main.py에서 prefix="/doctor", dependencies=SIGNUP_CONSENTS로 등록한다.
# - 권한은 모두 get_hospital_owner (활동 중인 의사 + hospital_owners). 아니면 403.
# - 소속 해제(leave)는 이번에 만들지 않는다.
router = APIRouter()

NOT_OWNER = error_example("병원 오너가 아님", "병원 오너만 사용할 수 있습니다.")


# B1. 자기 병원 소속 신청 목록 (일반 의사 신청만)
@router.get(
    "/hospital/verifications",
    summary="소속 신청 목록 (오너)",
    response_model=ApiResponseDTO[PageResponseDTO[DoctorVerificationResponseDTO]],
    responses={403: NOT_OWNER}
)
async def get_verifications(
    verification_status: DoctorVerificationStatus | None = Query(
        default=DoctorVerificationStatus.PENDING, alias="status", description="없으면 pending"
    ),
    page: PageRequestDTO = Depends(),
    owner: HospitalOwnerClaimDTO = Depends(get_hospital_owner),
    service: HospitalOwnerService = Depends(get_hospital_owner_service)
):
    verifications = await service.get_verifications(owner, verification_status, page.offset, page.limit)
    return ApiResponseDTO(success=True, message="소속 신청 목록 조회 완료", data=verifications)


# B2. 신청 상세 + 같은 회원의 이전 신청 (다른 병원 신청이면 404)
@router.get(
    "/hospital/verifications/{verification_id}",
    summary="소속 신청 상세 (오너)",
    response_model=ApiResponseDTO[VerificationDetailResponseDTO],
    responses={403: NOT_OWNER, 404: NOT_FOUND}
)
async def get_verification_detail(
    verification_id: int,
    owner: HospitalOwnerClaimDTO = Depends(get_hospital_owner),
    service: HospitalOwnerService = Depends(get_hospital_owner_service)
):
    detail = await service.get_verification_detail(owner, verification_id)
    return ApiResponseDTO(success=True, message="소속 신청 상세 조회 완료", data=detail)


# B3. 승인 -> 신청자 role=doctor, doctor_profiles 생성 (reviewed_by는 NULL, 처리자는 처리 기록에)
@router.post(
    "/hospital/verifications/{verification_id}/approve",
    summary="소속 승인 (오너)",
    response_model=ApiResponseDTO[DoctorVerificationResponseDTO],
    responses={403: NOT_OWNER, 404: NOT_FOUND, 409: ALREADY_REVIEWED}
)
async def approve(
    verification_id: int,
    owner: HospitalOwnerClaimDTO = Depends(get_hospital_owner),
    service: HospitalOwnerService = Depends(get_hospital_owner_service)
):
    approved = await service.approve(owner, verification_id)
    return ApiResponseDTO(success=True, message="소속 승인 완료 (신청자는 다시 로그인해야 합니다)", data=approved)


# B4. 반려 (사유 1자 이상)
@router.post(
    "/hospital/verifications/{verification_id}/reject",
    summary="소속 반려 (오너)",
    response_model=ApiResponseDTO[DoctorVerificationResponseDTO],
    responses={403: NOT_OWNER, 404: NOT_FOUND, 409: ALREADY_REVIEWED}
)
async def reject(
    verification_id: int,
    body: DoctorVerificationRejectDTO,
    owner: HospitalOwnerClaimDTO = Depends(get_hospital_owner),
    service: HospitalOwnerService = Depends(get_hospital_owner_service)
):
    rejected = await service.reject(owner, verification_id, body.reject_reason)
    return ApiResponseDTO(success=True, message="소속 반려 완료", data=rejected)


# B5. 소속 의사 목록
@router.get(
    "/hospital/doctors",
    summary="소속 의사 목록 (오너)",
    response_model=ApiResponseDTO[PageResponseDTO[HospitalDoctorResponseDTO]],
    responses={403: NOT_OWNER}
)
async def get_doctors(
    page: PageRequestDTO = Depends(),
    owner: HospitalOwnerClaimDTO = Depends(get_hospital_owner),
    service: HospitalOwnerService = Depends(get_hospital_owner_service)
):
    doctors = await service.get_doctors(owner, page.offset, page.limit)
    return ApiResponseDTO(success=True, message="소속 의사 목록 조회 완료", data=doctors)
