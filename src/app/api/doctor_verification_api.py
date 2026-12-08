from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from app.service.doctor_verification_service import (
    get_doctor_verification_service, DoctorVerificationService
)
from app.enums.doctor_verification_enum import DoctorVerificationStatus, VerificationFileKind
from app.enums.admin_enum import VerificationRequestType
from app.schema.user_schema import UserClaimDTO
from app.schema.doctor_verification_schema import (
    HospitalResponseDTO,
    DoctorVerificationCreateDTO,
    DoctorVerificationRejectDTO,
    DoctorVerificationResponseDTO,
    MyVerificationResponseDTO,
    VerificationDetailResponseDTO,
)
from app.schema.s3_schema import FileUploadResponseDTO
from app.schema.common_schema import ApiResponseDTO
from app.dependencie.auth_dependency import get_current_user
from app.dependencie.consent_dependency import require_signup_consents


# 의사 회원가입(승인 신청) - D-03, D-04
# - 승인 전에는 role이 patient라 get_current_doctor가 아닌 get_current_user로 받는다.
# - main.py에서 prefix="/doctor"로 등록한다.
router = APIRouter()

# 관리자 승인·반려 - main.py에서 prefix="/admin"으로 등록한다.
admin_router = APIRouter()


# Swagger 문서용 공통 에러 응답
def error_example(description: str, detail: str) -> dict:
    return {
        "description": description,
        "content": {"application/json": {"example": {"detail": detail}}}
    }

NOT_ADMIN = error_example("관리자가 아님", "관리자만 사용할 수 있습니다.")
NOT_FOUND = error_example("신청이 없음", "신청이 존재하지 않습니다.")
ALREADY_REVIEWED = error_example("이미 승인·반려된 신청", "이미 처리된 신청입니다.")


