from datetime import datetime, timedelta, timezone
from sqlalchemy import BigInteger, String, Boolean, DateTime, Identity, ForeignKey, Index, Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.enums.consent_enum import ConsentType

# PostgreSQL의 Base를 상속받아서 서버가 켜질 때 동기화시킨다.
from app.infrastructure.postgresql import Base
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.user_model import User

KST = timezone(timedelta(hours=9)) # UTC+9

# 회원 정보제공 동의 이력 (append-only)
# - 행을 수정하지 않고 동의·거부·철회할 때마다 새 행을 insert 한다.
# - 현재 상태 = (user_id, consent_type)별 가장 최근 행 (created_at, id 순)
class UserConsent(Base):
    __tablename__ = "user_consents"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # 동의 이력 PK
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )  # 회원 ID
    consent_type: Mapped[ConsentType] = mapped_column(
        SQLEnum(ConsentType, native_enum=False, values_callable=lambda e: [m.value for m in e]),
        nullable=False
    )  # 동의 항목
    version: Mapped[str] = mapped_column(String(20), nullable=False)  # 동의한 동의서 버전
    agreed: Mapped[bool] = mapped_column(Boolean, nullable=False)  # True 동의 / False 거부·철회
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(KST)
    )  # 동의·철회 시각

    __table_args__ = (
        Index("ix_user_consents_user_type_created", "user_id", "consent_type", "created_at"),
    )

    # 관계
    user: Mapped["User"] = relationship("User", back_populates="consents")
