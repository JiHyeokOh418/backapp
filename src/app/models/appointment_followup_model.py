from datetime import datetime, timedelta, timezone
from sqlalchemy import BigInteger, DateTime, Identity, ForeignKey, Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column
from app.enums.appointment_followup_enum import AppointmentFollowupChoice

# PostgreSQL의 Base를 상속받아서 서버가 켜질 때 동기화시킨다.
from app.infrastructure.postgresql import Base

KST = timezone(timedelta(hours=9)) # UTC+9

# 진료 후 선택 기록 (연결-09, S10) - 2026-12-06 추가
# - 기존 테이블을 바꾸지 않기로 해서(12-01 팀 결정) 새 테이블에 둔다.
# - 예약당 1건 (UNIQUE): 동시에 두 번 눌러도 1건만 남는다.
class AppointmentFollowup(Base):
    __tablename__ = "appointment_followups"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # ID
    appointment_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("appointments.appointment_id", ondelete="CASCADE"), nullable=False, unique=True
    )  # 예약 ID
    patient_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )  # 환자 ID
    choice: Mapped[AppointmentFollowupChoice] = mapped_column(
        SQLEnum(AppointmentFollowupChoice, native_enum=False, length=16,
                values_callable=lambda e: [m.value for m in e]),
        nullable=False
    )  # 선택 (register / once)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(KST)
    )  # 선택 시각
