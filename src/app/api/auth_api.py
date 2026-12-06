import os
import logging
from collections.abc import Callable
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
from app.dependencie.rate_limit_dependency import rate_limit, rate_limit_check, RATE_LIMITED_RESPONSE
from app.util.jwt_token_util import ACCESS_TOKEN_EXPIRE_SECONDS, REFRESH_TOKEN_EXPIRE_SECONDS

# 소셜 로그인용
import httpx # 추가 요청
from fastapi.responses import RedirectResponse, JSONResponse # 페이지 전환
from urllib.parse import urlencode # 요청주소를 조합하기 위한 라이브러리


load_dotenv()
router = APIRouter()
logger = logging.getLogger(__name__)

FRONTEND_URL = os.getenv("FRONTEND_URL")
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true" # 운영(HTTPS)에서는 true

# 로그인 시작 쿼리 파라미터 설명 (Swagger)
CLIENT_QUERY_DESCRIPTION = "web(기본, 쿠키 + FRONTEND_URL) 또는 mobile(1회용 코드 + 앱 딥링크)"
REDIRECT_URI_QUERY_DESCRIPTION = "client=mobile일 때 필수. 로그인 후 돌아갈 앱 딥링크 (MOBILE_REDIRECT_URI_PREFIXES로 시작해야 함)"
CODE_CHALLENGE_QUERY_DESCRIPTION = (
    "client=mobile일 때 사용 (PKCE). base64url(sha256(code_verifier)), 패딩 없는 43자. "
    "운영은 필수(없으면 400), 개발은 없으면 경고 로그만 남기고 허용. client=web이면 무시"
)
CODE_CHALLENGE_METHOD_QUERY_DESCRIPTION = "code_challenge를 보낼 때 S256만 허용 (다른 값이면 400)"

# 로그인 시작 응답 설명 (Swagger)
START_RESPONSES = {
    307: {
        "description": (
            "성공: 제공처 로그인 화면으로 이동\n\n"
            "레이트 리밋 초과(접속 IP별): state를 만들지 않고 error=rate_limited로 돌려보낸다.\n"
            "- 모바일이고 redirect_uri가 허용 목록에 있으면 redirect_uri?error=rate_limited\n"
            "- 그 밖(웹, redirect_uri 없음·허용 안 됨)은 FRONTEND_URL/login?error=rate_limited"
        )
    },
    400: {
        "description": (
            "client가 web·mobile이 아님, (모바일) redirect_uri가 허용 목록에 없음, "
            "code_challenge_method가 S256이 아님, code_challenge 형식이 틀림, (운영) code_challenge 없음"
        ),
        "content": {"application/json": {"example": {"detail": "validate_mobile_redirect_uri 허용되지 않은 redirect_uri입니다."}}}
    }
}

# 소셜 로그인 실패 시 넘기는 error 코드
# - 웹: FRONTEND_URL/login?error=...  / 모바일: redirect_uri?error=...
LOGIN_ERROR_CANCELLED = "cancelled"                  # 사용자가 취소했거나 제공자가 code 없이 돌려보냄
LOGIN_ERROR_SOCIAL_INFO = "social_info_missing"      # 이메일 미동의 등 소셜 계정 정보 부족
LOGIN_ERROR_FAILED = "login_failed"                  # state 검증 실패, 제공처 응답 실패, 회원 조회/가입 중 서버 오류
LOGIN_ERROR_DOCTOR_ACCOUNT = "doctor_account"        # (모바일) 의사 계정·웹으로 가입한 계정 (앱은 환자 전용)
LOGIN_ERROR_PATIENT_ACCOUNT = "patient_account"      # (웹) 앱으로 가입한 환자 계정 (웹은 의사 전용)
LOGIN_ERROR_RATE_LIMITED = "rate_limited"            # 로그인 시작·콜백 레이트 리밋 초과 (브라우저라 JSON 429 대신 리다이렉트)

# 레이트 리밋 (로그인 전 API라 접속 IP별). 제공처 세 곳이 한 카운터를 나눠 쓴다.
# - 시작·콜백은 브라우저로 여는 주소라 판정만 받고(True/False), 넘으면 라우터가 로그인 화면·앱 딥링크로 돌려보낸다.
# - 코드 교환·재발급은 앱·웹 코드가 직접 부르므로 429 JSON
AUTH_START_LIMITED = rate_limit_check("auth_start", 30, 60, key="ip")
AUTH_CALLBACK_LIMITED = rate_limit_check("auth_callback", 30, 60, key="ip")
MOBILE_TOKEN_LIMIT = rate_limit("auth_mobile_token", 10, 60, key="ip")
REFRESH_LIMIT = rate_limit("auth_refresh", 30, 60, key="ip")

