from datetime import datetime
from pydantic import Field
from app.enums.admin_enum import SuspensionTargetType
from app.schema.common_schema import BaseDTO


# 관리자 의존성(get_admin) 결과
class AdminClaimDTO(BaseDTO):
    admin_id: int
    user_id: int


# 병원 오너 의존성(get_hospital_owner) 결과
class HospitalOwnerClaimDTO(BaseDTO):
    user_id: int
    hospital_id: int


# C1 관리자 확인
class AdminMeResponseDTO(BaseDTO):
    admin_id: int
    user_id: int
    name: str | None = None
    email: str | None = None


# C6 병원 목록 1행
class AdminHospitalResponseDTO(BaseDTO):
    hospital_id: int
    name: str
    address: str | None = None
    owner_id: int | None = None
    owner_name: str | None = None
    doctor_count: int = 0  # 소속 의사 수 (doctor_profiles, 정지된 의사 포함)
    is_suspended: bool = False


# C7·C9 정지 요청
class SuspendRequestDTO(BaseDTO):
    reason: str = Field(min_length=1)


# C7~C10 정지·해제 응답
class SuspensionResponseDTO(BaseDTO):
    suspension_id: int
    target_type: SuspensionTargetType
    target_id: int
    reason: str
    created_at: datetime
    lifted_at: datetime | None = None


# C11 오너 재지정 요청
class OwnerAssignRequestDTO(BaseDTO):
    doctor_id: int


# C11 오너 재지정 응답
class OwnerAssignResponseDTO(BaseDTO):
    hospital_id: int
    owner_id: int
    assigned_at: datetime
