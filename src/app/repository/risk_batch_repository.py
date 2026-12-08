from datetime import datetime
from typing import Any
from sqlalchemy import select, exists, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user_model import User
from app.models.chat_session_model import ChatSession
from app.models.risk_event_model import RiskEvent
from app.models.daily_risk_score_model import DailyRiskScore
from app.enums.risk_event_enum import RiskEventLevel, RiskEventOrigin
from app.enums.user_enum import UserRole, UserSignupChannel

# 위험 감지 배치 중복 실행 방지용 advisory lock 번호 (기존 20261125~29, 20261206과 겹치지 않게)
RISK_BATCH_LOCK_KEY = 20261208


# 위험 감지 배치 전용 조회 (저장·잠금·commit은 LlmRepository를 같이 쓴다. 같은 AsyncSession)
class RiskBatchRepository:

    # 생성자 주입
    def __init__(self, db: AsyncSession):
        self.db = db


    # 1. 이번 실행을 맡을 수 있는지 (트랜잭션 단위 잠금, commit / rollback 때 풀림)
    async def try_acquire_batch_lock(self) -> bool:
        result = await self.db.execute(select(func.pg_try_advisory_xact_lock(RISK_BATCH_LOCK_KEY)))
        return bool(result.scalar())


    # 2. 대상 환자 id (앱 환자·탈퇴 안 함, find_patient_ids_without_session과 같은 조건) 중 그날 일 점수가 없는 환자
    async def find_target_patient_ids(self, base_start: datetime) -> list[int]:
        has_score = exists().where(DailyRiskScore.user_id == User.id, DailyRiskScore.base_date == base_start)
        query = (
            select(User.id)
            .where(
                User.role == UserRole.PATIENT,
                User.signup_channel == UserSignupChannel.APP,
                User.deleted_at.is_(None),
                ~has_score,
            )
            .order_by(User.id.asc())
        )
        return list((await self.db.execute(query)).scalars().all())


    # 3. [start, end) 상담 위험 기록 (감지 시각, 등급)
    async def find_chat_levels(self, user_id: int, start: datetime, end: datetime) -> list[tuple[datetime, RiskEventLevel]]:
        query = select(RiskEvent.created_at, RiskEvent.level).where(
            RiskEvent.user_id == user_id,
            RiskEvent.origin == RiskEventOrigin.CHAT,
            RiskEvent.created_at >= start,
            RiskEvent.created_at < end,
        )
        return [tuple(row) for row in (await self.db.execute(query)).all()]


    # 4. [start, end) 접속 시각 (접속 = chat_sessions.started_at)
    async def find_started_at(self, user_id: int, start: datetime, end: datetime) -> list[datetime]:
        query = select(ChatSession.started_at).where(
            ChatSession.user_id == user_id,
            ChatSession.started_at >= start,
            ChatSession.started_at < end,
        )
        return list((await self.db.execute(query)).scalars().all())


    # 5. since 이후 일 점수 (base_date 오름차순)
    async def find_recent_scores(self, user_id: int, since: datetime) -> list[DailyRiskScore]:
        query = (
            select(DailyRiskScore)
            .where(DailyRiskScore.user_id == user_id, DailyRiskScore.base_date >= since)
            .order_by(DailyRiskScore.base_date.asc())
        )
        return list((await self.db.execute(query)).scalars().all())


    # 6. 저장 (flush까지만, commit은 service)
    async def create_daily_risk_score(self, **fields: Any) -> DailyRiskScore:
        row = DailyRiskScore(**fields)
        self.db.add(row)
        await self.db.flush()
        return row
