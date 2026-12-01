from fastapi import Depends, HTTPException, status

from app.repository.hospital_owner_repository import HospitalOwnerRepository, get_hospital_owner_repository
from app.repository.doctor_verification_repository import VerificationRow
from app.service.doctor_verification_service import DoctorVerificationService, get_doctor_verification_service
from app.enums.doctor_verification_enum import DoctorVerificationStatus
from app.enums.admin_enum import MemberActorType
from app.schema.common_schema import PageResponseDTO
from app.schema.admin_schema import HospitalOwnerClaimDTO
from app.schema.doctor_verification_schema import DoctorVerificationResponseDTO, VerificationDetailResponseDTO
from app.schema.hospital_owner_schema import HospitalDoctorResponseDTO


# 병원 오너 기능 (관리결정-03: 같은 병원 다른 의사의 신청 승인·반려, 소속 의사 목록)
# - 승인·반려 동작은 DoctorVerificationService의 공통 함수를 그대로 쓴다 (처리자=오너, reviewed_by는 NULL).
# - 소속 해제(leave)는 이번에 만들지 않는다.
class HospitalOwnerService:

    def __init__(self, repo: HospitalOwnerRepository, verification_service: DoctorVerificationService):
        self.repo = repo
        self.verification_service = verification_service


    # 자기 병원 신청인지 확인 -> 신청 행 (없거나 다른 병원 404, 오너 신청 403)
    async def _get_own_verification(self, owner: HospitalOwnerClaimDTO, verification_id: int) -> VerificationRow:
        row = await self.verification_service.repo.find_verification_by_id(verification_id)

        if row is None or row[0].hospital_id != owner.hospital_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="신청이 존재하지 않습니다.")

        if row[1] is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="오너 신청은 플랫폼 관리자만 처리할 수 있습니다."
            )

        return row


    # B1. 자기 병원 일반 신청 목록 (status 없으면 전체)
    async def get_verifications(
        self, owner: HospitalOwnerClaimDTO, verification_status: DoctorVerificationStatus | None,
        offset: int, limit: int
    ) -> PageResponseDTO[DoctorVerificationResponseDTO]:
        rows, total_count = await self.repo.find_verifications(owner.hospital_id, verification_status, offset, limit)
        return PageResponseDTO(
            total_count=total_count,
            total_pages=(total_count + limit - 1) // limit,
            offset=offset,
            limit=limit,
            items=[self.verification_service._to_response(row) for row in rows]
        )


    # B2. 신청 상세 + 같은 회원의 이전 신청
    async def get_verification_detail(
        self, owner: HospitalOwnerClaimDTO, verification_id: int
    ) -> VerificationDetailResponseDTO:
        row = await self._get_own_verification(owner, verification_id)
        return await self.verification_service.build_detail(row)


    # B3. 승인 -> 이미 처리됨 409
    async def approve(self, owner: HospitalOwnerClaimDTO, verification_id: int) -> DoctorVerificationResponseDTO:
        await self._get_own_verification(owner, verification_id)
        return await self.verification_service.approve_by(verification_id, owner.user_id, MemberActorType.OWNER, None)


    # B4. 반려 -> 이미 처리됨 409
    async def reject(
        self, owner: HospitalOwnerClaimDTO, verification_id: int, reject_reason: str
    ) -> DoctorVerificationResponseDTO:
        await self._get_own_verification(owner, verification_id)
        return await self.verification_service.reject_by(
            verification_id, owner.user_id, MemberActorType.OWNER, None, reject_reason
        )


    # B5. 소속 의사 목록
    async def get_doctors(
        self, owner: HospitalOwnerClaimDTO, offset: int, limit: int
    ) -> PageResponseDTO[HospitalDoctorResponseDTO]:
        rows, total_count = await self.repo.find_doctors(owner.hospital_id, offset, limit)
        return PageResponseDTO(
            total_count=total_count,
            total_pages=(total_count + limit - 1) // limit,
            offset=offset,
            limit=limit,
            items=[HospitalDoctorResponseDTO.model_validate(dict(row)) for row in rows]
        )



# 레포지토리·서비스 주입 팩토리 함수
def get_hospital_owner_service(
    repo: HospitalOwnerRepository = Depends(get_hospital_owner_repository),
    verification_service: DoctorVerificationService = Depends(get_doctor_verification_service)
):
    return HospitalOwnerService(repo, verification_service)
