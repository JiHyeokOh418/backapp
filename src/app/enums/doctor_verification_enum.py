from enum import Enum

class DoctorVerificationStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


# 승인 신청 서류 종류 (S3 키 verifications/{user_id}/{kind}/... 의 kind)
class VerificationFileKind(str, Enum):
    LICENSE = "license"        # 의사 면허증
    EMPLOYMENT = "employment"  # 재직증명서 (오너 신청)
