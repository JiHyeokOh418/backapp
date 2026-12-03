from sqlalchemy import BigInteger, String, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

# PostgreSQL의 Base를 상속받아서 서버가 켜질 때 동기화시킨다.
from app.infrastructure.postgresql import Base
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.doctor_verification_model import DoctorVerification

# 오너 신청 정보 (doctor_verifications와 1:1, 오너 신청일 때만 행이 있다)
class OwnerApplication(Base):
    __tablename__ = "owner_applications"

    verification_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("doctor_verifications.id", ondelete="CASCADE"), primary_key=True
    )  # 신청 ID
    employment_file_url: Mapped[str] = mapped_column(String(500), nullable=False)  # 재직증명서 파일 경로 (S3 키)

    # 관계 (새 모델 쪽에서만 단방향)
    verification: Mapped["DoctorVerification"] = relationship("DoctorVerification")
