from enum import Enum

# 의사 신청 종류 (owner_applications 행이 있으면 owner)
class VerificationRequestType(str, Enum):
    OWNER = "owner"
    DOCTOR = "doctor"


# 정지 대상 종류 (doctor=users.id, hospital=hospitals.hospital_id)
class SuspensionTargetType(str, Enum):
    DOCTOR = "doctor"
    HOSPITAL = "hospital"


# 처리자 종류
class MemberActorType(str, Enum):
    ADMIN = "admin"
    OWNER = "owner"


# 처리 대상 종류 (verification=doctor_verifications.id, doctor=users.id, hospital=hospitals.hospital_id)
class MemberActionTargetType(str, Enum):
    VERIFICATION = "verification"
    DOCTOR = "doctor"
    HOSPITAL = "hospital"


# 처리 내용
class MemberAction(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"
    SUSPEND = "suspend"
    RESUME = "resume"
    LEAVE = "leave"
    ASSIGN_OWNER = "assign_owner"
