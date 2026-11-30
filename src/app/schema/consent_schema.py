from datetime import datetime
from pydantic import Field
from app.enums.consent_enum import ConsentType
from app.schema.common_schema import BaseDTO


# 동의 항목 안내 (가입 화면)
# - is_required: 역할 기준 필수 여부 (비로그인이면 환자 기준)
class ConsentPolicyResponseDTO(BaseDTO):
    consent_type: ConsentType
    title: str
    is_sensitive: bool
    is_required: bool
    version: str


# 내 동의 상태 (항목 1개)
# - version: 현재 정책(동의서) 버전
# - agreed: 현재 버전에 동의한 상태인지 (동의서 버전이 올라가면 다시 동의해야 True)
# - agreed_version: 마지막으로 동의한 버전 (동의한 적이 없으면 None)
# - updated_at: 마지막으로 동의·거부·철회한 시각 (기록이 없으면 None)
class ConsentStatusResponseDTO(BaseDTO):
    consent_type: ConsentType
    title: str
    is_sensitive: bool
    is_required: bool
    version: str
    agreed: bool
    agreed_version: str | None = None
    updated_at: datetime | None = None


# 내 동의 상태 전체
# - required_completed: 역할별 필수 동의를 모두 마쳤는지 (False면 프론트가 동의 화면을 띄운다)
class MyConsentsResponseDTO(BaseDTO):
    required_completed: bool
    items: list[ConsentStatusResponseDTO]


# 동의/거부/철회 항목 1개
class ConsentItemRequestDTO(BaseDTO):
    consent_type: ConsentType
    agreed: bool


# 동의/거부/철회 요청
# - 민감정보는 다른 동의와 별도로 받아야 하므로 "전체 동의" 같은 일괄 필드는 두지 않는다.
#   항목마다 consent_type과 agreed를 따로 보낸다.
class ConsentUpdateRequestDTO(BaseDTO):
    items: list[ConsentItemRequestDTO] = Field(min_length=1)
