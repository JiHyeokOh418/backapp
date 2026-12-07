from datetime import datetime
from pydantic import Field
from app.enums.doctor_verification_enum import DoctorVerificationStatus
from app.enums.admin_enum import VerificationRequestType
from app.schema.common_schema import BaseDTO


# 병원 검색 결과 (D-03 소속 병원 선택)
class HospitalResponseDTO(BaseDTO):
    hospital_id: int
    name: str
    address: str | None = None
    sido: str | None = None
    sigungu: str | None = None
    has_owner: bool = False  # 오너가 있는 병원인지 (hospital_owners)


# 의사 승인 신청 (D-03)
# - license_file_url(필수), employment_file_url: POST /doctor/verifications/files가 준 S3 키(fileKey).
#   내 키(verifications/{user_id}/license|employment/...)가 아니면 400 "파일을 다시 올려 주세요."
# - license_consent: 의사 면허 정보 수집·이용 동의 (true가 아니면 400). doctor_verifications 컬럼이 아니라
#   user_consents에 DOCTOR_LICENSE 행으로 기록한다.
class DoctorVerificationCreateDTO(BaseDTO):
    hospital_id: int
    license_number: str = Field(min_length=1, max_length=50)
    specialty: str | None = Field(default=None, max_length=50)
    license_file_url: str = Field(min_length=1, max_length=500)
    license_consent: bool = False
    # 오너 신청 (기본 doctor: 기존 요청 본문 그대로 동작)
    # - owner면 employment_file_url(재직증명서)이 필수다 (없으면 400). doctor 신청이면 무시한다.
    request_type: VerificationRequestType = VerificationRequestType.DOCTOR
    employment_file_url: str | None = Field(default=None, max_length=500)


# 반려 요청 (관리자)
class DoctorVerificationRejectDTO(BaseDTO):
    reject_reason: str = Field(min_length=1)


# 신청 응답
class DoctorVerificationResponseDTO(BaseDTO):
    id: int
    user_id: int
    user_name: str | None = None
    user_email: str | None = None
    hospital_id: int
    hospital_name: str | None = None
    request_type: VerificationRequestType = VerificationRequestType.DOCTOR  # owner_applications 행이 있으면 owner
    license_number: str
    specialty: str | None = None
    license_file_url: str | None = None
    employment_file_url: str | None = None  # 오너 신청일 때만 값이 있다
    status: DoctorVerificationStatus
    reject_reason: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime


# 내 신청 상태 (D-04)
# - verification: 신청한 적이 없으면 null -> 프론트는 D-03(신청 화면)으로
# - relogin_required: 승인됐지만 지금 토큰의 role이 아직 patient -> POST /auth/refresh로 재발급하면 반영된다 (다시 로그인해도 된다)
class MyVerificationResponseDTO(BaseDTO):
    verification: DoctorVerificationResponseDTO | None = None
    relogin_required: bool = False
    hospital_has_owner: bool = False  # 신청한 병원에 오너가 있는지 (없으면 "이 병원은 아직 오너가 없습니다" 안내)


# 신청 상세의 병원 정보 (관리자)
class VerificationHospitalDTO(BaseDTO):
    hospital_id: int
    name: str
    address: str | None = None
    owner_id: int | None = None  # 오너 회원 id (없으면 null)


# 신청 상세 (관리자 C3, 오너 B2)
# - history: 같은 회원의 다른 신청 (최근 신청부터)
# - *_file_view_url: 서류 보기용 S3 서명 URL (10분). 업로드 API 전의 예전 데이터(파일 이름만)·버킷 미설정이면 null
# - hospital: 관리자 상세에서만 채운다
class VerificationDetailResponseDTO(BaseDTO):
    verification: DoctorVerificationResponseDTO
    license_file_view_url: str | None = None
    employment_file_view_url: str | None = None
    history: list[DoctorVerificationResponseDTO] = []
    hospital: VerificationHospitalDTO | None = None
