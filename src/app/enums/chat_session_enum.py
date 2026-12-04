from enum import Enum

class ChatSessionStatus(str, Enum):
    SCHEDULED = "scheduled"
    ACTIVE = "active"
    ENDED = "ended"
    ABANDONED = "abandoned"
    MISSED = "missed"
    CANCELLED = "cancelled"

class ChatSessionEndReason(str, Enum):
    USER = "user"
    COMPLETED = "completed"
    TIMEOUT = "timeout"
    SAFETY = "safety"

class ChatSessionSummaryStatus(str, Enum):
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    SKIPPED = "skipped"

# 세션 종류 (chat_sessions.session_type, VARCHAR(10)이라 값은 10자 이하)
# - 시간대 세션(아침/점심/저녁/밤): 일일 배치가 서비스 하루(date_util.service_day_range) 안에 만든다.
#   시간대 경계: 아침 06:00 시작, 밤은 다음날 04:00 마감. 나머지 경계는 조정 예정
# - ASSESSMENT: 척도 검사 세션 (현재 PHQ-9). 프롬프트·체크리스트는 session_type 기준으로 고른다.
# - INTAKE: 초진 전 사전 문진 (의사가 등록, 유지)
# - COUNSELING: 기존 하루 1회 일반 상담. 시간대 세션으로 옮긴 뒤 데이터 변환과 함께 제거 예정
class ChatSessionType(str, Enum):
    MORNING = "morning"         # 아침
    LUNCH = "lunch"             # 점심
    EVENING = "evening"         # 저녁
    NIGHT = "night"             # 밤
    ASSESSMENT = "assessment"   # 척도 검사 (PHQ-9)
    INTAKE = "intake"           # 사전 문진
    COUNSELING = "counseling"   # (제거 예정) 기존 일반 상담

class ChatExpression(str, Enum):
    DEFAULT = "default"       # 기본
    SMILE = "smile"           # 미소
    BIG_SMILE = "big_smile"   # 활짝 웃음
    SAD = "sad"