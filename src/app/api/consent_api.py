from fastapi import APIRouter, Depends
from app.service.consent_service import get_consent_service, ConsentService
from app.schema.user_schema import UserClaimDTO
from app.schema.consent_schema import (
    ConsentPolicyResponseDTO,
    MyConsentsResponseDTO,
    ConsentUpdateRequestDTO,
)
from app.schema.common_schema import ApiResponseDTO
from app.dependencie.auth_dependency import get_current_user
from app.dependencie.consent_dependency import get_optional_user


# 회원가입 정보제공 동의 (약관·개인정보·민감정보)
# - 소셜 콜백에서 회원이 만들어진 뒤 프론트가 동의 화면을 띄워 이 API로 동의를 받는다.
# - 민감정보는 다른 동의와 별도로 받아야 하므로 "전체 동의" 일괄 API는 두지 않는다. (항목마다 따로 보낸다)
# - main.py에서 prefix="/consents"로 등록한다. 동의 전에도 써야 하므로 require_signup_consents를 걸지 않는다.
router = APIRouter()


# Swagger 문서용 공통 에러 응답
def error_example(description: str, detail: str) -> dict:
    return {
        "description": description,
        "content": {"application/json": {"example": {"detail": detail}}}
    }

UNAUTHORIZED = error_example("로그인하지 않았거나 토큰이 만료됨", "get_current_user 로그인 세션이 만료되었습니다.")


# 동의 항목 목록 (로그인 불필요)
# - 로그인했으면 내 역할 기준, 아니면 환자 기준으로 isRequired를 채운다.
# - 의사 면허 정보(doctor_license)는 의사 승인 신청에서 받으므로 목록에 없다.
@router.get(
    "/policies",
    summary="동의 항목 목록",
    response_model=ApiResponseDTO[list[ConsentPolicyResponseDTO]]
)
async def get_policies(
    current_user: UserClaimDTO | None = Depends(get_optional_user),
    consent_service: ConsentService = Depends(get_consent_service)
):
    policies = consent_service.get_policies(current_user.role if current_user else None)

    return ApiResponseDTO(
        success=True,
        message="동의 항목 조회 완료",
        data=policies
    )


# 내 동의 상태
# - requiredCompleted가 false면 동의 화면을 띄운다. (필수 동의 전에는 회원 기능 API가 403 CONSENT_REQUIRED)
# - 동의서 버전이 올라가면 이전 버전 동의는 agreed=false가 된다. (agreedVersion으로 이전 동의 버전 확인)
@router.get(
    "/me",
    summary="내 동의 상태",
    response_model=ApiResponseDTO[MyConsentsResponseDTO],
    responses={
        401: UNAUTHORIZED,
        404: error_example("탈퇴했거나 존재하지 않는 회원", "회원이 존재하지 않습니다.")
    }
)
async def get_my_consents(
    current_user: UserClaimDTO = Depends(get_current_user),
    consent_service: ConsentService = Depends(get_consent_service)
):
    my_consents = await consent_service.get_my_consents(current_user.id)

    return ApiResponseDTO(
        success=True,
        message="동의 상태 조회 완료",
        data=my_consents
    )


# 동의 / 거부 / 철회
# - 항목마다 consentType과 agreed를 따로 보낸다. 보낸 항목만 바뀐다.
# - 필수 항목은 거부·철회할 수 없다. (철회하려면 회원 탈퇴)
# - 국외 이전을 철회하면 AI 분석도 함께 철회된다.
# - 의료진 제공 철회 -> 담당 관계 종료 / 근처 병원 정보 제공 철회 -> 진행 중인 진료 요청 취소
@router.post(
    "/me",
    summary="동의 / 거부 / 철회",
    response_model=ApiResponseDTO[MyConsentsResponseDTO],
    responses={
        400: {
            "description": "중복 항목 / 의사 면허 정보 항목 / 필수 항목 거부·철회 / 의존 항목 미동의",
            "content": {
                "application/json": {
                    "examples": {
                        "duplicate": {"summary": "같은 항목 중복", "value": {"detail": "같은 동의 항목이 중복되었습니다."}},
                        "doctor_license": {
                            "summary": "의사 면허 정보 항목",
                            "value": {"detail": "의사 면허 정보 동의는 의사 승인 신청에서 받습니다."}
                        },
                        "required_withdraw": {
                            "summary": "필수 항목 철회",
                            "value": {"detail": "필수 동의는 철회할 수 없습니다. 회원 탈퇴를 이용해 주세요."}
                        },
                        "required_refuse": {"summary": "필수 항목 거부", "value": {"detail": "필수 동의 항목입니다."}},
                        "dependency": {
                            "summary": "AI 분석에 국외 이전 동의 필요",
                            "value": {"detail": "AI 분석 (일기·상담 대화) 동의에는 국외 이전 (해외 AI API로 일기·상담 대화 전송) 동의가 필요합니다."}
                        }
                    }
                }
            }
        },
        401: UNAUTHORIZED,
        404: error_example("탈퇴했거나 존재하지 않는 회원", "회원이 존재하지 않습니다.")
    }
)
async def update_my_consents(
    request: ConsentUpdateRequestDTO,
    current_user: UserClaimDTO = Depends(get_current_user),
    consent_service: ConsentService = Depends(get_consent_service)
):
    my_consents = await consent_service.update_my_consents(current_user.id, request)

    return ApiResponseDTO(
        success=True,
        message="동의 상태 저장 완료",
        data=my_consents
    )
