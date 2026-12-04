import os
import json
import secrets
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, status
from app.repository.redis_repository import get_redis_repository, RedisRepository
from app.service.user_service import get_user_service, UserService
from app.util.jwt_token_util import (
    parse_token, generate_access_token, generate_refresh_token,
    ACCESS_TOKEN_EXPIRE_SECONDS, REFRESH_TOKEN_EXPIRE_SECONDS
)
from app.schema.auth_schema import JwtTokenDTO, SocialLoginRequestDTO
from app.schema.user_schema import UserClaimDTO, UserCreateDTO
from app.enums.user_enum import UserRole, UserSignupChannel

load_dotenv()
TOKEN_BLACKLIST_PREFIX = os.getenv("TOKEN_BLACKLIST_PREFIX", "blacklist:")
REFRESH_TOKEN_PREFIX = os.getenv("REFRESH_TOKEN_PREFIX", "refresh_token:")
OAUTH_STATE_PREFIX = os.getenv("OAUTH_STATE_PREFIX", "oauth_state:")
OAUTH_MOBILE_CODE_PREFIX = os.getenv("OAUTH_MOBILE_CODE_PREFIX", "oauth_mobile_code:")

# 모바일 앱 딥링크로 허용할 redirect_uri 접두사 (쉼표 구분, 예: "workspace://,exp://")
# - 비어 있으면 모바일 소셜 로그인은 모두 400
MOBILE_REDIRECT_URI_PREFIXES = [
    prefix.strip()
    for prefix in os.getenv("MOBILE_REDIRECT_URI_PREFIXES", "").split(",")
    if prefix.strip()
]

# 소셜 로그인을 시작한 클라이언트 (GET /auth/{provider}?client=...)
OAUTH_CLIENT_WEB = "web"        # 쿠키 + FRONTEND_URL 리다이렉트 (기존)
OAUTH_CLIENT_MOBILE = "mobile"  # 1회용 코드 + 앱 딥링크 리다이렉트

OAUTH_STATE_EXPIRE_SECONDS = 60 * 5        # 5분
OAUTH_MOBILE_CODE_EXPIRE_SECONDS = 60      # 1분

NAME_MAX_LENGTH = 50  # users.name String(50)


# 소셜 제공자가 준 이름 정리: 앞뒤 공백 제거, 50자까지만, 비어 있으면 None (-> 레포지토리가 '익명유저{id}'로 채움)
def clean_social_name(name: str | None) -> str | None:
    if not isinstance(name, str):
        return None
    name = name.strip()[:NAME_MAX_LENGTH].strip()
    return name or None