# 제공처(구글·카카오·네이버) 요청 제한 시간(초)
PROVIDER_TIMEOUT_SECONDS = 10

# 제공처 실패 응답에서 로그에 남길 오류 코드 키 (구글·카카오 토큰: error/error_code, 카카오 사용자 정보: code, 네이버: resultcode)
# - error_description, msg, message 같은 설명 문구는 남기지 않는다.
PROVIDER_ERROR_KEYS = ("error", "error_code", "code", "resultcode")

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
            "- doctor_account: (모바일) 의사 계정 또는 웹으로 가입한 계정\n"
            "- rate_limited: 레이트 리밋 초과(접속 IP별). state는 지우지 않는다 (state를 모르면 웹 로그인 화면)"
        )
    }
}


# 구글 로그인
GOOGLE_AUTH_URL = os.getenv("GOOGLE_AUTH_URL")
GOOGLE_TOKEN_URL = os.getenv("GOOGLE_TOKEN_URL")
GOOGLE_USERINFO_URL = os.getenv("GOOGLE_USERINFO_URL")
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI")                # 웹용 콜백 주소
GOOGLE_MOBILE_REDIRECT_URI = os.getenv("GOOGLE_MOBILE_REDIRECT_URI")  # 앱용 콜백 주소 (비어 있으면 웹용)

# /auth/google
@router.get("/google", status_code=307, responses=START_RESPONSES, summary="구글 로그인 리다이렉트")
async def google_login(
    client: str = Query(default=OAUTH_CLIENT_WEB, description=CLIENT_QUERY_DESCRIPTION),
    redirect_uri: str | None = Query(default=None, description=REDIRECT_URI_QUERY_DESCRIPTION),
    code_challenge: str | None = Query(default=None, description=CODE_CHALLENGE_QUERY_DESCRIPTION),
    code_challenge_method: str | None = Query(default=None, description=CODE_CHALLENGE_METHOD_QUERY_DESCRIPTION),
    rate_limited: bool = Depends(AUTH_START_LIMITED),
    auth_service: AuthService = Depends(get_auth_service)
):
    return await _social_login_start(
        GOOGLE_AUTH_URL, {"client_id": GOOGLE_CLIENT_ID, "scope": "openid email profile"},
        client, redirect_uri, GOOGLE_REDIRECT_URI, GOOGLE_MOBILE_REDIRECT_URI, auth_service,
        code_challenge, code_challenge_method, rate_limited
    )


# /auth/google/callback
@router.get("/google/callback", summary="구글 로그인 콜백", status_code=307, responses=CALLBACK_RESPONSES)
async def google_login_callback(
    code: str | None = None,
    state: str | None = None,
    rate_limited: bool = Depends(AUTH_CALLBACK_LIMITED),
    auth_service: AuthService = Depends(get_auth_service)
):
    return await _social_login_callback(
        UserSocialProvider.GOOGLE, code, state, auth_service, rate_limited,
        token_url=GOOGLE_TOKEN_URL,
        token_data={
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "grant_type": "authorization_code"
        },
        userinfo_url=GOOGLE_USERINFO_URL,
        web_callback_uri=GOOGLE_REDIRECT_URI,
        to_user_params=_google_user_params
    )


# 구글 사용자 정보 -> 회원 값 (사용자 번호는 sub)
def _google_user_params(user: dict) -> dict:
    return {
        "social_id": user.get("sub"),
        "email": user.get("email"),
        "name": user.get("name")  # scope "profile"에 포함
    }


# 카카오 로그인
KAKAO_CLIENT_ID = os.getenv("KAKAO_CLIENT_ID")
KAKAO_CLIENT_SECRET = os.getenv("KAKAO_CLIENT_SECRET")
KAKAO_REDIRECT_URI = os.getenv("KAKAO_REDIRECT_URI")                # 웹용 콜백 주소
KAKAO_MOBILE_REDIRECT_URI = os.getenv("KAKAO_MOBILE_REDIRECT_URI")  # 앱용 콜백 주소 (비어 있으면 웹용)
KAKAO_AUTH_URL = os.getenv("KAKAO_AUTH_URL")
KAKAO_TOKEN_URL = os.getenv("KAKAO_TOKEN_URL")
KAKAO_USERINFO_URL = os.getenv("KAKAO_USERINFO_URL")

