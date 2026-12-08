import asyncio
import logging
from datetime import datetime, timedelta
from statistics import mean

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repository.llm_repository import LlmRepository
from app.repository.risk_batch_repository import RiskBatchRepository
from app.enums.risk_event_enum import RiskEventLevel, RiskEventOrigin, RiskEventSource, RiskEventStatus
from app.enums.risk_event_action_enum import RiskEventActionActorType, RiskEventActionAction
from app.enums.notification_enum import NotificationType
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
ASSESS_JUMP = 5                          # 판단-15 (5점은 임의)
ASSESS_LOOKBACK = timedelta(days=3)      # 판단-15
REPEAT_SUPPRESS_DAYS = 7                 # 같은 경보(출처·category) 억제, 임의
TREND_MEAN_DIFF = 10                     # 판단-04: 최근 7일 평균 - 직전 7일 평균, 2일 연속
MEDIUM_STREAK_DAYS = 3                   # 판단-10
INACTIVE_DAYS = 7                        # 판단-11
RISK_HISTORY_DAYS = 30                   # 미접속 판정 대상: 이 기간 안 medium 이상 이력, 임의
# 일 점수 trend_flag 우선순위 (finding의 category가 플래그 값과 같다)
TREND_FLAG_PRIORITY = [DailyRiskScoreTrendFlag.INACTIVE_7DAYS, DailyRiskScoreTrendFlag.MEDIUM_3DAYS,
                       DailyRiskScoreTrendFlag.RISING]
MEDIUM_DUE = timedelta(hours=24)         # medium은 의사 확인 기한 24시간 (상담 위험과 같음)
# 담당 의사 알림 문구 (출처별, 환자 원문은 넣지 않는다)
NOTIFICATION_TEXT = {
    RiskEventOrigin.ASSESSMENT: ("자가검사 점수 급상승", "담당 환자의 PHQ-9 점수가 직전보다 크게 올랐습니다."),
    RiskEventOrigin.TREND: ("위험 추세 악화", "담당 환자의 최근 위험 추세가 악화되었습니다."),
    RiskEventOrigin.INACTIVE: ("장기 미접속", "위험 이력이 있는 담당 환자가 오랫동안 접속하지 않았습니다."),
}


# 1. 일 점수: 그날 최고 등급 점수 + 나머지 건수 * 5, 상한 100, 없으면 0 (순수 함수)
def day_score(levels: list[RiskEventLevel]) -> int:
    if not levels:
        return 0
    return min(MAX_DAY_SCORE, max(LEVEL_POINT[level] for level in levels) + (len(levels) - 1) * EXTRA_EVENT_POINT)


# 2. 자가검사 급상승: 직전 대비 ASSESS_JUMP점 이상 (순수 함수)
def is_jump(prev_total: int, total: int) -> bool:
    return total - prev_total >= ASSESS_JUMP


# 3. 추세: 최근 7일 평균 - 직전 7일 평균 (14개 미만이면 None, 순수 함수)
# ponytail: 빠진 날(배치가 안 돈 날)은 메우지 않고 있는 행만 센다.
def mean_diff(scores: list[float]) -> float | None:
    if len(scores) < 14:
        return None
    return mean(scores[-7:]) - mean(scores[-14:-7])


