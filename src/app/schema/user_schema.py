from datetime import date, datetime, timedelta, timezone
from pydantic import BaseModel, Field, field_validator
from app.enums.user_enum import UserRole, UserSocialProvider, UserGender, UserSignupChannel
from app.schema.common_schema import BaseDTO

KST = timezone(timedelta(hours=9)) # UTC+9


# JWT payload에 담기는 사용자 정보 (내부용이라 snake_case 그대로 사용)
# 역할(role)을 담아두면 의사 전용 API 권한 체크를 DB 조회 없이 할 수 있다.
class UserClaimDTO(BaseModel):
    id: int
    email: str
    role: UserRole
    social_provider: UserSocialProvider


# 소셜 회원가입 (role은 기본값 PATIENT)
# - name이 None이면 레포지토리가 '익명유저{회원 id}'로 채운다. (users.name은 NOT NULL)
class UserCreateDTO(BaseModel):
    email: str
    social_provider: UserSocialProvider
    social_id: str
    role: UserRole = UserRole.PATIENT
    signup_channel: UserSignupChannel = UserSignupChannel.APP
    name: str | None = None


# 사용자 정보 응답 (social_id 등 민감 정보는 제외)
class UserResponseDTO(BaseDTO):
    id: int
    email: str
    nickname: str | None = None
    role: UserRole
    social_provider: UserSocialProvider
    name: str | None = None
    gender: UserGender | None = None
    birth_date: date | None = None
    doctor_id: int | None = None
    point_balance: int
    created_at: datetime


# 내 정보 수정 요청 (보낸 값만 수정: model_dump(exclude_unset=True))
# - nickname, name: users 컬럼이 VARCHAR(50)이라 50자를 넘으면 DB 오류(500) 대신 422로 거부한다.
class UserUpdateDTO(BaseDTO):
    nickname: str | None = Field(default=None, max_length=50)
    name: str | None = Field(default=None, max_length=50)
    gender: UserGender | None = None
    birth_date: date | None = None

    # 생년월일: 오늘(KST)보다 뒤일 수 없음 (mypage_schema.MyProfileUpdateDTO와 같은 규칙) -> 422
    @field_validator("birth_date")
    @classmethod
    def check_birth_date(cls, value):
        if value is not None and value > datetime.now(KST).date():
            raise ValueError("잘못된 생년월일이에요.")
        return value