# /auth/kakao
@router.get("/kakao", status_code=307, responses=START_RESPONSES, summary="카카오 로그인 리다이렉트")
async def kakao_login(
    client: str = Query(default=OAUTH_CLIENT_WEB, description=CLIENT_QUERY_DESCRIPTION),
    redirect_uri: str | None = Query(default=None, description=REDIRECT_URI_QUERY_DESCRIPTION),
    code_challenge: str | None = Query(default=None, description=CODE_CHALLENGE_QUERY_DESCRIPTION),
    code_challenge_method: str | None = Query(default=None, description=CODE_CHALLENGE_METHOD_QUERY_DESCRIPTION),
    rate_limited: bool = Depends(AUTH_START_LIMITED),
    auth_service: AuthService = Depends(get_auth_service)
):
    return await _social_login_start(
        KAKAO_AUTH_URL, {"client_id": KAKAO_CLIENT_ID},
        client, redirect_uri, KAKAO_REDIRECT_URI, KAKAO_MOBILE_REDIRECT_URI, auth_service,
        code_challenge, code_challenge_method, rate_limited
    )


# /auth/kakao/callback
@router.get("/kakao/callback", summary="카카오 로그인 콜백", status_code=307, responses=CALLBACK_RESPONSES)
async def kakao_login_callback(
    code: str | None = None,
    state: str | None = None,
    rate_limited: bool = Depends(AUTH_CALLBACK_LIMITED),
    auth_service: AuthService = Depends(get_auth_service)
):
    return await _social_login_callback(
        UserSocialProvider.KAKAO, code, state, auth_service, rate_limited,
        token_url=KAKAO_TOKEN_URL,
        token_data={
            "client_id": KAKAO_CLIENT_ID,
            "client_secret": KAKAO_CLIENT_SECRET,
            "grant_type": "authorization_code"
        },
        userinfo_url=KAKAO_USERINFO_URL,
        web_callback_uri=KAKAO_REDIRECT_URI,
        to_user_params=_kakao_user_params
    )


# 카카오 사용자 정보 -> 회원 값 (사용자 번호는 숫자 id)
def _kakao_user_params(user: dict) -> dict:
    kakao_account = user.get("kakao_account") or {}
    return {
        "social_id": user.get("id"),
        "email": kakao_account.get("email"),
        # 실명(name)은 비즈 앱 동의항목이라 없을 수 있다 -> 없으면 프로필 닉네임
        "name": kakao_account.get("name") or (kakao_account.get("profile") or {}).get("nickname")
    }


# 네이버 로그인
NAVER_CLIENT_ID = os.getenv("NAVER_CLIENT_ID")
NAVER_CLIENT_SECRET = os.getenv("NAVER_CLIENT_SECRET")
NAVER_REDIRECT_URI = os.getenv("NAVER_REDIRECT_URI")                # 웹용 콜백 주소
NAVER_MOBILE_REDIRECT_URI = os.getenv("NAVER_MOBILE_REDIRECT_URI")  # 앱용 콜백 주소 (비어 있으면 웹용)
NAVER_AUTH_URL = os.getenv("NAVER_AUTH_URL")
NAVER_TOKEN_URL = os.getenv("NAVER_TOKEN_URL")
NAVER_USERINFO_URL = os.getenv("NAVER_USERINFO_URL")

# /auth/naver
@router.get("/naver", status_code=307, responses=START_RESPONSES, summary="네이버 로그인 리다이렉트")
async def naver_login(
    client: str = Query(default=OAUTH_CLIENT_WEB, description=CLIENT_QUERY_DESCRIPTION),
    redirect_uri: str | None = Query(default=None, description=REDIRECT_URI_QUERY_DESCRIPTION),
    code_challenge: str | None = Query(default=None, description=CODE_CHALLENGE_QUERY_DESCRIPTION),
    code_challenge_method: str | None = Query(default=None, description=CODE_CHALLENGE_METHOD_QUERY_DESCRIPTION),
    rate_limited: bool = Depends(AUTH_START_LIMITED),
    auth_service: AuthService = Depends(get_auth_service)
):
    return await _social_login_start(  # 네이버는 state 필수 (공통 함수가 항상 보낸다)
        NAVER_AUTH_URL, {"client_id": NAVER_CLIENT_ID},
        client, redirect_uri, NAVER_REDIRECT_URI, NAVER_MOBILE_REDIRECT_URI, auth_service,
        code_challenge, code_challenge_method, rate_limited
    )


