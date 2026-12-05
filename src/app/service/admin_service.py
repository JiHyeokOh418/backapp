from fastapi import Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError

from app.repository.admin_repository import AdminRepository, get_admin_repository
from app.repository.hospital_owner_repository import HospitalOwnerRepository, get_hospital_owner_repository
from app.models.suspension_model import Suspension
from app.enums.admin_enum import SuspensionTargetType
from app.schema.common_schema import PageResponseDTO
from app.schema.admin_schema import (
    AdminClaimDTO,
    AdminMeResponseDTO,
    AdminHospitalResponseDTO,
    SuspensionResponseDTO,
    OwnerAssignResponseDTO,
)
from app.schema.hospital_owner_schema import HospitalDoctorResponseDTO


# 플랫폼 관리자 기능 (병원 목록·상세·소속 의사, 의사·병원 정지, 오너 재지정)
# - 정지된 의사(본인·소속 병원)는 의사 전용 API(get_current_doctor)가 403 DOCTOR_SUSPENDED. 매칭에서 빼는 연결은 별도 작업이다.
# - 병원 소속 의사 목록(C13)은 오너용 B5와 같은 쿼리(HospitalOwnerRepository.find_doctors)를 쓴다.
class AdminService:

    def __init__(self, repo: AdminRepository, owner_repo: HospitalOwnerRepository):
        self.repo = repo
        self.owner_repo = owner_repo


    @staticmethod
    def _to_suspension(suspension: Suspension) -> SuspensionResponseDTO:
        return SuspensionResponseDTO(
            suspension_id=suspension.id,
            target_type=suspension.target_type,
            target_id=suspension.target_id,
            reason=suspension.reason,
            created_at=suspension.created_at,
            lifted_at=suspension.lifted_at
        )


    # 정지 대상이 있는지 (의사는 doctor_profiles, 병원은 hospitals) -> 없으면 404
    # - suspensions.target_id는 FK가 아니라서 저장 전에 여기서 확인한다.
    async def _ensure_target(self, target_type: SuspensionTargetType, target_id: int) -> None:
        if target_type == SuspensionTargetType.DOCTOR:
            if await self.repo.find_doctor_profile(target_id) is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="의사가 존재하지 않습니다.")
        elif not await self.repo.exists_hospital(target_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="병원이 존재하지 않습니다.")


    # C1. 관리자 확인
    async def get_me(self, admin: AdminClaimDTO) -> AdminMeResponseDTO:
        user = await self.repo.find_user(admin.user_id)
        return AdminMeResponseDTO(
            admin_id=admin.admin_id,
            user_id=admin.user_id,
            name=user.name if user else None,
            email=user.email if user else None
        )


    # C6. 병원 목록 (q: 이름 부분 일치, suspended: 정지 여부 필터)
    async def get_hospitals(
        self, keyword: str | None, suspended: bool | None, offset: int, limit: int
    ) -> PageResponseDTO[AdminHospitalResponseDTO]:
        rows, total_count = await self.repo.find_hospitals(keyword, suspended, offset, limit)
        return PageResponseDTO(
            total_count=total_count,
            total_pages=(total_count + limit - 1) // limit,
            offset=offset,
            limit=limit,
            items=[AdminHospitalResponseDTO.model_validate(dict(row)) for row in rows]
        )


    # C12. 병원 상세 (C6 목록의 한 줄과 같은 값) -> 없으면 404
    async def get_hospital(self, hospital_id: int) -> AdminHospitalResponseDTO:
        row = await self.repo.find_hospital(hospital_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="병원이 존재하지 않습니다.")
        return AdminHospitalResponseDTO.model_validate(dict(row))


    # C13. 병원 소속 의사 목록 (등록 순, 정지된 병원도 조회) -> 병원 없음 404
    async def get_hospital_doctors(
        self, hospital_id: int, offset: int, limit: int
    ) -> PageResponseDTO[HospitalDoctorResponseDTO]:
        if not await self.repo.exists_hospital(hospital_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="병원이 존재하지 않습니다.")

        rows, total_count = await self.owner_repo.find_doctors(hospital_id, offset, limit)
        return PageResponseDTO(
            total_count=total_count,
            total_pages=(total_count + limit - 1) // limit,
            offset=offset,
            limit=limit,
            items=[HospitalDoctorResponseDTO.model_validate(dict(row)) for row in rows]
        )


    # C7·C9. 정지 -> 대상 없음 404, 이미 정지 중 409
    async def suspend(
        self, admin: AdminClaimDTO, target_type: SuspensionTargetType, target_id: int, reason: str
    ) -> SuspensionResponseDTO:
        await self._ensure_target(target_type, target_id)

        try:
            suspension = await self.repo.create_suspension(target_type, target_id, reason, admin.admin_id, admin.user_id)
        except IntegrityError:
            # 진행 중 정지 부분 unique 인덱스 (동시에 두 번 눌러도 1건만 남는다)
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="이미 정지 중입니다.")

        return self._to_suspension(suspension)


    # C8·C10. 정지 해제 -> 대상 없음 404, 정지 중이 아님 409
    async def resume(
        self, admin: AdminClaimDTO, target_type: SuspensionTargetType, target_id: int
    ) -> SuspensionResponseDTO:
        await self._ensure_target(target_type, target_id)

        suspension = await self.repo.lift_suspension(target_type, target_id, admin.admin_id, admin.user_id)
        if suspension is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="정지 중이 아닙니다.")

        return self._to_suspension(suspension)


    # C11. 오너 재지정
    # - 병원 없음 404 / 그 병원 소속 의사가 아님·정지된 의사 400 / 다른 병원의 오너 409
    # - 이미 그 병원의 오너면 바꾸지 않고 지금 상태를 돌려준다 (처리 기록도 남기지 않는다)
    async def assign_owner(self, admin: AdminClaimDTO, hospital_id: int, doctor_id: int) -> OwnerAssignResponseDTO:
        if not await self.repo.exists_hospital(hospital_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="병원이 존재하지 않습니다.")

        profile = await self.repo.find_doctor_profile(doctor_id)
        if profile is None or profile.hospital_id != hospital_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="그 병원 소속 의사가 아닙니다.")

        if not await self.repo.is_active_doctor(doctor_id):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="정지된 의사는 오너로 지정할 수 없습니다.")

        owner = await self.repo.find_owner(hospital_id)
        if owner is None or owner.user_id != doctor_id:
            try:
                owner = await self.repo.assign_owner(hospital_id, doctor_id, admin.admin_id, admin.user_id)
            except IntegrityError:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="다른 병원의 오너인 의사입니다.")

        return OwnerAssignResponseDTO(hospital_id=hospital_id, owner_id=owner.user_id, assigned_at=owner.assigned_at)



# 레포지토리 주입 팩토리 함수 (두 레포지토리는 같은 요청의 DB 세션을 같이 쓴다)
def get_admin_service(
    repo: AdminRepository = Depends(get_admin_repository),
    owner_repo: HospitalOwnerRepository = Depends(get_hospital_owner_repository)
):
    return AdminService(repo, owner_repo)
