from enum import Enum

# 진료 후 선택 (연결-09, S10)
class AppointmentFollowupChoice(str, Enum):
    REGISTER = "register"   # 이 의사를 담당으로 등록
    ONCE = "once"           # 이번 한 번만
