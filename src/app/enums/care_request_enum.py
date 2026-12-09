from enum import Enum

class CareRequestMode(str, Enum):
    NEARBY = "nearby"
    DIRECT = "direct"

class CareRequestType(str, Enum):
    CONSULT = "consult"
    TREATMENT = "treatment"

class CareRequestStatus(str, Enum):
    REQUESTED = "requested"
    CONTACTING = "contacting"
    CONNECTED = "connected"
    BOOKED = "booked"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    CRISIS = "crisis"   # 기존 행·모바일 타입 호환용. 12-09 결정 D5 이후 새로 만들지 않는다 (crisis_guide 플래그로 대신)
