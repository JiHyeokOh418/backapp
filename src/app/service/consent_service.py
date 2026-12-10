from datetime import datetime, timedelta, timezone
from fastapi import Depends, HTTPException, status
from app.repository.consent_repository import ConsentRepository, get_consent_repository
from app.repository.user_repository import UserRepository, get_user_repository
from app.models.user_consent_model import UserConsent
from app.enums.consent_enum import ConsentType
from app.enums.user_enum import UserRole
from app.schema.consent_schema import (
    ConsentPolicyResponseDTO,
    ConsentStatusResponseDTO,
    MyConsentsResponseDTO,
    ConsentUpdateRequestDTO,
)

KST = timezone(timedelta(hours=9)) # UTC+9


# ============================================================
# 동의 정책
# - title: 화면에 보여줄 항목 이름 (동의서 본문은 프론트·문서에서 관리한다)
# - is_sensitive: 민감정보 여부. 민감정보는 다른 동의와 묶지 않고 항목별로 따로 받는다. (개인정보 보호법)
# - version: 동의서 버전. 동의서 문구가 바뀌면 올린다. -> 이전 버전에 동의한 회원은 다시 동의해야 한다.
# ============================================================
CONSENT_POLICIES: dict[ConsentType, dict] = {
    ConsentType.TERMS_OF_SERVICE: {"title": "서비스 이용약관", "is_sensitive": False, "version": "2026-11-27"},
    ConsentType.PRIVACY_COLLECTION: {"title": "개인정보 수집·이용", "is_sensitive": False, "version": "2026-11-27"},
    ConsentType.HEALTH_INFO: {"title": "건강정보 수집·이용", "is_sensitive": True, "version": "2026-11-27"},
    ConsentType.MEDICAL_STAFF_SHARING: {
        "title": "의료진 제공 (마음 일기 내용 포함, 위기 신호 발생 시 담당 의료진 알림 포함)",
        "is_sensitive": True, "version": "2026-12-10"
    },
    ConsentType.AI_ANALYSIS: {"title": "AI 분석 (일기·상담 대화)", "is_sensitive": True, "version": "2026-11-27"},
    ConsentType.AGE_14_OVER: {"title": "만 14세 이상 확인", "is_sensitive": False, "version": "2026-11-27"},
    ConsentType.LOCATION: {
        "title": "위치정보 수집·이용 (진료 요청 시 근처 병원 검색)", "is_sensitive": False, "version": "2026-11-27"
    },
    ConsentType.NEARBY_HOSPITAL_SHARING: {
        "title": "진료 요청 시 근처 병원에 정보 제공", "is_sensitive": True, "version": "2026-11-27"
    },
    ConsentType.OVERSEAS_TRANSFER: {
        "title": "국외 이전 (해외 AI API로 일기·상담 대화 전송)", "is_sensitive": True, "version": "2026-11-27"
    },
    ConsentType.DOCTOR_LICENSE: {"title": "의사 면허 정보 수집·이용", "is_sensitive": False, "version": "2026-11-27"},
}

# 역할별 필수 동의 (하나라도 없으면 require_signup_consents가 403)
REQUIRED_FOR_PATIENT = {
    ConsentType.TERMS_OF_SERVICE, ConsentType.PRIVACY_COLLECTION, ConsentType.HEALTH_INFO, ConsentType.AGE_14_OVER
}
REQUIRED_FOR_DOCTOR = {
    ConsentType.TERMS_OF_SERVICE, ConsentType.PRIVACY_COLLECTION, ConsentType.AGE_14_OVER
}

# 가입 화면에서 다루는 항목 (DOCTOR_LICENSE는 의사 인증 신청에서만 받는다)
SIGNUP_TYPES = [consent_type for consent_type in ConsentType if consent_type != ConsentType.DOCTOR_LICENSE]

# 동의 의존성: 키 항목에 동의하려면 값 항목에도 동의해야 한다.
# - AI 분석은 해외 AI API를 쓰므로 국외 이전 동의 없이는 동작할 수 없다.
CONSENT_DEPENDENCIES: dict[ConsentType, set[ConsentType]] = {
    ConsentType.AI_ANALYSIS: {ConsentType.OVERSEAS_TRANSFER},
}


