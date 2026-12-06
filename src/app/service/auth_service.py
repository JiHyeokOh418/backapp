import os
import json
import logging
import time
import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timezone
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, status
from app.repository.redis_repository import get_redis_repository, RedisRepository
from app.service.user_service import get_user_service, UserService
from app.util.jwt_token_util import (
    parse_refresh_token, get_session_id, generate_access_token, generate_refresh_token,
    ACCESS_TOKEN_EXPIRE_SECONDS, REFRESH_TOKEN_EXPIRE_SECONDS
)
from app.schema.auth_schema import JwtTokenDTO, SocialLoginRequestDTO
from app.schema.user_schema import UserClaimDTO, UserCreateDTO
from app.enums.user_enum import UserRole, UserSignupChannel
from app.security import app_env

load_dotenv()
logger = logging.getLogger(__name__)
TOKEN_BLACKLIST_PREFIX = os.getenv("TOKEN_BLACKLIST_PREFIX", "blacklist:")
# 로그인 세션 (기기마다 1개)
# - refresh_session:{user_id}:{session_id} -> 해시 {hash: 현재 refresh의 sha256, client, createdAt, expiresAt}, TTL = 세션 만료까지
# - user_sessions:{user_id} -> 정렬 집합 (member = session_id, score = 만든 시각). 전체 로그아웃·개수 상한용
# - refresh 토큰 원문은 저장하지 않는다.
REFRESH_SESSION_PREFIX = "refresh_session:"
USER_SESSIONS_PREFIX = "user_sessions:"
# 관리자가 웹으로 로그인한 세션의 refresh 만료(초). access(30분)와 일반 회원·의사(14일)는 그대로다.
ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS = int(os.getenv("ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS", str(60 * 60 * 8)))  # 8시간
MAX_SESSIONS_PER_USER = int(os.getenv("MAX_SESSIONS_PER_USER", "10"))  # 넘으면 가장 오래된 세션부터 지운다

# refresh 회전 (재발급마다 refresh도 새로 발급, 옛 refresh가 다시 오면 탈취로 보고 그 세션을 끊는다)
# - refresh_grace:{user_id}:{session_id} -> 방금 발급한 새 토큰 묶음(JSON), TTL = 유예 시간
#   웹 여러 탭·네트워크 재시도로 옛 토큰이 거의 동시에 다시 오면 같은 묶음을 돌려준다.
#   (같은 묶음을 돌려주려면 원문이 필요해서 유예 시간 동안만 원문을 둔다)
REFRESH_GRACE_PREFIX = "refresh_grace:"
REFRESH_REUSE_GRACE_SECONDS = max(int(os.getenv("REFRESH_REUSE_GRACE_SECONDS", "30")), 1)
# 모바일 세션도 회전할지. 모바일 앱이 재발급 응답의 refreshToken을 저장하도록 배포된 뒤 true로 바꾼다.
# (false면 모바일 재발급은 받은 refresh를 그대로 돌려준다. 웹은 쿠키라 항상 회전한다)
REFRESH_ROTATION_MOBILE = os.getenv("REFRESH_ROTATION_MOBILE", "false").lower() == "true"

# 저장된 해시가 지금 받은 refresh의 해시와 같을 때만 새 해시로 바꾸고 유예 묶음을 저장한다. (동시 재발급 중 한 번만 성공)
# KEYS: 세션 키, 유예 키 / ARGV: 옛 해시, 새 해시, 새 토큰 묶음 JSON, 유예 시간
ROTATE_SESSION_SCRIPT = """
if redis.call('HGET', KEYS[1], 'hash') ~= ARGV[1] then return 0 end
redis.call('HSET', KEYS[1], 'hash', ARGV[2], 'prevHash', ARGV[1])
redis.call('SET', KEYS[2], ARGV[3], 'EX', ARGV[4])
return 1
"""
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