# /auth/naver/callback
@router.get("/naver/callback", summary="네이버 로그인 콜백", status_code=307, responses=CALLBACK_RESPONSES)
async def naver_login_callback(
    code: str | None = None,
    state: str | None = None,
    rate_limited: bool = Depends(AUTH_CALLBACK_LIMITED),
    auth_service: AuthService = Depends(get_auth_service)
):
    return await _social_login_callback(
        UserSocialProvider.NAVER, code, state, auth_service, rate_limited,
        token_url=NAVER_TOKEN_URL,
        token_data={
            "state": state,  # 네이버는 토큰 요청에도 state를 보낸다
            "client_id": NAVER_CLIENT_ID,
            "client_secret": NAVER_CLIENT_SECRET,
            "grant_type": "authorization_code"
        },
        userinfo_url=NAVER_USERINFO_URL,
        web_callback_uri=NAVER_REDIRECT_URI,
        to_user_params=_naver_user_params
    )


# 네이버 사용자 정보 -> 회원 값 (사용자 번호는 response.id)
def _naver_user_params(user: dict) -> dict:
    user = user.get("response") or {}
    return {
        "social_id": user.get("id"),
        "email": user.get("email"),
        "name": user.get("name") or user.get("nickname")  # 이름 미동의 시 별명
    }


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
            "description": "Refresh Token 만료, 로그아웃·탈퇴, 이미 교체된 옛 토큰(재사용 -> 세션 끊김), 이 배포 전 형식 토큰",
            "content": {
                "application/json": {
                    "example": {
                        "detail": "refresh 유효하지 않은 Refresh Token"
                    }
                }
            }
        },
        429: RATE_LIMITED_RESPONSE
    },
    dependencies=[Depends(REFRESH_LIMIT)]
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
    try:
        tokens = await auth_service.refresh(refresh_token)
    except HTTPException as e:
        # 재발급 실패(만료·위조·redis 값과 다름)면 쓸 수 없는 토큰 쿠키를 지운다.
        # - 웹 proxy는 refresh_token 쿠키가 '있으면' /login을 막으므로, 남겨 두면 / <-> /login 무한 이동이 생긴다.
        error_response = JSONResponse(status_code=e.status_code, content={"detail": e.detail})
        _delete_token_cookies(error_response)
        return error_response

    # 웹: access·refresh 쿠키를 둘 다 새로 심는다. (refresh는 재발급마다 바뀐다)
    _set_token_cookies(response, tokens)

    # 웹은 쿠키를 쓰고 data는 무시한다. 모바일은 data의 accessToken과 refreshToken을 둘 다 보관한다.
    return ApiResponseDTO(
        success=True,
        message="Access Token 재발급 성공",
        data=MobileAccessTokenResponseDTO(access_token=tokens.access_token, refresh_token=tokens.refresh_token)
    )


# 모바일: 1회용 코드 -> 토큰 교환
# - 소셜 로그인 콜백이 앱 딥링크(redirect_uri?code=...)로 넘긴 코드를 1분 안에 한 번만 교환할 수 있다.
# - PKCE: 로그인 시작 때 code_challenge를 보냈으면 body의 codeVerifier가 맞아야 한다.
#   틀린 verifier로 시도해도 코드는 사라진다. (다시 로그인해야 한다)
# - 이후 요청은 Authorization: Bearer {accessToken}, 재발급은 POST /auth/refresh body의 refreshToken
@router.post(
    "/mobile/token",
    summary="모바일 로그인 코드 + PKCE verifier -> 토큰 교환",
    response_model=ApiResponseDTO[MobileTokenResponseDTO],
    responses={
        401: {
            "description": (
                "코드가 없거나, 만료(1분)되었거나, 이미 사용한 코드. "
                "또는 code_challenge로 시작했는데 codeVerifier가 없거나 형식(43~128자, A-Z a-z 0-9 - . _ ~)이 틀리거나 맞지 않음 "
                "(이 경우에도 코드는 사라진다)"
            ),
            "content": {
                "application/json": {
                    "example": {
                        "detail": "exchange_mobile_login_code 유효하지 않은 코드"
                    }
                }
            }
        },
        429: RATE_LIMITED_RESPONSE
    },
    dependencies=[Depends(MOBILE_TOKEN_LIMIT)]
)
async def exchange_mobile_token(
    token_request: MobileTokenRequestDTO,
    auth_service: AuthService = Depends(get_auth_service)
):
    tokens = await auth_service.exchange_mobile_login_code(token_request.code, token_request.code_verifier)

    return ApiResponseDTO(
        success=True,
        message="모바일 로그인 토큰 발급 성공",
        data=MobileTokenResponseDTO(
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token
        )
    )



