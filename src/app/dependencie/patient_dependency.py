from fastapi import Depends, HTTPException, status

from app.schema.user_schema import UserClaimDTO
from app.enums.user_enum import UserRole, UserSignupChannel
from app.dependencie.consent_dependency import require_signup_consents
from app.repository.user_repository import UserRepository, get_user_repository


# 환자 앱 계정 전용 API: 필수 동의 + DB 기준 role=patient이고 앱으로 가입한 회원
# - 웹 계정(승인 전 의사 신청자, 관리자)은 role이 patient여도 막는다.
async def require_app_patient(
    current_user: UserClaimDTO = Depends(require_signup_consents),
    user_repo: UserRepository = Depends(get_user_repository),
) -> UserClaimDTO:
    user = await user_repo.find_user_by_id(current_user.id)
    if not user or user.role != UserRole.PATIENT or user.signup_channel != UserSignupChannel.APP:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="PATIENT_ONLY 환자 앱 계정만 사용할 수 있습니다."
        )
    return current_user