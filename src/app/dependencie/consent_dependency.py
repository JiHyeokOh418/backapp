from fastapi import Request, HTTPException, status, Depends

from app.schema.user_schema import UserClaimDTO
from app.enums.consent_enum import ConsentType
from app.service.auth_service import AuthService, get_auth_service
from app.service.consent_service import ConsentService, get_consent_service, CONSENT_POLICIES
from app.dependencie.auth_dependency import get_current_user, get_access_token_from_request


# 1. 로그인했으면 user_claims, 아니면 None (로그인이 필요 없는 API에서 역할별 안내를 할 때)
# - 토큰(쿠키 또는 Bearer 헤더)이 없거나, 로그아웃·만료·위조된 토큰이면 None
async def get_optional_user(
    request: Request,
    auth_service: AuthService = Depends(get_auth_service)
) -> UserClaimDTO | None:
    if not get_access_token_from_request(request):
        return None

    try:
        return await get_current_user(request, auth_service)
    except HTTPException:
        return None


# 2. 가입 필수 동의 확인: get_current_user + 역할별 필수 동의를 모두 마쳤는지 -> 아니면 403
# - main.py의 include_router(dependencies=[...])로 회원 기능 라우터 전체에 건다.
# - role은 DB에서 조회한다. (JWT의 role은 오래됐을 수 있다)
# - 프론트는 detail이 CONSENT_REQUIRED로 시작하면 동의 화면(GET /consents/me)으로 보낸다.
async def require_signup_consents(
    current_user: UserClaimDTO = Depends(get_current_user),
    consent_service: ConsentService = Depends(get_consent_service)
) -> UserClaimDTO:
    my_consents = await consent_service.get_my_consents(current_user.id)

    if not my_consents.required_completed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CONSENT_REQUIRED 필수 동의가 필요합니다."
        )

    return current_user


# 3. 기능별 선택 동의 확인: 가입 필수 동의 + types 항목에 모두 동의했는지 -> 아니면 403
# - 사용: @router.post(..., dependencies=[Depends(require_consents(ConsentType.AI_ANALYSIS, ...))])
# - require_signup_consents는 같은 요청 안에서 한 번만 실행된다. (라우터에 걸린 것과 FastAPI가 결과를 공유)
def require_consents(*types: ConsentType):
    async def checker(
        current_user: UserClaimDTO = Depends(require_signup_consents),
        consent_service: ConsentService = Depends(get_consent_service)
    ) -> UserClaimDTO:
        if not await consent_service.has_consents(current_user.id, *types):
            titles = ", ".join(CONSENT_POLICIES[consent_type]["title"] for consent_type in types)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"CONSENT_REQUIRED {titles} 동의가 필요합니다."
            )

        return current_user

    return checker
