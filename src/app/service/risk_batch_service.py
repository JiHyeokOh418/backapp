import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repository.llm_repository import LlmRepository
from app.repository.risk_batch_repository import RiskBatchRepository
from app.enums.risk_event_enum import RiskEventLevel
from app.enums.daily_risk_score_enum import DailyRiskScoreTrendFlag
from app.util.date_util import KST, service_day, service_day_range

logger = logging.getLogger(__name__)

# 위험 감지 배치 (하루 1번, 어제 서비스 하루 기준). 임의 값은 "임의", 명세 값은 판단 번호
BATCH_INTERVAL_SECONDS = 600
LEVEL_POINT = {RiskEventLevel.HIGH: 100, RiskEventLevel.MEDIUM: 60, RiskEventLevel.LOW: 30}  # 일 점수, 임의
EXTRA_EVENT_POINT = 5                                                                      # 일 점수, 임의
MAX_DAY_SCORE = 100
SCORE_HISTORY_DAYS = 13  # 오늘 포함 14일 (7일 평균 비교용)
MODEL_VERSION = "rule-batch-v1"


# 1. 일 점수: 그날 최고 등급 점수 + 나머지 건수 * 5, 상한 100, 없으면 0 (순수 함수)
def day_score(levels: list[RiskEventLevel]) -> int:
    if not levels:
        return 0
    return min(MAX_DAY_SCORE, max(LEVEL_POINT[level] for level in levels) + (len(levels) - 1) * EXTRA_EVENT_POINT)


# 위험 감지 배치
# - 대상 환자마다 어제의 일 점수(daily_risk_scores)를 1행 만들고, 판정 결과를 risk_events + 대응 + 담당 의사 알림으로 남긴다.
# - 그날 일 점수가 이미 있는 환자는 빠지므로 같은 날 여러 번 돌아도 행이 늘지 않는다.
# - 저장·환자 잠금·commit은 LlmRepository를 같이 쓴다. (같은 AsyncSession, 한 트랜잭션)
class RiskBatchService:

    # 생성자 주입
    def __init__(self, repo: RiskBatchRepository, llm_repo: LlmRepository):
        self.repo = repo
        self.llm_repo = llm_repo


    # 1. 배치 실행 -> 만든 risk_events 수 (다른 워커가 실행 중이면 None)
    async def run(self, now: datetime | None = None) -> int | None:
        now = (now or datetime.now(KST)).astimezone(KST)
        try:
            if not await self.repo.try_acquire_batch_lock():
                await self.llm_repo.rollback()  # 트랜잭션만 닫는다.
                return None

            base_date = service_day(now) - timedelta(days=1)
            base_start = service_day_range(base_date)[0]
            created = 0
            for user_id in await self.repo.find_target_patient_ids(base_start):
                created += await self._run_patient(user_id, base_date, now)

            await self.llm_repo.commit()
        except Exception:
            await self.llm_repo.rollback()
            raise
        return created


    # 2. 환자 1명: 일 점수 저장 + 판정 -> 만든 risk_events 수
    # - 상담 위험 저장과 같은 환자 잠금(lock_user_risk)으로 줄 세운다.
    async def _run_patient(self, user_id: int, base_date, now: datetime) -> int:
        await self.llm_repo.lock_user_risk(user_id)
        base_start, base_end = service_day_range(base_date)

        # 2-1. 일 점수: 접속이 없는 날은 직전 점수를 이어 쓴다.
        prev_scores = await self.repo.find_recent_scores(user_id, base_start - timedelta(days=SCORE_HISTORY_DAYS))
        started = await self.repo.find_started_at(user_id, base_start, base_end)
        if started:
            levels = [level for _, level in await self.repo.find_chat_levels(user_id, base_start, base_end)]
            score = day_score(levels)
            detail = {"max_level": max(levels, key=LEVEL_POINT.get).value if levels else None,
                      "count": len(levels), "sessions": len(started)}
        else:
            score = float(prev_scores[-1].score) if prev_scores else 0
            detail = {"filled": True}

        await self.repo.create_daily_risk_score(
            user_id=user_id, base_date=base_start, score=score,
            trend_flag=DailyRiskScoreTrendFlag.NONE, detail=detail, created_at=now,
        )
        return 0



# 위험 감지 배치 스케줄러 (일일 세션 스케줄러와 같은 방식: asyncio 루프 + advisory lock)
# - main.py lifespan의 background_tasks에 등록해서 쓴다. 루프마다 세션을 새로 연다.
async def run_risk_batch_loop(
    session_factory: async_sessionmaker[AsyncSession],
    interval_seconds: int = BATCH_INTERVAL_SECONDS
) -> None:
    while True:
        try:
            async with session_factory() as db:
                created = await RiskBatchService(RiskBatchRepository(db), LlmRepository(db)).run()
            if created:
                logger.info("위험 감지 배치: risk_events %s건", created)
        except Exception:
            logger.exception("위험 감지 배치 실행 중 오류")

        await asyncio.sleep(interval_seconds)
