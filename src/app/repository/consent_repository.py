from datetime import datetime
from fastapi import Depends
from sqlalchemy import select, insert, update
from sqlalchemy.ext.asyncio import AsyncSession
from app.infrastructure.postgresql import get_postgresql_db

# 모델, ORM
from app.models.user_consent_model import UserConsent
from app.models.care_relation_model import CareRelation
from app.models.care_request_model import CareRequest
from app.enums.consent_enum import ConsentType
from app.enums.care_request_enum import CareRequestStatus
from app.repository.care_request_repository import ACTIVE_STATUSES


# 회원의 동의 항목별 최신 행 1건씩 조회하는 쿼리 (PostgreSQL DISTINCT ON)
# - user_consents는 append-only라서 (user_id, consent_type)별 가장 최근 행이 현재 상태다.
# - 같은 시각이면 나중에 insert된 행(id가 큰 행)을 최신으로 본다.
# - 회원 탈퇴(user_repository.withdraw_*)에서도 같은 기준으로 철회 행을 만들기 위해 함수로 둔다.
def select_latest_consents(user_id: int):
    return (
        select(UserConsent)
        .where(UserConsent.user_id == user_id)
        .distinct(UserConsent.consent_type)
        .order_by(UserConsent.consent_type, UserConsent.created_at.desc(), UserConsent.id.desc())
    )


class ConsentRepository:

    # 생성자 주입
    def __init__(self, db: AsyncSession):
        self.db = db


    # 1. 동의 항목별 최신 행 -> {ConsentType: UserConsent} (기록이 없는 항목은 키가 없다)
    async def find_latest_consents(self, user_id: int) -> dict[ConsentType, UserConsent]:
        result = await self.db.execute(select_latest_consents(user_id))
        return {consent.consent_type: consent for consent in result.scalars().all()}


    # 2. 동의 철회 후처리: 의료진 제공(MEDICAL_STAFF_SHARING) 철회 -> 진행 중인 담당 관계 종료
    # - 의사 화면의 환자 목록·상세는 ended_at IS NULL 기준이라 담당이 끝나면 바로 빠진다.
    # - commit하지 않는다. create_consents의 commit에 같은 트랜잭션으로 묶인다.
    async def end_care_relations(self, user_id: int, now: datetime) -> None:
        await self.db.execute(
            update(CareRelation)
            .where(
                CareRelation.patient_id == user_id,
                CareRelation.ended_at.is_(None)
            )
            .values(ended_at=now)
        )


    # 3. 동의 철회 후처리: 근처 병원 정보 제공(NEARBY_HOSPITAL_SHARING) 철회 -> 진행 중인 진료 요청 취소
    # - commit하지 않는다. create_consents의 commit에 같은 트랜잭션으로 묶인다.
    async def cancel_active_care_requests(self, user_id: int) -> None:
        await self.db.execute(
            update(CareRequest)
            .where(
                CareRequest.patient_id == user_id,
                CareRequest.status.in_(ACTIVE_STATUSES)
            )
            .values(status=CareRequestStatus.CANCELLED)
        )


    # 4. 동의 행 저장 (여러 행 insert 후 commit 1번)
    # - rows: [{"consent_type": ConsentType, "version": str, "agreed": bool}, ...]
    # - now: 같은 요청의 모든 행에 같은 시각을 기록한다.
    # - 2·3번 후처리를 먼저 실행했다면 그 변경도 이 commit으로 함께 반영된다. 예외가 나면 rollback 후 다시 던진다.
    async def create_consents(self, user_id: int, rows: list[dict], now: datetime) -> None:
        try:
            await self.db.execute(
                insert(UserConsent),
                [{**row, "user_id": user_id, "created_at": now} for row in rows]
            )
            await self.db.commit()

        except Exception:
            await self.db.rollback()
            raise



# 주입 팩토리 메서드
def get_consent_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return ConsentRepository(db)