# 병원 검색 (D-03 소속 병원 선택)
@router.get(
    "/hospitals",
    summary="병원 검색",
    response_model=ApiResponseDTO[list[HospitalResponseDTO]]
)
async def search_hospitals(
    q: str = Query(min_length=1, max_length=100, description="병원 이름 검색어"),
    limit: int = Query(default=20, ge=1, le=50),
    current_user: UserClaimDTO = Depends(get_current_user),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    hospitals = await service.search_hospitals(q, limit)

    return ApiResponseDTO(
        success=True,
        message="병원 검색 완료",
        data=hospitals
    )


# 의사 승인 신청 (D-03)
# - 가입 필수 동의를 마친 회원만 신청할 수 있다. (require_signup_consents)
# - licenseConsent(의사 면허 정보 수집·이용 동의)가 true여야 한다. 신청과 함께 동의 기록이 저장된다.
@router.post(
    "/verifications",
    summary="의사 승인 신청",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiResponseDTO[DoctorVerificationResponseDTO],
    responses={
        400: error_example(
            "의사 면허 정보 동의 없음 / 서류 키가 내 업로드 키가 아님(\"파일을 다시 올려 주세요.\")",
            "의사 면허 정보 수집·이용 동의가 필요합니다."
        ),
        403: error_example("가입 필수 동의 없음", "CONSENT_REQUIRED 필수 동의가 필요합니다."),
        404: error_example("병원이 없음", "병원이 존재하지 않습니다."),
        409: error_example("이미 의사이거나 대기 중인 신청이 있음", "승인 대기 중인 신청이 이미 있습니다.")
    }
)
async def apply(
    verification: DoctorVerificationCreateDTO,
    current_user: UserClaimDTO = Depends(require_signup_consents),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    created = await service.apply(current_user, verification)

    return ApiResponseDTO(
        success=True,
        message="의사 승인 신청 완료",
        data=created
    )


# 승인 대기 중 신청 수정 (D-04 "신청 수정")
# - 요청 본문은 신청과 같다. 신청 종류(requestType)는 바꿀 수 없다 (400).
# - 동의 기록은 다시 저장하지 않는다. licenseConsent는 신청과 같게 true여야 한다.
@router.put(
    "/verifications/me",
    summary="승인 대기 중인 내 신청 수정",
    response_model=ApiResponseDTO[DoctorVerificationResponseDTO],
    responses={
        400: error_example("신청 종류 변경 / 동의 없음 / 서류 키 오류", "신청 종류는 바꿀 수 없습니다."),
        403: error_example("가입 필수 동의 없음", "CONSENT_REQUIRED 필수 동의가 필요합니다."),
        404: error_example("신청 없음 / 병원 없음", "신청이 존재하지 않습니다."),
        409: error_example("대기 중이 아님 / 이미 오너가 있는 병원", "승인 대기 중인 신청만 수정할 수 있습니다.")
    }
)
async def update_my_verification(
    verification: DoctorVerificationCreateDTO,
    current_user: UserClaimDTO = Depends(require_signup_consents),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    updated = await service.update_pending(current_user, verification)

    return ApiResponseDTO(
        success=True,
        message="신청 수정 완료",
        data=updated
    )


# 서류 업로드 (D-03) -> 받은 fileKey를 승인 신청의 licenseFileUrl·employmentFileUrl로 보낸다.
# - multipart/form-data: file(파일 1개), kind(license | employment)
# - JPG·PNG·PDF, 10MB 이하. 승인 신청과 같게 가입 필수 동의를 마친 회원만 (신청 전이라 role은 patient)
@router.post(
    "/verifications/files",
    summary="의사 승인 서류 업로드",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiResponseDTO[FileUploadResponseDTO],
    responses={
        400: error_example("빈 파일", "빈 파일은 올릴 수 없습니다."),
        403: error_example("가입 필수 동의 없음", "CONSENT_REQUIRED 필수 동의가 필요합니다."),
        413: error_example("10MB 초과", "파일은 10MB 이하만 올릴 수 있습니다."),
        415: error_example("JPG·PNG·PDF가 아님", "JPG, PNG, PDF 파일만 올릴 수 있습니다."),
        502: error_example("S3 저장 실패", "파일을 저장하지 못했습니다.")
    }
)
async def upload_file(
    file: UploadFile = File(description="면허증·재직증명서 (JPG·PNG·PDF, 10MB 이하)"),
    kind: VerificationFileKind = Form(description="license(면허증) | employment(재직증명서)"),
    current_user: UserClaimDTO = Depends(require_signup_consents),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    uploaded = await service.upload_file(current_user.id, kind, file)

    return ApiResponseDTO(
        success=True,
        message="서류 업로드 완료",
        data=uploaded
    )


# 내 신청 상태 (D-04)
# - verification이 null이면 신청 전 -> D-03
# - reloginRequired가 true면 승인됨 -> 로그아웃 후 다시 로그인하도록 안내
@router.get(
    "/verifications/me",
    summary="내 의사 승인 신청 상태",
    response_model=ApiResponseDTO[MyVerificationResponseDTO]
)
async def get_my_verification(
    current_user: UserClaimDTO = Depends(get_current_user),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    my_verification = await service.get_my_verification(current_user)

    return ApiResponseDTO(
        success=True,
        message="신청 상태 조회 완료",
        data=my_verification
    )


# 신청 목록 (관리자)
# - requestType(owner·doctor), q(병원 이름 부분 일치)는 선택값. 안 주면 전체 (응답은 배열 그대로)
@admin_router.get(
    "/doctor-verifications",
    summary="의사 승인 신청 목록",
    response_model=ApiResponseDTO[list[DoctorVerificationResponseDTO]],
    responses={403: NOT_ADMIN}
)
async def get_verifications(
    verification_status: DoctorVerificationStatus | None = Query(
        default=DoctorVerificationStatus.PENDING, alias="status", description="없으면 pending"
    ),
    request_type: VerificationRequestType | None = Query(default=None, alias="requestType", description="없으면 전체"),
    q: str | None = Query(default=None, max_length=100, description="병원 이름 검색어"),
    current_user: UserClaimDTO = Depends(get_current_user),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    verifications = await service.get_verifications(current_user.id, verification_status, request_type, q)

    return ApiResponseDTO(
        success=True,
        message="신청 목록 조회 완료",
        data=verifications
    )


# 신청 상세 (관리자) -> 신청 + 같은 회원의 이전 신청(history) + 병원 정보
@admin_router.get(
    "/doctor-verifications/{verification_id}",
    summary="의사 승인 신청 상세",
    response_model=ApiResponseDTO[VerificationDetailResponseDTO],
    responses={403: NOT_ADMIN, 404: NOT_FOUND}
)
async def get_verification_detail(
    verification_id: int,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    detail = await service.get_verification_detail(current_user.id, verification_id)

    return ApiResponseDTO(
        success=True,
        message="신청 상세 조회 완료",
        data=detail
    )


# 승인 (관리자) -> 신청자 role=doctor, doctor_profiles 생성
# - 오너 신청이면 hospital_owners도 만든다 (이미 오너가 있으면 409).
# - 신청자는 다시 로그인해야 의사 기능을 쓸 수 있다.
@admin_router.post(
    "/doctor-verifications/{verification_id}/approve",
    summary="의사 승인",
    response_model=ApiResponseDTO[DoctorVerificationResponseDTO],
    responses={403: NOT_ADMIN, 404: NOT_FOUND, 409: ALREADY_REVIEWED}
)
async def approve(
    verification_id: int,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    approved = await service.approve(current_user.id, verification_id)

    return ApiResponseDTO(
        success=True,
        message="의사 승인 완료 (신청자는 다시 로그인해야 합니다)",
        data=approved
    )


# 반려 (관리자)
@admin_router.post(
    "/doctor-verifications/{verification_id}/reject",
    summary="의사 승인 반려",
    response_model=ApiResponseDTO[DoctorVerificationResponseDTO],
    responses={403: NOT_ADMIN, 404: NOT_FOUND, 409: ALREADY_REVIEWED}
)
async def reject(
    verification_id: int,
    body: DoctorVerificationRejectDTO,
    current_user: UserClaimDTO = Depends(get_current_user),
    service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    rejected = await service.reject(current_user.id, verification_id, body.reject_reason)

    return ApiResponseDTO(
        success=True,
        message="의사 승인 반려 완료",
        data=rejected
    )
