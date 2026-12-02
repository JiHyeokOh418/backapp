import os
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, Response, Request, HTTPException, Query
from app.schema.common_schema import ApiResponseDTO
from app.schema.user_schema import UserClaimDTO
from app.enums.user_enum import UserSocialProvider, UserSignupChannel
from app.schema.auth_schema import (
    JwtTokenDTO, SocialLoginRequestDTO,
    MobileTokenRequestDTO, MobileTokenResponseDTO, RefreshRequestDTO, MobileAccessTokenResponseDTO
)
from app.service.auth_service import AuthService, get_auth_service, OAUTH_CLIENT_WEB, OAUTH_CLIENT_MOBILE
from app.dependencie.auth_dependency import get_current_user, get_tokens
from app.util.jwt_token_util import ACCESS_TOKEN_EXPIRE_SECONDS, REFRESH_TOKEN_EXPIRE_SECONDS

# 소셜 로그인용
import httpx # 추가 요청
from fastapi.responses import RedirectResponse # 페이지 전환
from urllib.parse import urlencode # 요청주소를 조합하기 위한 라이브러리


load_dotenv()
router = APIRouter()

FRONTEND_URL = os.getenv("FRONTEND_URL")
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true" # 운영(HTTPS)에서는 true

# 로그인 시작 쿼리 파라미터 설명 (Swagger)
CLIENT_QUERY_DESCRIPTION = "web(기본, 쿠키 + FRONTEND_URL) 또는 mobile(1회용 코드 + 앱 딥링크)"
REDIRECT_URI_QUERY_DESCRIPTION = "client=mobile일 때 필수. 로그인 후 돌아갈 앱 딥링크 (MOBILE_REDIRECT_URI_PREFIXES로 시작해야 함)"

# 소셜 로그인 실패 시 넘기는 error 코드
# - 웹: FRONTEND_URL/login?error=...  / 모바일: redirect_uri?error=...
LOGIN_ERROR_CANCELLED = "cancelled"                  # 사용자가 취소했거나 제공자가 code 없이 돌려보냄
LOGIN_ERROR_SOCIAL_INFO = "social_info_missing"      # 이메일 미동의 등 소셜 계정 정보 부족
LOGIN_ERROR_FAILED = "login_failed"                  # state 검증 실패, 제공처 응답 실패, 회원 조회/가입 중 서버 오류
LOGIN_ERROR_DOCTOR_ACCOUNT = "doctor_account"        # (모바일) 의사 계정·웹으로 가입한 계정 (앱은 환자 전용)
LOGIN_ERROR_PATIENT_ACCOUNT = "patient_account"      # (웹) 앱으로 가입한 환자 계정 (웹은 의사 전용)

# 소셜 로그인 콜백 응답 설명 (Swagger). 콜백은 성공·실패 모두 307 리다이렉트로 끝난다.
CALLBACK_RESPONSES = {
    307: {
        "description": (
            "성공: 웹은 토큰 쿠키 + FRONTEND_URL, 모바일은 redirect_uri?code=... (POST /auth/mobile/token으로 교환)\n\n"
            "실패: 웹은 FRONTEND_URL/login?error=..., 모바일은 redirect_uri?error=...\n"
            "- cancelled: 사용자가 취소했거나 인가 코드 없음\n"
            "- social_info_missing: 이메일 제공 미동의\n"
            "- login_failed: state 만료·재사용(이 경우는 항상 웹 로그인 화면), 제공처 응답 실패, 서버 오류\n"
            "- patient_account: (웹) 앱으로 가입한 환자 계정\n"
            "- doctor_account: (모바일) 의사 계정 또는 웹으로 가입한 계정"
        )
    }
}


# 구글 로그인
GOOGLE_AUTH_URL = os.getenv("GOOGLE_AUTH_URL")
GOOGLE_TOKEN_URL = os.getenv("GOOGLE_TOKEN_URL")
GOOGLE_USERINFO_URL = os.getenv("GOOGLE_USERINFO_URL")
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI")

# /auth/google
@router.get("/google", summary="구글 로그인 리다이렉트")
async def google_login(
    client: str = Query(default=OAUTH_CLIENT_WEB, description=CLIENT_QUERY_DESCRIPTION),
    redirect_uri: str | None = Query(default=None, description=REDIRECT_URI_QUERY_DESCRIPTION),
    auth_service: AuthService = Depends(get_auth_service)
):
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": await auth_service.issue_oauth_state(client, redirect_uri)
    }

    url = f"{GOOGLE_AUTH_URL}?{urlencode(params)}"
    return RedirectResponse(url)


