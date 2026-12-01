from datetime import datetime, timedelta, timezone
from sqlalchemy import BigInteger, Text, DateTime, Identity, ForeignKey, Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column
from app.enums.admin_enum import MemberActorType, MemberActionTargetType, MemberAction

# PostgreSQL의 Base를 상속받아서 서버가 켜질 때 동기화시킨다.
from app.infrastructure.postgresql import Base

KST = timezone(timedelta(hours=9)) # UTC+9

# 회원 처리 기록 (승인·반려·정지·해제·오너 지정)
# - 쌓기만 하는 기록이다. 수정·삭제 코드를 만들지 않는다.
class MemberActionLog(Base):
    __tablename__ = "member_action_logs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # PK
    actor_user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )  # 처리한 관리자 또는 오너의 회원 ID
    actor_type: Mapped[MemberActorType] = mapped_column(
        SQLEnum(MemberActorType, native_enum=False, values_callable=lambda e: [m.value for m in e]),
        nullable=False
    )  # 처리자 종류
    target_type: Mapped[MemberActionTargetType] = mapped_column(
        SQLEnum(MemberActionTargetType, native_enum=False, values_callable=lambda e: [m.value for m in e]),
        nullable=False
    )  # 대상 종류
    target_id: Mapped[int] = mapped_column(BigInteger, nullable=False)  # 대상 ID
    action: Mapped[MemberAction] = mapped_column(
        SQLEnum(MemberAction, native_enum=False, values_callable=lambda e: [m.value for m in e]),
        nullable=False
    )  # 처리 내용
    reason: Mapped[str | None] = mapped_column(Text)  # 반려·정지 사유
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(KST)
    )  # 처리 시각
