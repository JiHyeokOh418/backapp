from datetime import datetime
from app.schema.common_schema import BaseDTO


# B5 소속 의사 목록 1행
# - is_suspended: 의사 본인의 진행 중 정지 여부 (suspensions)
# - joined_at: doctor_profiles.created_at (의사로 등록된 시각)
class HospitalDoctorResponseDTO(BaseDTO):
    doctor_id: int
    name: str | None = None
    email: str | None = None
    specialty: str | None = None
    is_owner: bool = False
    is_suspended: bool = False
    joined_at: datetime
