from fastapi import Depends, HTTPException, status

from app.schema.user_schema import UserClaimDTO
from app.schema.admin_schema import AdminClaimDTO, HospitalOwnerClaimDTO
from app.dependencie.auth_dependency import get_current_user, get_current_doctor
from app.repository.doctor_verification_repository import (
    DoctorVerificationRepository, get_doctor_verification_repository
)
from app.repository.admin_repository import AdminRepository, get_admin_repository


# 1. 플랫폼 관리자: get_current_user + admins에 그 회원이 있는지 -> 아니면 403
# - 토큰(UserClaimDTO)에는 관리자 여부가 없어서 매 요청 DB(admins)로 확인한다.
async def get_admin(
    current_user: UserClaimDTO = Depends(get_current_user),
    repo: DoctorVerificationRepository = Depends(get_doctor_verification_repository)
) -> AdminClaimDTO:
    admin_id = await repo.find_admin_id(current_user.id)

    if admin_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="관리자만 사용할 수 있습니다."
        )

    return AdminClaimDTO(admin_id=admin_id, user_id=current_user.id)


# 2. 병원 오너: get_current_doctor + hospital_owners에 그 회원이 있고 활동 중(프로필 있음, 본인·병원 정지 없음) -> 아니면 403
# - 정지된 의사는 get_current_doctor에서 먼저 403 DOCTOR_SUSPENDED가 난다. 아래 조회의 정지 조건은 그대로 둔다.
async def get_hospital_owner(
    current_user: UserClaimDTO = Depends(get_current_doctor),
    repo: AdminRepository = Depends(get_admin_repository)
) -> HospitalOwnerClaimDTO:
    hospital_id = await repo.find_active_owner_hospital_id(current_user.id)

    if hospital_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="병원 오너만 사용할 수 있습니다."
        )

    return HospitalOwnerClaimDTO(user_id=current_user.id, hospital_id=hospital_id)