# 소셜 로그인 시작 공통 처리: 콜백 주소 고르기 -> state 발급 -> 제공처 로그인 화면으로 리다이렉트
# - 콜백 주소: 웹은 웹용, 모바일은 앱용(비어 있으면 웹용). 콜백의 토큰 요청에 다시 쓰도록 state와 함께 저장한다.
# - (모바일) PKCE code_challenge도 state와 함께 저장한다. 검사는 서비스(issue_oauth_state)가 한다.
# - params: 제공처별로 다른 값 (client_id, scope 등)
async def _social_login_start(
    auth_url: str,
    params: dict,
    client: str,
    redirect_uri: str | None,
    web_callback_uri: str | None,
    mobile_callback_uri: str | None,
    auth_service: AuthService,
    code_challenge: str | None = None,
    code_challenge_method: str | None = None,
    rate_limited: bool = False
) -> RedirectResponse:
    if rate_limited:
        return _redirect_start_rate_limited(client, redirect_uri, auth_service)

    callback_uri = (mobile_callback_uri if client == OAUTH_CLIENT_MOBILE else None) or web_callback_uri
    state = await auth_service.issue_oauth_state(
        client, redirect_uri, callback_uri, code_challenge, code_challenge_method
    )
    query = {**params, "redirect_uri": callback_uri, "response_type": "code", "state": state}
    return RedirectResponse(f"{auth_url}?{urlencode(query)}")


# 로그인 시작이 레이트 리밋에 걸림: state를 만들지 않고 error=rate_limited로 돌려보낸다.
# - 모바일이고 redirect_uri가 허용 목록을 통과할 때만 앱 딥링크. 검사하지 않은 주소로는 보내지 않는다. (오픈 리다이렉트 방지)
# - 그 밖은 웹 로그인 화면
def _redirect_start_rate_limited(client: str, redirect_uri: str | None, auth_service: AuthService) -> RedirectResponse:
    oauth_context = None
    if client == OAUTH_CLIENT_MOBILE:
        try:
            auth_service.validate_mobile_redirect_uri(redirect_uri)
            oauth_context = {"client": OAUTH_CLIENT_MOBILE, "redirectUri": redirect_uri}
        except HTTPException:
            pass
    return _redirect_login_error(oauth_context, LOGIN_ERROR_RATE_LIMITED)