# /auth/google/callback
@router.get("/google/callback", summary="구글 로그인 콜백", status_code=307, responses=CALLBACK_RESPONSES)
async def google_login_callback(
    code: str | None = None,
    state: str | None = None,
    auth_service: AuthService = Depends(get_auth_service)
):
    oauth_context = await auth_service.validate_oauth_state(state)
    if oauth_context is None:  # state 없음·만료·재사용 -> 어느 클라이언트인지 모르므로 웹 로그인 화면
        return _redirect_login_error(None, LOGIN_ERROR_FAILED)
    if not code:  # 사용자가 취소했거나 제공자가 error로 돌려보낸 경우
        return _redirect_login_error(oauth_context, LOGIN_ERROR_CANCELLED)

    async with httpx.AsyncClient() as client:
        token_res = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": GOOGLE_REDIRECT_URI,
                "grant_type": "authorization_code"
            }
        )
        access_token = token_res.json().get("access_token")

        user_res = await client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"}
        )

    user = user_res.json()
    user_params = {
        "email": user.get("email"),
        "social_provider": UserSocialProvider.GOOGLE.value,
        "social_id": user.get("sub"),
        "name": user.get("name")  # scope "profile"에 포함
    }

    return await _handle_social_login_or_join(user_params, auth_service, oauth_context)


# 카카오 로그인
KAKAO_CLIENT_ID = os.getenv("KAKAO_CLIENT_ID")
KAKAO_CLIENT_SECRET = os.getenv("KAKAO_CLIENT_SECRET")
KAKAO_REDIRECT_URI = os.getenv("KAKAO_REDIRECT_URI")
KAKAO_AUTH_URL = os.getenv("KAKAO_AUTH_URL")
KAKAO_TOKEN_URL = os.getenv("KAKAO_TOKEN_URL")
KAKAO_USERINFO_URL = os.getenv("KAKAO_USERINFO_URL")

# /auth/kakao
@router.get("/kakao", summary="카카오 로그인 리다이렉트")
async def kakao_login(
    client: str = Query(default=OAUTH_CLIENT_WEB, description=CLIENT_QUERY_DESCRIPTION),
    redirect_uri: str | None = Query(default=None, description=REDIRECT_URI_QUERY_DESCRIPTION),
    auth_service: AuthService = Depends(get_auth_service)
):
    params = {
        "client_id": KAKAO_CLIENT_ID,
        "redirect_uri": KAKAO_REDIRECT_URI,
        "response_type": "code",
        "state": await auth_service.issue_oauth_state(client, redirect_uri)
    }

    url = f"{KAKAO_AUTH_URL}?{urlencode(params)}"
    return RedirectResponse(url)


# /auth/kakao/callback
@router.get("/kakao/callback", summary="카카오 로그인 콜백", status_code=307, responses=CALLBACK_RESPONSES)
async def kakao_login_callback(
    code: str | None = None,
    state: str | None = None,
    auth_service: AuthService = Depends(get_auth_service)
):
    oauth_context = await auth_service.validate_oauth_state(state)
    if oauth_context is None:  # state 없음·만료·재사용 -> 어느 클라이언트인지 모르므로 웹 로그인 화면
        return _redirect_login_error(None, LOGIN_ERROR_FAILED)
    if not code:  # 사용자가 취소했거나 제공자가 error로 돌려보낸 경우
        return _redirect_login_error(oauth_context, LOGIN_ERROR_CANCELLED)

    async with httpx.AsyncClient() as client:
        token_res = await client.post(
            KAKAO_TOKEN_URL,
            data={
                "code": code,
                "client_id": KAKAO_CLIENT_ID,
                "client_secret": KAKAO_CLIENT_SECRET,
                "redirect_uri": KAKAO_REDIRECT_URI,
                "grant_type": "authorization_code"
            }
        )
        access_token = token_res.json().get("access_token")

        user_res = await client.get(
            KAKAO_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"}
        )

    user = user_res.json()
    kakao_account = user.get("kakao_account") or {}
    user_params = {
        "email": kakao_account.get("email"),
        "social_provider": UserSocialProvider.KAKAO.value,
        "social_id": str(user.get("id")),
        # 실명(name)은 비즈 앱 동의항목이라 없을 수 있다 -> 없으면 프로필 닉네임
        "name": kakao_account.get("name") or (kakao_account.get("profile") or {}).get("nickname")
    }

    return await _handle_social_login_or_join(user_params, auth_service, oauth_context)


# 네이버 로그인
NAVER_CLIENT_ID = os.getenv("NAVER_CLIENT_ID")
NAVER_CLIENT_SECRET = os.getenv("NAVER_CLIENT_SECRET")
NAVER_REDIRECT_URI = os.getenv("NAVER_REDIRECT_URI")
NAVER_AUTH_URL = os.getenv("NAVER_AUTH_URL")
NAVER_TOKEN_URL = os.getenv("NAVER_TOKEN_URL")
NAVER_USERINFO_URL = os.getenv("NAVER_USERINFO_URL")

