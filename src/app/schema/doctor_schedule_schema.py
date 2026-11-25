from typing import Literal
from pydantic import AwareDatetime, Field, field_validator
from app.enums.schedule_enum import ScheduleType
from app.schema.common_schema import BaseDTO
from app.schema.calendar_schema import KstDateTime, _strip_title

# 의사가 다룰 수 있는 일정 종류 (결정-23). personal·appointment는 받지 않는다(422)
DoctorScheduleType = Literal["counseling", "notice", "exam"]


# 일정 1건 (의사 화면)
class DoctorScheduleResponseDTO(BaseDTO):
    schedule_id: int
    schedule_type: ScheduleType       # counseling·notice·exam
    title: str
    memo: str | None = None
    start_at: KstDateTime
    end_at: KstDateTime | None = None
    remind_at: KstDateTime | None = None
    appointment_id: int | None = None  # 예약에서 생긴 검사 일정이면 예약 id
    created_by: int                    # 등록한 의사 id
    editable: bool                     # 내가 등록했고 예약과 무관한 일정만 true


# 일정 등록 (시각은 +09:00 같은 시간대를 꼭 붙인다)
class DoctorScheduleCreateDTO(BaseDTO):
    schedule_type: DoctorScheduleType
    title: str = Field(max_length=100)
    start_at: AwareDatetime
    end_at: AwareDatetime | None = None
    memo: str | None = Field(default=None, max_length=255)
    remind_at: AwareDatetime | None = None

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        return _strip_title(value)


# 일정 수정 (보낸 값만 수정: model_dump(exclude_unset=True))
# - 끝 시각·메모·알림을 지우려면 null을 보낸다. 종류·제목·시작은 null 불가(400)
class DoctorScheduleUpdateDTO(BaseDTO):
    schedule_type: DoctorScheduleType | None = None
    title: str | None = Field(default=None, max_length=100)
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    memo: str | None = Field(default=None, max_length=255)
    remind_at: AwareDatetime | None = None

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str | None) -> str | None:
        return _strip_title(value)