# 예외처리
# 트랜잭션 관리
class AuthService:

    def __init__(
            self,
            redis_repo: RedisRepository,
            user_service: UserService
        ):
        self.redis_repo = redis_repo
        self.user_service = user_service


    # redis에 refresh_token 저장
    # key - 콜론 체이닝
    async def save_refresh_token(self, user_id: int, refresh_token: str) -> None:
        try:
            key = f"{REFRESH_TOKEN_PREFIX}{user_id}"
            await self.redis_repo.set(key, refresh_token, ex=REFRESH_TOKEN_EXPIRE_SECONDS)

        except Exception:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="save_refresh_token 오류"
            )


    # redis에 등록된 refresh_token이 유효한지 검사
    async def validate_refresh_token(self, user_id: int, refresh_token: str) -> bool:
        key = f"{REFRESH_TOKEN_PREFIX}{user_id}"
        saved_token = await self.redis_repo.get(key)
        return refresh_token == saved_token


    # redis에 등록된 refresh_token 삭제
    async def delete_refresh_token(self, user_id: int) -> None:
        key = f"{REFRESH_TOKEN_PREFIX}{user_id}"
        await self.redis_repo.delete(key)


    # access_token 무효화 -> 블랙리스트로 등록(로그아웃)
    async def save_blacklisted_token(self, access_token: str) -> None:
        try:
            key = f"{TOKEN_BLACKLIST_PREFIX}{access_token}"
            # access_token 만료 시간과 같게 둔다 (그 뒤에는 토큰 자체가 만료되어 막힌다)
            await self.redis_repo.set(key, "blacklisted", ex=ACCESS_TOKEN_EXPIRE_SECONDS)

        except Exception:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="save_blacklisted_token 오류"
            )


    # 블랙리스트로 등록되어 있는지 확인
    async def is_blacklisted_token(self, access_token: str) -> bool:
        key = f"{TOKEN_BLACKLIST_PREFIX}{access_token}"
        # True -> 블랙리스트
        # False -> 사용가능
        return await self.redis_repo.exists(key)


    # 소셜 로그인 state 발급 (CSRF 방지, 네이버는 필수)
    # - 콜백에서 어느 클라이언트(웹/모바일)로 돌려보낼지 알 수 있도록 state와 함께 저장한다.
    # - redis 값: 웹 {"client": "web", "callbackUri": ...}
    #            모바일 {"client": "mobile", "redirectUri": "workspace://...", "callbackUri": ...}
    # - redirectUri: 로그인 후 돌아갈 앱 딥링크
    # - callbackUri: 제공처에 넘긴 백엔드 콜백 주소 (콜백의 토큰 요청에 같은 값을 다시 보낸다)
    async def issue_oauth_state(
        self,
        client: str = OAUTH_CLIENT_WEB,
        redirect_uri: str | None = None,
        callback_uri: str | None = None
    ) -> str:
        oauth_context: dict = {"client": client}

        if client == OAUTH_CLIENT_MOBILE:
            self.validate_mobile_redirect_uri(redirect_uri)
            oauth_context["redirectUri"] = redirect_uri

        elif client != OAUTH_CLIENT_WEB:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="issue_oauth_state 지원하지 않는 client입니다."
            )

        if callback_uri:
            oauth_context["callbackUri"] = callback_uri

        state = secrets.token_urlsafe(16)
        key = f"{OAUTH_STATE_PREFIX}{state}"
        await self.redis_repo.set(key, json.dumps(oauth_context), ex=OAUTH_STATE_EXPIRE_SECONDS)
        return state


    # 모바일 redirect_uri 허용 목록 검사: MOBILE_REDIRECT_URI_PREFIXES 중 하나로 시작해야 한다.
    # (아무 주소나 허용하면 1회용 코드가 다른 앱·사이트로 새어 나갈 수 있다)
    def validate_mobile_redirect_uri(self, redirect_uri: str | None) -> None:
        if not redirect_uri or not any(redirect_uri.startswith(prefix) for prefix in MOBILE_REDIRECT_URI_PREFIXES):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="validate_mobile_redirect_uri 허용되지 않은 redirect_uri입니다."
            )


    # 콜백으로 돌아온 state 검증 (1회용) -> 발급할 때 저장한 oauth_context 반환
    # - state가 없거나 만료·재사용이면 None (라우터가 로그인 화면으로 돌려보낸다)
    async def validate_oauth_state(self, state: str | None) -> dict | None:
        saved = await self.redis_repo.pop(f"{OAUTH_STATE_PREFIX}{state}") if state else None
        if saved is None:
            return None

        # 배포 직전에 발급된 state는 값이 "1"이다 -> 웹으로 처리
        try:
            oauth_context = json.loads(saved)
        except ValueError:
            oauth_context = None
        if not isinstance(oauth_context, dict):
            oauth_context = {"client": OAUTH_CLIENT_WEB}

        return oauth_context


    # 모바일 로그인 1회용 코드 발급: 토큰은 딥링크 URL에 싣지 않고 redis에 1분 보관한다.
    async def issue_mobile_login_code(self, tokens: JwtTokenDTO) -> str:
        code = secrets.token_urlsafe(32)
        key = f"{OAUTH_MOBILE_CODE_PREFIX}{code}"
        await self.redis_repo.set(key, tokens.model_dump_json(), ex=OAUTH_MOBILE_CODE_EXPIRE_SECONDS)
        return code


    # 모바일 로그인 코드 -> 토큰 교환 (1회용: 꺼내면서 바로 삭제)
    async def exchange_mobile_login_code(self, code: str) -> JwtTokenDTO:
        saved = await self.redis_repo.pop(f"{OAUTH_MOBILE_CODE_PREFIX}{code}") if code else None
        if saved is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="exchange_mobile_login_code 유효하지 않은 코드"
            )

        return JwtTokenDTO.model_validate_json(saved)


    # 이 계정이 로그인한 곳(웹/앱)에서 쓸 수 있는지 (가입 전이면 True -> 그곳 계정으로 가입된다)
    # - 앱(mobile): 환자 전용. 의사, 웹으로 가입한 계정(승인 전 의사 신청자 포함)은 막는다.
    # - 웹(web): 의사·관리자 전용. 앱으로 가입한 환자는 막는다.
    #   (role=doctor 또는 admins에 있는 회원은 가입한 곳과 상관없이 허용)
    # - 토큰 발급 전에 불러야 한다. (막힌 곳에서는 세션을 만들지 않는다)
    async def can_login_from(self, social_user: SocialLoginRequestDTO, client: str) -> bool:
        user_in_db = await self.user_service.get_user_by_social(
            social_user.social_provider,
            social_user.social_id
        )
        if user_in_db is None:
            return True

        if client == OAUTH_CLIENT_MOBILE:
            return user_in_db.role != UserRole.DOCTOR and user_in_db.signup_channel == UserSignupChannel.APP

        return (
            user_in_db.role == UserRole.DOCTOR
            or user_in_db.signup_channel == UserSignupChannel.WEB
            or await self.user_service.is_admin(user_in_db.id)
        )


    # 소셜 로그인 (없으면 회원가입)
    # - signup_channel: 처음 가입할 때만 쓰는 가입한 곳 (웹 콜백 = web, 앱 콜백 = app)
    async def social_login_or_join(
        self,
        social_user: SocialLoginRequestDTO,
        signup_channel: UserSignupChannel = UserSignupChannel.APP
    ) -> JwtTokenDTO:
        user_in_db = await self.user_service.get_user_by_social(
            social_user.social_provider,
            social_user.social_id
        )

        # 1. 비회원 -> 회원가입
        if not user_in_db:
            new_user = UserCreateDTO(
                email=social_user.email,
                social_provider=social_user.social_provider,
                social_id=social_user.social_id,
                signup_channel=signup_channel,
                name=clean_social_name(social_user.name)
            )
            claims = await self.user_service.join(new_user)

        # 2. 기존 회원
        else:
            claims = UserClaimDTO.model_validate(user_in_db, from_attributes=True)

        # 3. JWT 토큰 만들기 + refresh를 redis에 저장
        access_token = generate_access_token(claims)
        refresh_token = generate_refresh_token(claims)
        await self.save_refresh_token(claims.id, refresh_token)

        return JwtTokenDTO(
            access_token=access_token,
            refresh_token=refresh_token
        )


    # 로그아웃
    async def logout(self, user_id: int, tokens: JwtTokenDTO) -> None:
        if tokens.access_token:
            await self.save_blacklisted_token(tokens.access_token)
        await self.delete_refresh_token(user_id)


    # refresh -> access 재발급
    async def refresh(self, refresh_token: str | None) -> str:
        if not refresh_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="refresh Refresh Token이 없습니다."
            )

        try:
            payload = parse_token(refresh_token)
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="refresh 유효하지 않은 Refresh Token"
            )

        is_valid: bool = await self.validate_refresh_token(payload.id, refresh_token)
        if not is_valid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="refresh 유효하지 않은 Refresh Token"
            )

        # 토큰 안의 옛 정보가 아니라 DB의 현재 회원 정보로 만든다. (탈퇴 회원 거부, 역할 변경 반영)
        user_in_db = await self.user_service.find_active_user(payload.id)
        if user_in_db is None:
            await self.delete_refresh_token(payload.id)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="refresh 존재하지 않는 회원"
            )

        return generate_access_token(UserClaimDTO.model_validate(user_in_db, from_attributes=True))



# 레포지토리 주입 팩토리 함수
def get_auth_service(
    redis_repo: RedisRepository = Depends(get_redis_repository),
    user_service: UserService = Depends(get_user_service)
):
    return AuthService(redis_repo, user_service)