# 모바일 로그인 PKCE (RFC 7636, S256만)
# - 앱이 만든 verifier의 sha256(base64url, 패딩 없음) = challenge. 시작 때 challenge, 코드 교환 때 verifier를 보낸다.
# - 딥링크로 넘어간 1회용 코드를 다른 앱이 가로채도 verifier가 없으면 교환할 수 없다.
PKCE_METHOD_S256 = "S256"
PKCE_CHALLENGE_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")      # sha256 32바이트의 base64url
PKCE_VERIFIER_PATTERN = re.compile(r"[A-Za-z0-9._~-]{43,128}")  # RFC 7636 4.1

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


    # ---------- 로그인 세션 ----------
    @staticmethod
    def _session_key(user_id: int, session_id: str) -> str:
        return f"{REFRESH_SESSION_PREFIX}{user_id}:{session_id}"

    @staticmethod
    def _grace_key(user_id: int, session_id: str) -> str:
        return f"{REFRESH_GRACE_PREFIX}{user_id}:{session_id}"

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()


    # 세션을 만들고 access·refresh 토큰 발급
    # - client: web / mobile (회전 여부·관리자 세션 판단에 쓴다)
    # - ttl: 세션 수명(초). 재발급해도 늘어나지 않는다. (절대 만료)
    async def _create_session(self, claims: UserClaimDTO, client: str, ttl: int) -> JwtTokenDTO:
        await self._trim_sessions(claims.id)

        session_id = secrets.token_urlsafe(16)
        now = int(time.time())
        expires_at = now + ttl

        refresh_token = generate_refresh_token(claims, session_id, datetime.fromtimestamp(expires_at, timezone.utc))
        try:
            await self.redis_repo.hset(
                self._session_key(claims.id, session_id),
                {
                    "hash": self._hash_token(refresh_token),
                    "client": client,
                    "createdAt": now,
                    "expiresAt": expires_at
                },
                ex=ttl
            )
            await self.redis_repo.zadd(  # score는 소수점까지 (같은 초에 만든 세션도 순서가 맞도록)
                f"{USER_SESSIONS_PREFIX}{claims.id}", session_id, time.time(), ex=REFRESH_TOKEN_EXPIRE_SECONDS
            )
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="_create_session 오류"
            )

        return JwtTokenDTO(
            access_token=generate_access_token(claims, session_id),
            refresh_token=refresh_token,
            refresh_max_age=ttl
        )


    # 새 세션을 만들기 전에 정리: 만료된 세션 id를 목록에서 빼고, 상한을 넘으면 오래된 세션부터 지운다.
    async def _trim_sessions(self, user_id: int) -> None:
        sessions_key = f"{USER_SESSIONS_PREFIX}{user_id}"
        session_ids = await self.redis_repo.zrange(sessions_key)

        alive = []
        for session_id in session_ids:
            if await self.redis_repo.exists(self._session_key(user_id, session_id)):
                alive.append(session_id)
            else:
                await self.redis_repo.zrem(sessions_key, session_id)

        overflow = len(alive) - (MAX_SESSIONS_PER_USER - 1)  # 새로 만들 1개 자리
        for session_id in alive[:max(overflow, 0)]:
            await self.revoke_session(user_id, session_id)


    # 세션 1개 삭제 (로그아웃, 재사용 감지, 탈퇴 회원)
    async def revoke_session(self, user_id: int, session_id: str) -> None:
        await self.redis_repo.delete_many(self._session_key(user_id, session_id), self._grace_key(user_id, session_id))
        await self.redis_repo.zrem(f"{USER_SESSIONS_PREFIX}{user_id}", session_id)


    # 그 회원의 모든 세션 삭제 (탈퇴). client를 주면 그 클라이언트 세션만 (관리자 해제 -> web)
    async def revoke_all_sessions(self, user_id: int, client: str | None = None) -> None:
        sessions_key = f"{USER_SESSIONS_PREFIX}{user_id}"
        for session_id in await self.redis_repo.zrange(sessions_key):
            if client is not None:
                session = await self.redis_repo.hgetall(self._session_key(user_id, session_id))
                if session and session.get("client") != client:
                    continue
            await self.revoke_session(user_id, session_id)

        if client is None:
            await self.redis_repo.delete(sessions_key)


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
    # - codeChallenge: (모바일) PKCE challenge. 콜백이 1회용 코드와 함께 저장하고, 코드 교환 때 verifier와 비교한다.
    #   웹은 받지도 저장하지도 않는다.
    async def issue_oauth_state(
        self,
        client: str = OAUTH_CLIENT_WEB,
        redirect_uri: str | None = None,
        callback_uri: str | None = None,
        code_challenge: str | None = None,
        code_challenge_method: str | None = None
    ) -> str:
        oauth_context: dict = {"client": client}

        if client == OAUTH_CLIENT_MOBILE:
            self.validate_mobile_redirect_uri(redirect_uri)
            oauth_context["redirectUri"] = redirect_uri
            if self.validate_code_challenge(code_challenge, code_challenge_method):
                oauth_context["codeChallenge"] = code_challenge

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


    # 모바일 PKCE challenge 검사 -> 저장할 challenge가 있으면 True
    # - method는 S256만, challenge는 base64url 43자. 아니면 400
    # - challenge 없음: 운영은 400, 개발은 옛 앱을 위해 경고만 남기고 PKCE 없이 진행 (이때 교환은 verifier 없이 된다)
    @staticmethod
    def validate_code_challenge(code_challenge: str | None, code_challenge_method: str | None) -> bool:
        if not code_challenge:
            if app_env.IS_PRODUCTION:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="validate_code_challenge code_challenge가 필요합니다."
                )
            logger.warning("모바일 로그인 PKCE 없음 (개발 환경이라 허용)")
            return False

        if code_challenge_method != PKCE_METHOD_S256 or not PKCE_CHALLENGE_PATTERN.fullmatch(code_challenge):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="validate_code_challenge code_challenge_method는 S256, code_challenge는 base64url 43자여야 합니다."
            )
        return True


    # 콜백으로 돌아온 state 검증 (1회용) -> 발급할 때 저장한 oauth_context 반환
    # - state가 없거나 만료·재사용이면 None (라우터가 로그인 화면으로 돌려보낸다)
    async def validate_oauth_state(self, state: str | None) -> dict | None:
        saved = await self.redis_repo.pop(f"{OAUTH_STATE_PREFIX}{state}") if state else None
        return self._parse_oauth_context(saved)


    # state를 지우지 않고 읽기만 한다. (콜백이 레이트 리밋에 걸렸을 때 어느 클라이언트로 돌려보낼지 알기 위해)
    # - 지우지 않으므로 사용자가 잠시 뒤 다시 시도하면 남은 유효시간(5분) 안에서 같은 state로 이어갈 수 있다.
    #   state는 여전히 validate_oauth_state에서 한 번만 쓰인다.
    async def peek_oauth_state(self, state: str | None) -> dict | None:
        saved = await self.redis_repo.get(f"{OAUTH_STATE_PREFIX}{state}") if state else None
        return self._parse_oauth_context(saved)


    # redis에 저장한 state 값 -> oauth_context (없으면 None)
    @staticmethod
    def _parse_oauth_context(saved: str | None) -> dict | None:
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
    # - redis 값: {"tokens": 토큰 묶음, "codeChallenge": 로그인 시작 때 받은 challenge 또는 null}
    async def issue_mobile_login_code(self, tokens: JwtTokenDTO, code_challenge: str | None = None) -> str:
        code = secrets.token_urlsafe(32)
        key = f"{OAUTH_MOBILE_CODE_PREFIX}{code}"
        value = json.dumps({"tokens": tokens.model_dump(mode="json"), "codeChallenge": code_challenge})
        await self.redis_repo.set(key, value, ex=OAUTH_MOBILE_CODE_EXPIRE_SECONDS)
        return code


    # 모바일 로그인 코드 -> 토큰 교환 (1회용: 꺼내면서 바로 삭제)
    # - 코드를 먼저 꺼내 지운 뒤 verifier를 비교한다. 틀린 verifier로 시도해도 코드가 사라져 반복 추측을 막는다.
    # - 어느 단계에서 실패해도 같은 401이다. (코드·verifier·challenge는 로그에 남기지 않는다)
    async def exchange_mobile_login_code(self, code: str, code_verifier: str | None = None) -> JwtTokenDTO:
        saved = await self.redis_repo.pop(f"{OAUTH_MOBILE_CODE_PREFIX}{code}") if code else None
        tokens = self._verify_mobile_login_code(saved, code_verifier) if saved is not None else None
        if tokens is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="exchange_mobile_login_code 유효하지 않은 코드"
            )

        return tokens


    # 꺼낸 코드 값 + verifier -> 토큰 묶음 (실패하면 None)
    # - challenge가 있으면: verifier가 형식에 맞고 base64url(sha256(verifier)) == challenge여야 한다. (환경과 관계없음)
    # - challenge가 없으면(개발 환경의 옛 앱): verifier 없이 교환. 운영은 시작 단계에서 막지만 여기서도 거부한다.
    # - 이 배포 전 형식(토큰 JSON만)은 1분이면 만료되므로 그냥 거부한다.
    @staticmethod
    def _verify_mobile_login_code(saved: str, code_verifier: str | None) -> JwtTokenDTO | None:
        try:
            value = json.loads(saved)
            tokens = JwtTokenDTO.model_validate(value["tokens"])
        except (ValueError, TypeError, KeyError):
            return None

        code_challenge = value.get("codeChallenge")
        if not code_challenge:
            return None if app_env.IS_PRODUCTION else tokens

        if not code_verifier or not PKCE_VERIFIER_PATTERN.fullmatch(code_verifier):
            return None
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        return tokens if hmac.compare_digest(expected, code_challenge) else None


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

        # 3. 세션 만들기 + JWT 토큰 발급
        # - 가입한 곳(signup_channel)과 로그인한 곳은 같다. (다르면 can_login_from이 먼저 막는다)
        client = OAUTH_CLIENT_MOBILE if signup_channel == UserSignupChannel.APP else OAUTH_CLIENT_WEB
        ttl = REFRESH_TOKEN_EXPIRE_SECONDS

        # 관리자의 웹 로그인: 세션을 짧게 하고 기록을 남긴다. (토큰·이메일·IP는 남기지 않는다)
        if user_in_db and client == OAUTH_CLIENT_WEB and await self.user_service.is_admin(claims.id):
            ttl = ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS
            logger.info("관리자 웹 로그인: user_id=%s provider=%s", claims.id, claims.social_provider.value)

        return await self._create_session(claims, client, ttl)


    # 로그아웃: 이 세션만 끊는다. (같은 계정의 다른 기기는 그대로)
    async def logout(self, user_id: int, tokens: JwtTokenDTO) -> None:
        if tokens.access_token:
            await self.save_blacklisted_token(tokens.access_token)

        session_id = get_session_id(tokens.access_token) or get_session_id(tokens.refresh_token)
        if session_id:
            await self.revoke_session(user_id, session_id)


    # 전체 로그아웃 (탈퇴): 모든 기기의 세션을 끊는다.
    async def logout_all(self, user_id: int, tokens: JwtTokenDTO) -> None:
        if tokens.access_token:
            await self.save_blacklisted_token(tokens.access_token)
        await self.revoke_all_sessions(user_id)


    # 토큰 재발급 (회전)
    # - refresh 토큰의 세션이 살아 있고, 저장된 해시와 같아야 한다.
    # - 새 토큰은 DB의 현재 회원 정보로 만든다. (탈퇴 회원 거부, 역할 변경 반영)
    # - access와 refresh를 둘 다 새로 발급한다. refresh 만료는 처음 로그인 기준 그대로다. (절대 만료)
    # - 이미 교체된 옛 refresh: 유예 시간 안이면 방금 발급한 묶음을 그대로, 지나면 탈취로 보고 세션 삭제 + 401
    async def refresh(self, refresh_token: str | None, _retried: bool = False) -> JwtTokenDTO:
        if not refresh_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="refresh Refresh Token이 없습니다."
            )

        try:
            # access 토큰, 세션 id가 없는 옛 형식 토큰도 여기서 거부된다.
            claims, session_id = parse_refresh_token(refresh_token)
        except Exception:
            raise self._invalid_refresh()

        session_key = self._session_key(claims.id, session_id)
        grace_key = self._grace_key(claims.id, session_id)
        session = await self.redis_repo.hgetall(session_key)
        if not session:
            raise self._invalid_refresh()

        token_hash = self._hash_token(refresh_token)
        if session.get("hash") != token_hash:
            if session.get("prevHash") == token_hash:
                grace_tokens = await self.redis_repo.get(grace_key)
                if grace_tokens:
                    return JwtTokenDTO.model_validate_json(grace_tokens)

            # 교체된 refresh가 유예 뒤에 다시 왔다 -> 탈취로 보고 이 세션을 끊는다. (토큰·이메일은 남기지 않는다)
            logger.warning("refresh 토큰 재사용 감지: user_id=%s -> 세션 삭제", claims.id)
            await self.revoke_session(claims.id, session_id)
            raise self._invalid_refresh()

        user_in_db = await self.user_service.find_active_user(claims.id)
        if user_in_db is None:
            await self.revoke_session(claims.id, session_id)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="refresh 존재하지 않는 회원"
            )

        new_claims = UserClaimDTO.model_validate(user_in_db, from_attributes=True)
        expires_at = int(session["expiresAt"])
        access_token = generate_access_token(new_claims, session_id)
        refresh_max_age = max(expires_at - int(time.time()), 0)

        # 회전하지 않는 모바일 세션 (REFRESH_ROTATION_MOBILE=false): refresh는 그대로
        if session.get("client") == OAUTH_CLIENT_MOBILE and not REFRESH_ROTATION_MOBILE:
            return JwtTokenDTO(access_token=access_token, refresh_token=refresh_token, refresh_max_age=refresh_max_age)

        new_refresh_token = generate_refresh_token(
            new_claims, session_id, datetime.fromtimestamp(expires_at, timezone.utc)
        )
        tokens = JwtTokenDTO(access_token=access_token, refresh_token=new_refresh_token, refresh_max_age=refresh_max_age)

        rotated = await self.redis_repo.eval(
            ROTATE_SESSION_SCRIPT,
            [session_key, grace_key],
            [token_hash, self._hash_token(new_refresh_token), tokens.model_dump_json(), REFRESH_REUSE_GRACE_SECONDS]
        )
        if not rotated:
            # 거의 동시에 온 다른 요청이 먼저 교체했다 -> 한 번 더 보면 유예 묶음을 받는다.
            if _retried:
                raise self._invalid_refresh()
            return await self.refresh(refresh_token, _retried=True)

        return tokens


    @staticmethod
    def _invalid_refresh() -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="refresh 유효하지 않은 Refresh Token"
        )



# 레포지토리 주입 팩토리 함수
def get_auth_service(
    redis_repo: RedisRepository = Depends(get_redis_repository),
    user_service: UserService = Depends(get_user_service)
):
    return AuthService(redis_repo, user_service)
