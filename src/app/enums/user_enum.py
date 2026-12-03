from enum import Enum

class UserRole(str, Enum):
    PATIENT = "patient"
    DOCTOR = "doctor"

# 가입한 곳: 앱 = 환자, 웹 = 의사(승인 전 신청자 포함). 로그인할 수 있는 곳을 정한다.
class UserSignupChannel(str, Enum):
    APP = "app"
    WEB = "web"

class UserSocialProvider(str, Enum):
    KAKAO = "kakao"
    NAVER = "naver"
    GOOGLE = "google"

class UserGender(str, Enum):
    MALE = "male"
    FEMALE = "female"
