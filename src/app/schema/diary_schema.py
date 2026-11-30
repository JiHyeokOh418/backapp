from datetime import date, datetime
from typing import Annotated
from pydantic import BeforeValidator, ConfigDict, Field, StringConstraints
from app.schema.common_schema import BaseDTO
from app.schema.calendar_schema import CalendarMoodDTO

# 마음 일기 요청/응답 DTO
# 규칙: BaseDTO 상속, XxxCreateDTO / XxxUpdateDTO / XxxResponseDTO 이름 사용


# DB에 저장할 수 없는 문자(NUL, 잘린 이모지 같은 짝 없는 surrogate)를 지운다. (그대로 두면 500)
def _remove_unstorable(value: object) -> object:
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    return value


# 일기 본문: 저장할 수 없는 문자와 앞뒤 공백을 지운 뒤 1~5000자 (공백만 있으면 422)
DiaryContent = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=5000),
    BeforeValidator(_remove_unstorable)    # StringConstraints 뒤에 둬야 두 규칙이 모두 적용된다.
]

# 일기 날짜: 1900-01-01부터 (0001-01-01 같은 값은 시간대 변환에서 500)
DiaryDate = Annotated[date, Field(ge=date(1900, 1, 1))]


# 일기 작성 요청
class DiaryCreateDTO(BaseDTO):
    model_config = ConfigDict(extra="forbid")    # 모르는 필드(오타)는 422

    # 일기 날짜 (보내지 않으면 오늘, 한국 시간 기준)
    diary_date: DiaryDate | None = None
    content: DiaryContent


# 일기 수정 요청 (보낸 값만 수정)
class DiaryUpdateDTO(BaseDTO):
    model_config = ConfigDict(extra="forbid")

    diary_date: DiaryDate | None = None
    content: DiaryContent | None = None


# 일기 응답 (AI 분석 결과는 환자에게 노출하지 않는다.)
class DiaryResponseDTO(BaseDTO):
    diary_id: int
    diary_date: date
    content: str
    created_at: datetime
    updated_at: datetime | None = None    # 고친 적이 없으면 null


# 일기를 쓰고 받은 도장 (일기 1개 = 도장 1개)
class DiaryStampDTO(BaseDTO):
    stamp_date: date              # 도장이 찍힌 날 (일기 날짜)
    week_stamp_count: int         # 그 날짜가 속한 주(월~일)의 도장 수
    total_stamp_count: int        # 지금까지 모은 도장 수


# 일기 작성 응답
class DiaryCreateResponseDTO(DiaryResponseDTO):
    stamp: DiaryStampDTO


# 일기 카드 1장 (목록, 일기 화면의 "지난 일기")
class DiaryItemResponseDTO(DiaryResponseDTO):
    # 그날 환자가 직접 남긴 기분 (배지 표시용, 기록이 없으면 null)
    mood: CalendarMoodDTO | None = None


# ===== 일기 화면 =====

# 이번 주 기록의 하루 칸
class DiaryWeekDayDTO(BaseDTO):
    date: date
    is_today: bool
    has_diary: bool
    has_stamp: bool               # 도장 표시 여부
    diary_id: int | None = None


# 이번 주 기록 (월요일 ~ 일요일)
class DiaryWeekDTO(BaseDTO):
    written_count: int            # "4일 작성"
    stamp_count: int              # 이번 주에 받은 도장 수
    days: list[DiaryWeekDayDTO]   # 항상 7칸


# 일기 화면 응답
class DiaryHomeResponseDTO(BaseDTO):
    nickname: str | None = None          # 인사말용
    today: date                          # 오늘 (KST)
    today_diary_id: int | None = None    # 있으면 "오늘 일기 쓰기" 대신 고치기로 이동
    week: DiaryWeekDTO
    total_stamp_count: int               # 지금까지 모은 도장 수
    recent_diaries: list[DiaryItemResponseDTO]  # 최신 날짜순 (오늘 일기 포함)
