from pydantic import BaseModel
from app.enums.user_enum import UserSocialProvider
from app.schema.common_schema import BaseDTO


# 소셜 로그인 콜백에서 서버가 제공자(카카오/네이버/구글)에게 직접 받아온 사용자 정보
# (클라이언트가 보내는 값이 아니라 서버 내부에서만 만든다.)
class SocialLoginRequestDTO(BaseModel):
    email: str
    social_provider: UserSocialProvider
    social_id: str
    name: str | None = None  # 제공자가 준 이름 (동의하지 않았거나 없으면 None)


# 쿠키에서 꺼낸 토큰 묶음 / 발급한 토큰 묶음
# - refresh_max_age: 발급할 때만. 세션 만료까지 남은 초 (refresh_token 쿠키 max_age)
class JwtTokenDTO(BaseModel):
    access_token: str | None = None
    refresh_token: str | None = None
    refresh_max_age: int | None = None


# 모바일 앱: 딥링크로 받은 1회용 코드 -> 토큰 교환 요청 (POST /auth/mobile/token)
# - code_verifier(JSON 키 codeVerifier): 로그인 시작 때 보낸 code_challenge의 원본 (PKCE, RFC 7636)
#   형식 검사는 서비스가 한다. (형식이 틀려도 422가 아니라 코드를 지운 뒤 401)
class MobileTokenRequestDTO(BaseDTO):
    code: str
    code_verifier: str | None = None


# 모바일 앱: 코드 교환 응답 (앱은 쿠키를 못 쓰므로 토큰을 body로 받아 보관한다)
class MobileTokenResponseDTO(BaseDTO):
    access_token: str
    refresh_token: str


# 토큰 재발급 요청 (POST /auth/refresh)
# - 웹은 refresh_token 쿠키를 쓰므로 body를 보내지 않는다.
# - 모바일은 쿠키가 없으므로 body의 refreshToken을 쓴다.
class RefreshRequestDTO(BaseDTO):
    refresh_token: str | None = None


# 토큰 재발급 응답 data (웹은 쿠키를 쓰고 data는 무시한다)
# - refresh_token: 재발급마다 새 값으로 바뀐다(회전). 앱은 둘 다 저장해야 한다.
#   (REFRESH_ROTATION_MOBILE=false인 동안 모바일은 보낸 값과 같다)
class MobileAccessTokenResponseDTO(BaseDTO):
    access_token: str
    refresh_token: str