# /auth/naver
@router.get("/naver", summary="네이버 로그인 리다이렉트")
async def naver_login(
    client: str = Query(default=OAUTH_CLIENT_WEB, description=CLIENT_QUERY_DESCRIPTION),
    redirect_uri: str | None = Query(default=None, description=REDIRECT_URI_QUERY_DESCRIPTION),
    auth_service: AuthService = Depends(get_auth_service)
):
    params = {
        "client_id": NAVER_CLIENT_ID,
        "redirect_uri": NAVER_REDIRECT_URI,
        "response_type": "code",
        "state": await auth_service.issue_oauth_state(client, redirect_uri) # 네이버는 state 필수
    }

    url = f"{NAVER_AUTH_URL}?{urlencode(params)}"
    return RedirectResponse(url)


# /auth/naver/callback
@router.get("/naver/callback", summary="네이버 로그인 콜백", status_code=307, responses=CALLBACK_RESPONSES)
async def naver_login_callback(
    code: str | None = None,
    state: str | None = None,
    auth_service: AuthService = Depends(get_auth_service)
):
    oauth_context = await auth_service.validate_oauth_state(state)
    if oauth_context is None:  # state 없음·만료·재사용 -> 어느 클라이언트인지 모르므로 웹 로그인 화면
        return _redirect_login_error(None, LOGIN_ERROR_FAILED)
    if not code:  # 사용자가 취소했거나 제공자가 error로 돌려보낸 경우
        return _redirect_login_error(oauth_context, LOGIN_ERROR_CANCELLED)

    async with httpx.AsyncClient() as client:
        token_res = await client.post(
            NAVER_TOKEN_URL,
            data={
                "code": code,
                "state": state,
                "client_id": NAVER_CLIENT_ID,
                "client_secret": NAVER_CLIENT_SECRET,
                "redirect_uri": NAVER_REDIRECT_URI,
                "grant_type": "authorization_code"
            }
        )
        access_token = token_res.json().get("access_token")

        user_res = await client.get(
            NAVER_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"}
        )

    user = user_res.json().get("response") or {}
    user_params = {
        "email": user.get("email"),
        "social_provider": UserSocialProvider.NAVER.value,
        "social_id": str(user.get("id")),
        "name": user.get("name") or user.get("nickname")  # 이름 미동의 시 별명
    }

    return await _handle_social_login_or_join(user_params, auth_service, oauth_context)


# 로그아웃
@router.post(
    "/logout",
    summary="로그아웃",
    response_model=ApiResponseDTO,
)
async def logout(
    response: Response,
    current_user: UserClaimDTO = Depends(get_current_user),
    tokens: JwtTokenDTO = Depends(get_tokens),
    auth_service: AuthService = Depends(get_auth_service)
):
    await auth_service.logout(current_user.id, tokens)
    _delete_token_cookies(response)

    return ApiResponseDTO(
        success=True,
        message="로그아웃 성공"
    )


# 토큰 재발급
@router.post(
    "/refresh",
    summary="Access Token 재발급",
    response_model=ApiResponseDTO[MobileAccessTokenResponseDTO],
    responses={
        401: {
            "description": "Refresh Token 만료 또는 로그아웃된 토큰",
            "content": {
                "application/json": {
                    "example": {
                        "detail": "refresh 유효하지 않은 Refresh Token"
                    }
                }
            }
        }
    }
)
async def refresh(
    request: Request,
    response: Response,
    refresh_request: RefreshRequestDTO | None = None,
    auth_service: AuthService = Depends(get_auth_service)
):
    # access_token이 만료된 상태에서도 호출되므로 get_tokens를 쓰지 않는다.
    # 웹: refresh_token 쿠키 / 모바일: 쿠키가 없으면 body의 refreshToken
    refresh_token = request.cookies.get("refresh_token")
    if not refresh_token and refresh_request:
        refresh_token = refresh_request.refresh_token
    access_token = await auth_service.refresh(refresh_token)

    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=ACCESS_TOKEN_EXPIRE_SECONDS
    )

    # 웹은 쿠키를 쓰고 data는 무시한다. 모바일은 data.accessToken을 보관한다.
    return ApiResponseDTO(
        success=True,
        message="Access Token 재발급 성공",
        data=MobileAccessTokenResponseDTO(access_token=access_token)
    )