# 역할별 필수 동의 (role이 없으면 환자 기준)
def required_types_for(role: UserRole | None) -> set[ConsentType]:
    return REQUIRED_FOR_DOCTOR if role == UserRole.DOCTOR else REQUIRED_FOR_PATIENT


# 최신 행이 "현재 버전에 동의한 상태"인지
# - 동의서 버전이 올라가면 이전 버전 동의는 False로 본다. (다시 동의를 받아야 한다)
def is_current_agreed(consent_type: ConsentType, latest: UserConsent | None) -> bool:
    return (
        latest is not None
        and latest.agreed
        and latest.version == CONSENT_POLICIES[consent_type]["version"]
    )


# 예외처리, 트랜잭션 관리
class ConsentService:

    # user_repo: 회원 role 조회용 (JWT의 role은 로그인 시점 값이라 오래됐을 수 있다)
    def __init__(self, repo: ConsentRepository, user_repo: UserRepository):
        self.repo = repo
        self.user_repo = user_repo


    # DB에서 회원 role 조회 (탈퇴했거나 없으면 404)
    async def _get_role(self, user_id: int) -> UserRole:
        found_user = await self.user_repo.find_user_by_id(user_id)

        if not found_user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="회원이 존재하지 않습니다."
            )

        return found_user.role


    # 1. 동의 항목 목록 (가입 화면)
    # - SIGNUP_TYPES만 반환한다. role이 없으면(비로그인) 환자 기준 필수 여부
    def get_policies(self, role: UserRole | None) -> list[ConsentPolicyResponseDTO]:
        required = required_types_for(role)

        return [
            ConsentPolicyResponseDTO(
                consent_type=consent_type,
                title=CONSENT_POLICIES[consent_type]["title"],
                is_sensitive=CONSENT_POLICIES[consent_type]["is_sensitive"],
                is_required=consent_type in required,
                version=CONSENT_POLICIES[consent_type]["version"]
            )
            for consent_type in SIGNUP_TYPES
        ]


    # 2. 내 동의 상태
    # - agreed: 최신 행이 agreed=True이고 version이 현재 정책 version과 같을 때만 True
    # - required_completed: 역할별 필수 항목이 모두 agreed=True인지
    async def get_my_consents(self, user_id: int) -> MyConsentsResponseDTO:
        role = await self._get_role(user_id)
        required = required_types_for(role)
        latest = await self.repo.find_latest_consents(user_id)

        items = []
        for consent_type in SIGNUP_TYPES:
            policy = CONSENT_POLICIES[consent_type]
            row = latest.get(consent_type)
            # 마지막으로 동의한 버전: 최신 행이 동의 상태일 때만 (철회했으면 None)
            agreed_version = row.version if row and row.agreed else None

            items.append(ConsentStatusResponseDTO(
                consent_type=consent_type,
                title=policy["title"],
                is_sensitive=policy["is_sensitive"],
                is_required=consent_type in required,
                version=policy["version"],
                agreed=is_current_agreed(consent_type, row),
                agreed_version=agreed_version,
                updated_at=row.created_at if row else None
            ))

        return MyConsentsResponseDTO(
            required_completed=all(is_current_agreed(t, latest.get(t)) for t in required),
            items=items
        )


    # 3. 동의 / 거부 / 철회
    # 검사 (하나라도 실패하면 400, 아무것도 저장하지 않음)
    # 1) 같은 항목 중복  2) DOCTOR_LICENSE (의사 인증 신청에서만 받는다)
    # 3) 필수 항목 agreed=False (동의한 적이 있으면 철회 불가 / 처음이면 거부 불가)
    # 4) 의존성 (AI_ANALYSIS -> OVERSEAS_TRANSFER)
    # 저장: 항목마다 현재 정책 version으로 새 행 insert (현재 상태와 같아도 기록한다)
    # 철회 후처리: 의료진 제공 -> 담당 관계 종료 / 근처 병원 제공 -> 진행 중인 진료 요청 취소
    # - 후처리와 동의 행 저장은 한 트랜잭션(commit 1번)이다. now 하나를 모든 행에 같은 값으로 쓴다.
    async def update_my_consents(self, user_id: int, request: ConsentUpdateRequestDTO) -> MyConsentsResponseDTO:
        now = datetime.now(KST)
        role = await self._get_role(user_id)
        required = required_types_for(role)

        # 1) 같은 항목이 두 번 오면 어느 값을 따를지 알 수 없으므로 거부
        requested: dict[ConsentType, bool] = {}
        for item in request.items:
            if item.consent_type in requested:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="같은 동의 항목이 중복되었습니다."
                )
            requested[item.consent_type] = item.agreed

        # 2) 의사 면허 정보 동의는 의사 승인 신청(POST /doctor/verifications)에서만 받는다
        if ConsentType.DOCTOR_LICENSE in requested:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="의사 면허 정보 동의는 의사 승인 신청에서 받습니다."
            )

        latest = await self.repo.find_latest_consents(user_id)

        # 3) 필수 항목 거부·철회 불가
        for consent_type, agreed in requested.items():
            if agreed or consent_type not in required:
                continue

            row = latest.get(consent_type)
            if row is not None and row.agreed:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="필수 동의는 철회할 수 없습니다. 회원 탈퇴를 이용해 주세요."
                )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="필수 동의 항목입니다."
            )

        # 4) 의존성
        # - 국외 이전만 철회하면 그 동의가 필요한 AI 분석도 함께 철회한다. (철회 행 자동 추가)
        auto_withdrawn: dict[ConsentType, bool] = {}
        for consent_type, needs in CONSENT_DEPENDENCIES.items():
            if consent_type in requested:
                continue
            withdrawn_needs = any(requested.get(need) is False for need in needs)
            row = latest.get(consent_type)
            if withdrawn_needs and row is not None and row.agreed:
                auto_withdrawn[consent_type] = False

        # - 요청 반영 후 상태에서 동의한 항목은 필요한 항목에도 동의해 있어야 한다.
        #   (요청에 포함된 의존 관계만 검사한다. 관계없는 항목을 바꿀 때 예전 동의 상태 때문에 막히지 않도록)
        after = {t: is_current_agreed(t, latest.get(t)) for t in ConsentType}
        after.update(requested)
        after.update(auto_withdrawn)
        for consent_type, needs in CONSENT_DEPENDENCIES.items():
            touched = consent_type in requested or any(need in requested for need in needs)
            if touched and after[consent_type] and not all(after[need] for need in needs):
                need_titles = ", ".join(CONSENT_POLICIES[need]["title"] for need in needs)
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{CONSENT_POLICIES[consent_type]['title']} 동의에는 {need_titles} 동의가 필요합니다."
                )

        # 저장할 행 (현재 정책 version으로 기록)
        changes = {**requested, **auto_withdrawn}
        rows = [
            {"consent_type": consent_type, "version": CONSENT_POLICIES[consent_type]["version"], "agreed": agreed}
            for consent_type, agreed in changes.items()
        ]

        # 철회 후처리 (commit은 create_consents에서 한 번)
        if changes.get(ConsentType.MEDICAL_STAFF_SHARING) is False:
            await self.repo.end_care_relations(user_id, now)
        if changes.get(ConsentType.NEARBY_HOSPITAL_SHARING) is False:
            await self.repo.cancel_active_care_requests(user_id)

        await self.repo.create_consents(user_id, rows, now)

        return await self.get_my_consents(user_id)


    # 4. 지금 정책 버전 기준으로 모든 항목에 동의했는지 (다른 서비스·의존성에서 사용)
    # - 예: 상담 대화 require_consents(AI_ANALYSIS, OVERSEAS_TRANSFER)
    # - 일기 AI 분석을 붙일 때는 화면 토글(user_settings.diary_ai_consent)과 함께 검사한다.
    #     if setting.diary_ai_consent and await consent_service.has_consents(
    #         user_id, ConsentType.AI_ANALYSIS, ConsentType.OVERSEAS_TRANSFER
    #     ):
    #         ... 일기 분석 실행 (diary_analyses 저장)
    async def has_consents(self, user_id: int, *types: ConsentType) -> bool:
        latest = await self.repo.find_latest_consents(user_id)
        return all(is_current_agreed(consent_type, latest.get(consent_type)) for consent_type in types)



# 레포지토리 주입 팩토리 함수
def get_consent_service(
    repo: ConsentRepository = Depends(get_consent_repository),
    user_repo: UserRepository = Depends(get_user_repository)
):
    return ConsentService(repo, user_repo)
