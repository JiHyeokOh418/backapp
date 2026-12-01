from datetime import datetime, timedelta, timezone
from sqlalchemy import BigInteger, DateTime, Identity, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

# PostgreSQL의 Base를 상속받아서 서버가 켜질 때 동기화시킨다.
from app.infrastructure.postgresql import Base
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.user_model import User
    from app.models.hospital_model import Hospital

KST = timezone(timedelta(hours=9)) # UTC+9

# 병원 오너 (병원당 1명, 회원당 1병원)
class HospitalOwner(Base):
    __tablename__ = "hospital_owners"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # PK
    hospital_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("hospitals.hospital_id", ondelete="RESTRICT"), nullable=False, unique=True
    )  # 병원 ID (병원당 오너 1명)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )  # 오너 회원 ID (승인된 의사)
    assigned_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("admins.id", ondelete="SET NULL")
    )  # 오너를 승인·재지정한 관리자
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(KST)
    )  # 오너로 지정된 시각

    # 관계 (새 모델 쪽에서만 단방향)
    user: Mapped["User"] = relationship("User")
    hospital: Mapped["Hospital"] = relationship("Hospital")
