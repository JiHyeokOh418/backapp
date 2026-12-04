import os
import secrets
from dotenv import load_dotenv
from datetime import timedelta, datetime, timezone
from jose import jwt, JWTError
from app.schema.user_schema import UserClaimDTO

load_dotenv()

SECRET_KEY = os.getenv("SECRET_KEY")
ALGORITHM = os.getenv("ALGORITHM")

# 토큰 만료 시간(초). JWT exp, 쿠키 max_age, redis 세션 TTL, 블랙리스트 TTL이 이 값을 쓴다.
ACCESS_TOKEN_EXPIRE_SECONDS = 60 * 30             # 30분
REFRESH_TOKEN_EXPIRE_SECONDS = 60 * 60 * 24 * 14  # 14일 (관리자 웹 세션은 auth_service의 ADMIN_REFRESH_TOKEN_EXPIRE_SECONDS)

# 토큰 종류 (payload의 typ). access로 재발급하거나 refresh로 API를 부르는 것을 막는다.
TOKEN_TYPE_ACCESS = "access"
TOKEN_TYPE_REFRESH = "refresh"


# - jti: 토큰마다 다른 값. refresh는 재발급해도 회원 정보·세션 id·만료가 같아서, 이것이 없으면 회전해도 같은 토큰이 나온다.
def _encode(user_claim: UserClaimDTO, token_type: str, session_id: str | None, expire: datetime) -> str:
    claims = user_claim.model_dump(mode="json")  # Enum -> 문자열
    return jwt.encode(
        {**claims, "typ": token_type, "sid": session_id, "jti": secrets.token_urlsafe(8), "exp": expire},
        SECRET_KEY,
        algorithm=ALGORITHM
    )


# 1. access_token 생성 (30분)
# - session_id: 로그인 세션 id (로그아웃 때 그 세션만 지운다). 테스트용 토큰은 None이어도 된다.
def generate_access_token(user_claim: UserClaimDTO, session_id: str | None = None) -> str:
    expire = datetime.now(timezone.utc) + timedelta(seconds=ACCESS_TOKEN_EXPIRE_SECONDS)
    return _encode(user_claim, TOKEN_TYPE_ACCESS, session_id, expire)


# 2. refresh_token 생성
# - expires_at: 세션 만료 시각 (처음 로그인 기준으로 고정, 재발급해도 늘어나지 않는다)
def generate_refresh_token(user_claim: UserClaimDTO, session_id: str, expires_at: datetime) -> str:
    return _encode(user_claim, TOKEN_TYPE_REFRESH, session_id, expires_at)


def _decode(token: str, token_type: str) -> dict:
    payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    # typ가 없으면(이 배포 전 형식) access·refresh 모두 거부한다 -> 배포 직후 기존 사용자는 즉시 다시 로그인
    if payload.get("typ") != token_type:
        raise JWTError("토큰 종류가 다릅니다.")
    return payload


# 3. access_token -> 회원 정보 (refresh 토큰·옛 형식 토큰이면 예외)
def parse_token(token: str) -> UserClaimDTO:
    # exp·typ·sid 등 claim 외의 키는 무시된다.
    return UserClaimDTO.model_validate(_decode(token, TOKEN_TYPE_ACCESS))


# 4. refresh_token -> (회원 정보, 세션 id) (access 토큰·세션 id 없는 옛 형식이면 예외)
def parse_refresh_token(token: str) -> tuple[UserClaimDTO, str]:
    payload = _decode(token, TOKEN_TYPE_REFRESH)
    if not payload.get("sid"):
        raise JWTError("세션 id가 없습니다.")
    return UserClaimDTO.model_validate(payload), payload["sid"]


# 5. 토큰의 세션 id (로그아웃용). 읽을 수 없거나 없으면 None
def get_session_id(token: str | None) -> str | None:
    if not token:
        return None
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM]).get("sid")
    except JWTError:
        return None