# 소셜 로그인 콜백 공통 처리: state 검증 -> 제공처에서 사용자 정보 받기 -> 회원 조회/가입
# - 제공처별로 다른 것(주소, 토큰 요청 값, 사용자 정보에서 값 꺼내기)만 인자로 받는다.
async def _social_login_callback(
    provider: UserSocialProvider,
    code: str | None,
    state: str | None,
    auth_service: AuthService,
    rate_limited: bool,
    token_url: str,
    token_data: dict,
    userinfo_url: str,
    to_user_params: Callable[[dict], dict],
    web_callback_uri: str | None
):
    # 레이트 리밋 초과: state를 지우지 않고 읽기만 해서 어느 클라이언트(웹/앱)로 돌려보낼지 정한다. (모르면 웹 로그인 화면)
    if rate_limited:
        return _redirect_login_error(await auth_service.peek_oauth_state(state), LOGIN_ERROR_RATE_LIMITED)

    oauth_context = await auth_service.validate_oauth_state(state)
    if oauth_context is None:  # state 없음·만료·재사용 -> 어느 클라이언트인지 모르므로 웹 로그인 화면
        return _redirect_login_error(None, LOGIN_ERROR_FAILED)
    if not code:  # 사용자가 취소했거나 제공자가 error로 돌려보낸 경우
        return _redirect_login_error(oauth_context, LOGIN_ERROR_CANCELLED)

    # 토큰 요청의 redirect_uri는 로그인 시작 때 제공처에 넘긴 값과 같아야 한다.
    # - state에 없으면(배포 전에 발급된 state) 웹용 값
    callback_uri = oauth_context.get("callbackUri") or web_callback_uri
    token_data = {**token_data, "code": code, "redirect_uri": callback_uri}
    provider_user = await _fetch_provider_user(provider.value, token_url, token_data, userinfo_url)
    if provider_user is None:
        return _redirect_login_error(oauth_context, LOGIN_ERROR_FAILED)

    user_params = to_user_params(provider_user)

    # 제공처 사용자 번호가 없으면 가입·로그인하지 않는다.
    # - str()로 바꾸기 전에 걸러야 문자열 "None"이 social_id로 저장되지 않는다.
    social_id = user_params.get("social_id")
    if social_id is None or str(social_id) == "":
        logger.warning("소셜 로그인 실패: provider=%s step=userinfo 제공처 사용자 번호 없음", provider.value)
        return _redirect_login_error(oauth_context, LOGIN_ERROR_FAILED)

    user_params["social_id"] = str(social_id)  # 카카오 id는 숫자
    user_params["social_provider"] = provider.value
    return await _handle_social_login_or_join(user_params, auth_service, oauth_context)


# 제공처에 토큰 요청 -> 사용자 정보 요청. 실패하면 로그를 남기고 None
# - 실패: 2xx가 아님, JSON이 아님, access_token 없음(네이버는 실패해도 200 + error), 네트워크 오류·제한 시간 초과
# - 인가 코드, 토큰, 시크릿, 이메일은 로그에 남기지 않는다.
async def _fetch_provider_user(provider: str, token_url: str, token_data: dict, userinfo_url: str) -> dict | None:
    step = "token"
    try:
        async with httpx.AsyncClient(timeout=PROVIDER_TIMEOUT_SECONDS) as client:
            token_res = await client.post(token_url, data=token_data)
            token_body = _json_body(token_res)
            access_token = (token_body or {}).get("access_token")
            if not _is_success(token_res) or not access_token:
                _log_provider_failure(provider, step, token_res, token_body)
                return None

            step = "userinfo"
            user_res = await client.get(userinfo_url, headers={"Authorization": f"Bearer {access_token}"})
            user_body = _json_body(user_res)
            if not _is_success(user_res) or user_body is None:
                _log_provider_failure(provider, step, user_res, user_body)
                return None

            return user_body

    except httpx.HTTPError as e:
        logger.warning("소셜 로그인 실패: provider=%s step=%s 요청 오류 %s", provider, step, type(e).__name__)
        return None


def _is_success(res) -> bool:
    return 200 <= res.status_code < 300


# 응답 JSON(dict). JSON이 아니거나 dict가 아니면 None
def _json_body(res) -> dict | None:
    try:
        body = res.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _log_provider_failure(provider: str, step: str, res, body: dict | None) -> None:
    error_codes = {key: body[key] for key in PROVIDER_ERROR_KEYS if key in body} if body else "JSON 아님"
    logger.warning(
        "소셜 로그인 실패: provider=%s step=%s status=%s error=%s", provider, step, res.status_code, error_codes
    )


# 소셜 로그인 공통 처리: 회원 조회/가입 -> 클라이언트별로 돌려보내기
# - 웹: 토큰 쿠키 -> FRONTEND_URL
# - 모바일: 1회용 코드 발급 -> 앱 딥링크(redirect_uri?code=...)
# - 실패는 웹·모바일 모두 JSON 대신 로그인 화면/딥링크로 error 코드를 넘긴다. (_redirect_login_error)
async def _handle_social_login_or_join(user_params: dict, auth_service: AuthService, oauth_context: dict):
    is_mobile = oauth_context.get("client") == OAUTH_CLIENT_MOBILE

    if not user_params.get("email"):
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
            code = await auth_service.issue_mobile_login_code(tokens, oauth_context.get("codeChallenge"))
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
        max_age=tokens.refresh_max_age or REFRESH_TOKEN_EXPIRE_SECONDS  # 세션 만료까지 남은 시간
    )


def _delete_token_cookies(response: Response) -> None:
    response.delete_cookie("access_token")
    response.delete_cookie("refresh_token")
