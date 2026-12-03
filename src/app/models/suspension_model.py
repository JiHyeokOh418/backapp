from datetime import datetime, timedelta, timezone
from sqlalchemy import BigInteger, Text, DateTime, Identity, ForeignKey, Index, text, Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column
from app.enums.admin_enum import SuspensionTargetType

# PostgreSQL의 Base를 상속받아서 서버가 켜질 때 동기화시킨다.
from app.infrastructure.postgresql import Base

KST = timezone(timedelta(hours=9)) # UTC+9

# 정지 기록 (lifted_at이 NULL이면 정지 중)
# - target_id는 FK가 아니다 (doctor=users.id, hospital=hospitals.hospital_id). 대상 확인은 서비스에서 한다.
class Suspension(Base):
    __tablename__ = "suspensions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # PK
    target_type: Mapped[SuspensionTargetType] = mapped_column(
        SQLEnum(SuspensionTargetType, native_enum=False, values_callable=lambda e: [m.value for m in e]),
        nullable=False
    )  # 대상 종류
    target_id: Mapped[int] = mapped_column(BigInteger, nullable=False)  # 대상 ID
    reason: Mapped[str] = mapped_column(Text, nullable=False)  # 정지 사유
    created_by: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("admins.id", ondelete="RESTRICT"), nullable=False
    )  # 정지한 관리자 (정지 기록이 관리자 삭제와 함께 사라지지 않게 RESTRICT)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(KST)
    )  # 정지 시각
    lifted_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("admins.id", ondelete="SET NULL")
    )  # 해제한 관리자
    lifted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 해제 시각 (NULL이면 정지 중)

    __table_args__ = (
        Index(
            "uix_suspensions_target_active", "target_type", "target_id",
            unique=True, postgresql_where=text("lifted_at IS NULL")
        ),
    )