# 모바일: 1회용 코드 -> 토큰 교환
# - 소셜 로그인 콜백이 앱 딥링크(redirect_uri?code=...)로 넘긴 코드를 1분 안에 한 번만 교환할 수 있다.
# - 이후 요청은 Authorization: Bearer {accessToken}, 재발급은 POST /auth/refresh body의 refreshToken
@router.post(
    "/mobile/token",
    summary="모바일 로그인 코드 -> 토큰 교환",
    response_model=ApiResponseDTO[MobileTokenResponseDTO],
    responses={
        401: {
            "description": "코드가 없거나, 만료(1분)되었거나, 이미 사용한 코드",
            "content": {
                "application/json": {
                    "example": {
                        "detail": "exchange_mobile_login_code 유효하지 않은 코드"
                    }
                }
            }
        }
    }
)
async def exchange_mobile_token(
    token_request: MobileTokenRequestDTO,
    auth_service: AuthService = Depends(get_auth_service)
):
    tokens = await auth_service.exchange_mobile_login_code(token_request.code)

    return ApiResponseDTO(
        success=True,
        message="모바일 로그인 토큰 발급 성공",
        data=MobileTokenResponseDTO(
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token
        )
    )



# 소셜 로그인 공통 처리: 회원 조회/가입 -> 클라이언트별로 돌려보내기
# - 웹: 토큰 쿠키 -> FRONTEND_URL
# - 모바일: 1회용 코드 발급 -> 앱 딥링크(redirect_uri?code=...)
# - 실패는 웹·모바일 모두 JSON 대신 로그인 화면/딥링크로 error 코드를 넘긴다. (_redirect_login_error)
async def _handle_social_login_or_join(user_params: dict, auth_service: AuthService, oauth_context: dict):
    is_mobile = oauth_context.get("client") == OAUTH_CLIENT_MOBILE

    if not user_params.get("email") or not user_params.get("social_id"):
        return _redirect_login_error(oauth_context, LOGIN_ERROR_SOCIAL_INFO)

    social_user = SocialLoginRequestDTO.model_validate(user_params)

    # 가입한 곳(웹/앱)이 다른 계정은 토큰을 발급하지 않고 돌려보낸다. (웹은 의사 전용, 앱은 환자 전용)
    if not await auth_service.can_login_from(social_user, OAUTH_CLIENT_MOBILE if is_mobile else OAUTH_CLIENT_WEB):
        return _redirect_login_error(
            oauth_context, LOGIN_ERROR_DOCTOR_ACCOUNT if is_mobile else LOGIN_ERROR_PATIENT_ACCOUNT
        )

    try:
        if is_mobile:
            tokens = await auth_service.social_login_or_join(social_user, UserSignupChannel.APP)
            code = await auth_service.issue_mobile_login_code(tokens)
        else:
            tokens = await auth_service.social_login_or_join(social_user, UserSignupChannel.WEB)
    except HTTPException:
        return _redirect_login_error(oauth_context, LOGIN_ERROR_FAILED)

    if is_mobile:
        return RedirectResponse(url=_append_query(oauth_context["redirectUri"], {"code": code}))

    redirect_response = RedirectResponse(url=FRONTEND_URL)
    _set_token_cookies(redirect_response, tokens)
    return redirect_response


# 로그인 실패: error 코드를 붙여 돌려보낸다.
# - 모바일: 앱 딥링크 (redirect_uri는 state 발급 때 허용 목록 검사를 마친 값)
# - 웹, 그리고 state가 없어 클라이언트를 모를 때(oauth_context=None): FRONTEND_URL/login
def _redirect_login_error(oauth_context: dict | None, error: str) -> RedirectResponse:
    if oauth_context and oauth_context.get("client") == OAUTH_CLIENT_MOBILE:
        return RedirectResponse(url=_append_query(oauth_context["redirectUri"], {"error": error}))

    login_url = f"{FRONTEND_URL.rstrip('/')}/login"
    return RedirectResponse(url=_append_query(login_url, {"error": error}))


# redirect_uri에 이미 쿼리가 있으면 &로 이어 붙인다. (exp://host/--/auth?x=1 같은 개발용 주소)
def _append_query(url: str, params: dict) -> str:
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urlencode(params)}"


def _set_token_cookies(response: Response, tokens: JwtTokenDTO) -> None:
    response.set_cookie(
        key="access_token",
        value=tokens.access_token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=ACCESS_TOKEN_EXPIRE_SECONDS
    )

    response.set_cookie(
        key="refresh_token",
        value=tokens.refresh_token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=REFRESH_TOKEN_EXPIRE_SECONDS
    )


def _delete_token_cookies(response: Response) -> None:
    response.delete_cookie("access_token")
    response.delete_cookie("refresh_token")
