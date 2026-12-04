import logging
from fastapi import Depends, HTTPException, status
from app.repository.user_repository import UserRepository, get_user_repository
from app.service.care_notice_service import CareNoticeService, get_care_notice_service
from app.service.myroom_service import MyroomService, get_myroom_service
from app.service.care_task_service import CareTaskService, get_care_task_service
from app.enums.mission_enum import DAILY_LOGIN_MISSION_ID
from app.models.user_model import User
from app.enums.user_enum import UserRole, UserSocialProvider
from app.schema.user_schema import UserCreateDTO, UserClaimDTO, UserResponseDTO, UserUpdateDTO


logger = logging.getLogger(__name__)


# 예외처리, 서비스가 드러나도록 이름을 선정해서 제작
# 트랜잭션 관리
class UserService:

    # care_notice_service: 의사 탈퇴 시 담당 환자에게 전달할 진료 변경 안내 저장 (Redis)
    # myroom_service: 가입 시 캐릭터의 첫 꽃을 정한다
    # care_task_service: 내 정보 조회(앱 접속) 시 '일일 접속' 일일목표 달성. None이면 달성 없이 진행 (테스트용 선택 인자)
    def __init__(
        self,
        repo: UserRepository,
        care_notice_service: CareNoticeService,
        myroom_service: MyroomService,
        care_task_service: CareTaskService | None = None
    ):
        self.repo = repo
        self.care_notice_service = care_notice_service
        self.myroom_service = myroom_service
        self.care_task_service = care_task_service


    # 회원 조회(id)
    async def get_user_by_id(self, id: int) -> UserResponseDTO:
        found_user = await self.repo.find_user_by_id(id)

        if not found_user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="회원이 존재하지 않습니다."
            )

        return UserResponseDTO.model_validate(found_user)


    # 내 정보 조회 (GET /users/me) - 앱 접속으로 보고 '일일 접속' 달성 (그날 두 번째부터는 이미 완료라 넘어간다)
    async def get_me(self, id: int) -> UserResponseDTO:
        found_user = await self.get_user_by_id(id)  # 응답 DTO를 먼저 만든다 (rollback 시 객체 만료 대비)
        if self.care_task_service is not None:
            await self.care_task_service.complete_mission_safely(id, DAILY_LOGIN_MISSION_ID)
        return found_user


    # 회원 조회(social_provider, social_id) - 없으면 None
    async def get_user_by_social(self, social_provider: UserSocialProvider, social_id: str) -> User | None:
        return await self.repo.find_user_by_social(social_provider, social_id)


    # 탈퇴하지 않은 회원 (없으면 None) - 토큰 재발급 때 현재 회원 정보로 토큰을 만든다
    async def find_active_user(self, id: int) -> User | None:
        return await self.repo.find_user_by_id(id)


    # 관리자인지 (웹 로그인 허용 판단)
    async def is_admin(self, user_id: int) -> bool:
        return await self.repo.is_admin(user_id)


    # 소셜 회원가입 - users와 함께 user_settings, 캐릭터(+위치)를 한 트랜잭션으로 만든다
    async def join(self, user: UserCreateDTO) -> UserClaimDTO:
        first_flower_id = await self.myroom_service.pick_first_flower_id()
        return await self.repo.create_user(user, first_flower_id)


    # 회원 정보 수정
    async def update_user(self, id: int, user: UserUpdateDTO) -> UserResponseDTO:
        # dto -> dict
        # exclude_unset=True: 요청에 보내지 않은 컬럼은 제외
        update_data = user.model_dump(exclude_unset=True)
        updated_user = await self.repo.update_user(id, update_data)

        if not updated_user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="회원이 존재하지 않습니다."
            )

        return UserResponseDTO.model_validate(updated_user)


    # 회원 탈퇴 (환자 / 의사)
    # - JWT의 role은 로그인 시점 값이라 오래됐을 수 있으므로 DB에서 회원을 조회해 role을 확인한다.
    # - 환자: withdraw_patient (진료 요청·담당 관계·예약·의사 인증 신청 정리)
    # - 의사: withdraw_doctor (담당 관계·예약·지정 진료 요청 정리, doctor_profiles 삭제)
    #   DB commit이 끝난 뒤 영향받은 환자별 안내를 Redis에 저장한다. (다음 상담 대화에서 캐릭터가 전달)
    #   Redis 저장이 실패해도 탈퇴는 이미 끝났으므로 성공으로 처리하고 로그만 남긴다.
    async def withdraw(self, id: int) -> None:
        found_user = await self.repo.find_user_by_id(id)

        if not found_user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="회원이 존재하지 않습니다."
            )

        if found_user.role == UserRole.DOCTOR:
            results = await self.repo.withdraw_doctor(id)
            is_withdrawn = results is not None

            if results:
                try:
                    await self.care_notice_service.save_doctor_withdrawn_notice(results)
                except Exception:
                    logger.exception("의사 탈퇴 안내 저장 실패 (doctor_id=%s, patient_ids=%s)", id, list(results))
        else:
            is_withdrawn = await self.repo.withdraw_patient(id)

        if not is_withdrawn:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="회원이 존재하지 않습니다."
            )



# 레포지토리 주입 팩토리 함수
def get_user_service(
    repo: UserRepository = Depends(get_user_repository),
    care_notice_service: CareNoticeService = Depends(get_care_notice_service),
    myroom_service: MyroomService = Depends(get_myroom_service),
    care_task_service: CareTaskService = Depends(get_care_task_service)
):
    return UserService(repo, care_notice_service, myroom_service, care_task_service)