# 4. 최근 MEDIUM_STREAK_DAYS일 모두 medium 이상 상담 위험 기록이 있는지 (levels_by_day: 날짜순 하루별 등급 목록, 순수 함수)
def medium_streak(levels_by_day: list[list[RiskEventLevel]]) -> bool:
    recent = levels_by_day[-MEDIUM_STREAK_DAYS:]
    return len(recent) == MEDIUM_STREAK_DAYS and all(
        any(level in (RiskEventLevel.MEDIUM, RiskEventLevel.HIGH) for level in day) for day in recent
    )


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

        # 2-1. 최근 MEDIUM_STREAK_DAYS일 상담 위험 등급 (하루별)
        streak_start = base_start - timedelta(days=MEDIUM_STREAK_DAYS - 1)
        levels_by_day: dict = {base_date - timedelta(days=i): [] for i in range(MEDIUM_STREAK_DAYS - 1, -1, -1)}
        for created_at, level in await self.repo.find_chat_levels(user_id, streak_start, base_end):
            levels_by_day[service_day(created_at)].append(level)

        # 2-2. 일 점수: 접속이 없는 날은 직전 점수를 이어 쓴다.
        prev_scores = await self.repo.find_recent_scores(user_id, base_start - timedelta(days=SCORE_HISTORY_DAYS))
        started = await self.repo.find_started_at(user_id, base_start, base_end)
        if started:
            levels = levels_by_day[base_date]
            score = day_score(levels)
            detail = {"max_level": max(levels, key=LEVEL_POINT.get).value if levels else None,
                      "count": len(levels), "sessions": len(started)}
        else:
            score = float(prev_scores[-1].score) if prev_scores else 0
            detail = {"filled": True}

        # 2-3. 7일 평균 변화: 오늘 값은 detail에 남겨 다음 날 "2일 연속" 판정에 쓴다.
        diff = mean_diff([float(s.score) for s in prev_scores] + [score])
        if diff is not None:
            detail["mean_diff"] = round(diff, 2)
        yesterday = prev_scores[-1] if prev_scores and prev_scores[-1].base_date == base_start - timedelta(days=1) else None
        prev_diff = (yesterday.detail or {}).get("mean_diff") if yesterday else None

        # 2-4. 판정 -> finding 목록 {"origin", "level", "category", "evidence", "origin_id", "action"}
        findings = (
            await self._check_assessment(user_id, now)
            + self._check_trend(diff, prev_diff, list(levels_by_day.values()))
            + await self._check_inactive(user_id, now)
        )
        categories = {finding["category"] for finding in findings}
        trend_flag = next((flag for flag in TREND_FLAG_PRIORITY if flag.value in categories), DailyRiskScoreTrendFlag.NONE)

        row = await self.repo.create_daily_risk_score(
            user_id=user_id, base_date=base_start, score=score,
            trend_flag=trend_flag, detail=detail, created_at=now,
        )

        # 2-5. 추세·미접속은 일 점수 행을 근거(origin_id)로 단다.
        created = 0
        for finding in findings:
            finding["origin_id"] = finding["origin_id"] or row.id
            created += await self._create_event(user_id, finding, now)
        return created


    # 3. 자가검사 급상승 (판단-15): 최근 ASSESS_LOOKBACK 안의 미확인 결과마다 직전 결과와 비교
    async def _check_assessment(self, user_id: int, now: datetime) -> list[dict]:
        findings = []
        for result in await self.repo.find_unchecked_assessments(user_id, now - ASSESS_LOOKBACK):
            prev = await self.repo.find_previous_assessment(result)
            if prev and is_jump(prev.total_score, result.total_score):
                findings.append({
                    "origin": RiskEventOrigin.ASSESSMENT, "level": RiskEventLevel.MEDIUM, "category": "assessment_jump",
                    "evidence": f"PHQ-9 {prev.total_score} → {result.total_score}점", "origin_id": result.id,
                    "action": RiskEventActionAction.REVIEW,
                })
        return findings


    # 4. 추세 악화 (판단-10·04)
    # - medium 이상 MEDIUM_STREAK_DAYS일 연속 -> high + escalate
    # - 7일 평균 변화가 오늘과 전날 모두 TREND_MEAN_DIFF 이상 -> medium + review
    @staticmethod
    def _check_trend(diff: float | None, prev_diff: float | None, levels_by_day: list[list[RiskEventLevel]]) -> list[dict]:
        findings = []
        if medium_streak(levels_by_day):
            findings.append({
                "origin": RiskEventOrigin.TREND, "level": RiskEventLevel.HIGH, "category": "medium_3days",
                "evidence": f"상담 위험 medium 이상 {MEDIUM_STREAK_DAYS}일 연속", "origin_id": None,
                "action": RiskEventActionAction.ESCALATE,
            })
        if diff is not None and prev_diff is not None and min(diff, prev_diff) >= TREND_MEAN_DIFF:
            findings.append({
                "origin": RiskEventOrigin.TREND, "level": RiskEventLevel.MEDIUM, "category": "rising",
                "evidence": f"7일 평균 일 점수 {diff:+.1f}점 (2일 연속 +{TREND_MEAN_DIFF} 이상)", "origin_id": None,
                "action": RiskEventActionAction.REVIEW,
            })
        return findings


    # 5. 장기 미접속 (판단-11): RISK_HISTORY_DAYS 안 위험 이력이 있고 마지막 접속(서비스 하루)이 INACTIVE_DAYS일 이상 전
    # - 마지막 접속 이후 미접속 기록이 이미 있으면 만들지 않는다. (다시 접속하기 전까지 한 번만)
    async def _check_inactive(self, user_id: int, now: datetime) -> list[dict]:
        last = await self.repo.find_last_started_at(user_id)
        if last is None:
            return []
        days = (service_day(now) - service_day(last)).days
        if days < INACTIVE_DAYS or not await self.repo.has_risk_history(user_id, now - timedelta(days=RISK_HISTORY_DAYS)):
            return []
        if await self.repo.exists_event(user_id, RiskEventOrigin.INACTIVE, last):
            return []
        return [{
            "origin": RiskEventOrigin.INACTIVE, "level": RiskEventLevel.MEDIUM, "category": "inactive_7days",
            "evidence": f"마지막 접속 {last.astimezone(KST):%m-%d} ({days}일 전)", "origin_id": None,
            "action": RiskEventActionAction.ESCALATE,
        }]


    # 6. risk_event 1건 + 시스템 대응 1건 + 담당 의사마다 crisis 알림 (flush까지) -> 만들었으면 True
    # - 추세·미접속: REPEAT_SUPPRESS_DAYS 안에 처리 전(open)인 같은 경보가 있으면 만들지 않는다.
    #   (자가검사는 결과 id로 이미 한 번만 판정한다)
    async def _create_event(self, user_id: int, finding: dict, now: datetime) -> bool:
        origin = finding["origin"]
        if origin != RiskEventOrigin.ASSESSMENT and await self.repo.exists_event(
            user_id, origin, now - timedelta(days=REPEAT_SUPPRESS_DAYS), finding["category"], open_only=True
        ):
            return False

        event = await self.llm_repo.create_risk_event(
            message_id=None, user_id=user_id, level=finding["level"], source=RiskEventSource.RULE,
            evidence=finding["evidence"], status=RiskEventStatus.OPEN, origin=origin, origin_id=finding["origin_id"],
            category=finding["category"], model_version=MODEL_VERSION, created_at=now,
            due_at=now + MEDIUM_DUE if finding["level"] == RiskEventLevel.MEDIUM else None,
            is_repeated=False, is_uncertain=False,
        )
        await self.llm_repo.create_risk_event_action(
            risk_event_id=event.id, actor_type=RiskEventActionActorType.SYSTEM, action=finding["action"], created_at=now
        )
        title, content = NOTIFICATION_TEXT[origin]
        await self.llm_repo.create_notifications([
            {"user_id": doctor_id, "risk_event_id": event.id, "notification_type": NotificationType.CRISIS,
             "title": title, "content": content, "sent_at": now}
            for doctor_id in await self.llm_repo.find_care_doctor_ids(user_id)
        ])
        return True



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
