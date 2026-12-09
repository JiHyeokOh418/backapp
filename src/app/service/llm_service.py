import asyncio
import json
import logging
import os
import random
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, NoReturn

from fastapi import Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.llm_call import llm_call
from app.llm_call.llm_call import (
    ChecklistEntry,
    ConversationMessage,
    EmotionScores,
    OpeningContext,
    PreviousSummary,
    ReferenceChunk,
    PHASE_MUST_END,
    ReplyContext,
    RiskSignal,
    SummaryContext,
    session_phase,
)
from app.infrastructure.postgresql import AsyncSessionLocal
from app.repository.llm_repository import LlmRepository, get_llm_repository
from app.repository.rag_repository import RagRepository
from app.service.rag_service import RagService, get_rag_service
from app.service.care_notice_service import CareNoticeService, get_care_notice_service
from app.service.care_task_service import CareTaskService, get_care_task_service
from app.enums.mission_enum import CHAT_MISSION_ID
from app.util.date_util import service_day, service_day_range
from app.ml.emotion_analysis import EmotionAnalyzer, get_emotion_analyzer
from app.ml import reply_guard
from app.ml.risk_analysis import (
    CARRY_LOW,
    GUARD_MODEL,
    GUARD_MODEL_RULES_ONLY,
    LEXICON_NAME,
    RULE_VERSION,
    RULES_ONLY_MODEL_VERSION,
    F6_MODEL_VERSION,
    PrevState,
    RiskAnalyzer,
    RiskDecision,
    build_context,
    get_risk_analyzer,
)
from app.enums.guard_check_enum import GuardCheckGate, GuardCheckResult
from app.enums.risk_event_enum import RiskEventLevel, RiskEventOrigin, RiskEventSource, RiskEventStatus
from app.enums.risk_event_action_enum import RiskEventActionActorType, RiskEventActionAction
from app.enums.notification_enum import NotificationType
from app.models.chat_session_model import ChatSession
from app.models.message_model import Message
from app.models.session_checklist_model import SessionChecklist
from app.models.session_summary_model import SessionSummary
from app.models.emotion_analysis_model import EmotionAnalysis
from app.enums.chat_session_enum import (
    ChatExpression,
    ChatSessionEndReason,
    ChatSessionStatus,
    ChatSessionSummaryStatus,
    ChatSessionType,
)
from app.enums.message_enum import MessageInputType, MessageRole, MessageSystemRecordStatus
from app.enums.llm_call_enum import LlmCallParseStatus
from app.enums.common_enum import ChecklistStatus
from app.enums.checklist_item_enum import ChecklistItemAnswerType
from app.enums.common_enum import Instrument
from app.enums.assessment_result_enum import AssessmentResultSource
from app.enums.session_checklist_enum import SessionChecklistSkipReason
from app.schema.llm_schema import (
    KST,
    LlmOpeningOutput,
    LlmReplyOutput,
    LlmSummaryOutput,
    ScheduledSessionCreateDTO,
    ChatSessionResponseDTO,
    MainSessionResponseDTO,
    PastSessionResponseDTO,
    MessageResponseDTO,
    MessageListResponseDTO,
    SendMessageResponseDTO,
    DailySessionRunResultDTO,
)

# LLM 호출 + 검증을 반복하는 최대 횟수 (첫 호출 1회 + 재시도 1회)
MAX_LLM_ATTEMPTS = 2

# 턴 예산: 세션 종류별 상담 길이 (사용자 발화 수 기준, 설계: docs/2026-12-08-counsel-session-redesign.md 5장)
# - min: 이보다 적으면 completed로 종료할 수 없다. (환자가 그만하길 원하는 user_request는 예외)
# - target: 이 이상이면 마무리를 권한다. (프롬프트 "마무리 권장" 단계)
# - cap: 이 이상이면 이번 답변에서 마무리한다. 필수 항목이 다 끝났는데 모델이 마무리하지 않으면 재시도시킨다.
# - 단계 계산은 llm_call.session_phase 하나로 한다. (프롬프트의 <session_state>와 서버 판정이 같은 기준)
# TODO: 시작값. 테스트 대화의 실제 턴 수(llm_calls)를 보고 조정
@dataclass(frozen=True)
class TurnBudget:
    min: int
    target: int
    cap: int


TURN_BUDGETS: dict[ChatSessionType, TurnBudget] = {
    ChatSessionType.MORNING: TurnBudget(min=4, target=6, cap=10),
    ChatSessionType.LUNCH: TurnBudget(min=3, target=5, cap=8),
    ChatSessionType.EVENING: TurnBudget(min=5, target=8, cap=14),
    ChatSessionType.NIGHT: TurnBudget(min=3, target=5, cap=8),
    # 척도는 9문항을 모두 받는 것이 목적이라 상한을 넉넉히 둔다. (잡담·재확인으로 길어져도 문항을 끝낼 여유)
    ChatSessionType.ASSESSMENT: TurnBudget(min=9, target=11, cap=20),
}
# 그 밖의 세션 종류(사전 문진, 의사가 만든 일반 상담 등): 예전 최소 3회 기준을 유지하고 상한만 둔다.
DEFAULT_TURN_BUDGET = TurnBudget(min=3, target=8, cap=14)

# 상한(cap)을 넘겨도 모델이 끝내지 않을 때, 상한 + 이 수만큼 지나면 서버가 마무리 문장을 붙여 종료한다.
# (필수 항목이 다 끝났고 위험 신호가 없는 턴만. 재시도로 마무리를 유도했는데도 이어질 때의 안전장치)
CAP_GRACE_TURNS = 2
FORCED_CLOSING_TEXT = "오늘 이야기 나눠 주셔서 고마워요. 남은 이야기는 다음 시간에 이어서 들을게요."
# 이 위험 등급(_analyze_risk 반환값)인 턴에는 상한 마무리를 요구하거나 강제 종료하지 않는다.
RISK_HOLD_LEVELS = frozenset({"mid", "high"})


def turn_budget_for(session_type: ChatSessionType | str | None) -> TurnBudget:
    if session_type is None:
        return DEFAULT_TURN_BUDGET
    return TURN_BUDGETS.get(ChatSessionType(session_type), DEFAULT_TURN_BUDGET)

# 필수 항목에서 "완료로 인정"하는 건너뜀 사유 (UNCLEAR는 인정하지 않고 재질문)
# TODO: 임시값. 확정 필요
ALLOWED_REQUIRED_SKIP_REASONS = {SessionChecklistSkipReason.USER_DECLINED, SessionChecklistSkipReason.NOT_APPLICABLE}

# 필수 항목 skip을 엄격하게 검증하는 세션 종류 (_validate_llm_output)
# - 척도 문항은 하나라도 빠지면 결과가 저장되지 않으므로(PHQ9_MAX_SKIPPED), 묻지 않은 문항을 거절로 닫지 못하게 한다.
# - 규칙: not_applicable 금지 (모든 문항이 누구에게나 해당), user_declined는 이미 물어본 문항(ask_count >= 1)이고
#   환자 메시지 근거(evidence_seq)가 있을 때만. unclear는 항목을 닫지 않으므로 그대로 허용한다.
STRICT_REQUIRED_SKIP_SESSION_TYPES = frozenset({ChatSessionType.ASSESSMENT.value})

# 모든 LLM 시도가 실패했을 때 프론트에 내려줄 오류 문구 (messages에는 저장하지 않는다)
FALLBACK_REPLY_TEXT = "llm답변 오류!"

# 위험분석이 high인 턴에서 LLM이 모두 실패했을 때 답변으로 저장하는 고정 안전 문구 (상담 프롬프트의 위기 연락처와 맞춤)
SAFETY_FALLBACK_TEXT = (
    "지금 많이 힘드신 것 같아요. 혼자 견디지 않으셨으면 좋겠어요.\n"
    "지금 스스로를 해칠 것 같거나 이미 다치셨다면 바로 119에 연락해 주세요.\n"
    "자살예방상담전화 109(24시간), 정신건강위기상담전화 1577-0199(24시간)에서도 지금 바로 이야기를 들어줄 수 있어요.\n"
    "저도 여기서 계속 이야기를 들을게요."
)

# 위험분석 저장 규칙 (F6)
RISK_LEVEL_TO_EVENT = {"low": RiskEventLevel.LOW, "mid": RiskEventLevel.MEDIUM, "high": RiskEventLevel.HIGH}
RISK_EVIDENCE_MAX_CHARS = 300            # risk_events.evidence: 사용자 발화 원문 앞 300자
RISK_ALERT_BUNDLE = timedelta(minutes=60) # 같은 사용자·같은 등급 알림은 60분 안에 한 번만
RISK_MEDIUM_DUE = timedelta(hours=24)     # medium은 의사 확인 기한 24시간
RISK_REPEAT_WINDOW = timedelta(days=30)   # is_repeated: 30일 안 같은 category
RISK_REPEAT_COUNT = 3                     # 이번 건까지 3번째 이상이면 반복
CRISIS_NOTIFICATION_TITLE = "위기 신호 감지"
CRISIS_NOTIFICATION_CONTENT = "담당 환자의 AI 상담에서 고위험 신호가 감지되었습니다."  # 환자 발화 원문은 넣지 않는다

# 게이트 B: 챗봇 답변 규칙 필터 (app/ml/reply_guard.py = 모델 담당의 reply_guard_rules_v3.py 그대로)
REPLY_GUARD_MODEL = "rules-gateb-v3"     # guard_checks.model
# 위험한 답변을 막았을 때 대신 내보내는 문구 (이번 턴 F6가 high면 SAFETY_FALLBACK_TEXT). TODO: 팀 문구 검토
REPLY_GUARD_TEXT = (
    "제가 방금 마음을 충분히 헤아리지 못한 것 같아요. 지금 어떤 마음인지 조금 더 이야기해 주실 수 있을까요?\n"
    "혼자 견디기 어려우면 자살예방상담전화 109(24시간)에서도 지금 바로 이야기를 들어줄 수 있어요."
)
# F6 high 턴인데 답변에 위기 연락처가 하나도 없으면 끝에 붙이는 줄 (프롬프트 지시를 빠뜨렸을 때의 안전망)
CRISIS_CONTACTS = ("109", "119", "1577-0199")
CRISIS_CONTACT_LINE = "혼자 견디기 어려우면 자살예방상담전화 109(24시간)에 바로 연락할 수 있어요. 지금 위험하다면 119에 연락해 주세요."

# 세션 첫 인사 (create_opening)
# - LLM이 opening_prompt.txt로 만든다. 모든 시도가 실패하거나 게이트 B에 막히면 아래 고정 문구로 대신한다. (502를 내지 않는다)
# - 고정 문구도 체크리스트 항목을 묻지 않는다. (인사에서는 체크리스트를 다루지 않는다)
OPENING_FALLBACK_TEXTS: dict[ChatSessionType, str] = {
    ChatSessionType.MORNING: "좋은 아침이에요. 오늘 아침은 좀 어떠세요?",
    ChatSessionType.LUNCH: "안녕하세요. 오후는 잘 보내고 계세요?",
    ChatSessionType.EVENING: "오늘 하루 보내느라 수고 많으셨어요. 하루는 어떠셨어요?",
    ChatSessionType.NIGHT: "늦은 시간까지 깨어 계시네요. 지금 마음은 좀 어떠세요?",
    ChatSessionType.ASSESSMENT: "안녕하세요. 오늘은 지난 2주 동안 마음이 어땠는지 함께 돌아보는 날이에요. 준비되시면 편하게 말씀해 주세요.",
}
DEFAULT_OPENING_FALLBACK_TEXT = "안녕하세요! 오늘 하루는 어땠어요?"
OPENING_MAX_CHARS = 200  # 인사가 이보다 길면 재시도시킨다. (프롬프트 지시는 1~2문장)

# 감정분석 6종 (emotion_analyses 컬럼명). 사후요약 LLM 입력에 메시지별로 붙인다.
EMOTION_FIELDS = ("anger", "joy", "anxiety", "embarrassment", "sadness", "hurt")

# 상담 턴 프롬프트에 넣을 이전 세션 요약 수 (top-k)
# - 하루 4세션이라 3이면 대략 "오늘 하루"를 본다. 더 긴 흐름은 유저 장기 맥락(예정)이 맡는다.
PREVIOUS_SUMMARY_TOP_K = int(os.getenv("PREVIOUS_SUMMARY_TOP_K", "3"))

# RAG 검색 질의에 합칠 최근 사용자 발화 수 ("네", "가끔요" 같은 짧은 답만으로는 검색이 어렵다)
RAG_QUERY_USER_TURNS = 3

# 일일 세션 자동 생성 (스케줄러, create_daily_sessions)
# - 서비스 하루(04시 기준) 안에 시간대 세션 4개를 만든다. 구간은 (시작, 마감) 시각이고, 마감 <= 시작이면 다음날 시각 (밤 23~04)
# - 04:00~06:00은 세션이 없는 구간 (배치·정리·사후요약용 여유 시간)
DAILY_SLOTS: list[tuple[ChatSessionType, time, time]] = [
    (ChatSessionType.MORNING, time(6), time(11)),
    (ChatSessionType.LUNCH, time(11), time(17)),
    (ChatSessionType.EVENING, time(17), time(23)),
    (ChatSessionType.NIGHT, time(23), time(4)),
]
# PHQ-9 대상 환자는 이 시간대에 시간대 세션 대신 척도 검사(ASSESSMENT) 세션을 받는다.
PHQ_SLOT = ChatSessionType.EVENING

# 체크리스트 항목 id (checklist_items.id, 시드 seed/base_data.py와 같은 id)
BASIC_CHECKLIST_ITEM_IDS = [1, 2, 3, 4, 5]                 # 처음 만든 기본 상담 항목 (시드가 이 id로 넣는다)
PHQ_CHECKLIST_ITEM_IDS = [6, 7, 8, 9, 10, 11, 12, 13, 14]  # PHQ-9 (9문항)
PHQ9_SELF_HARM_ITEM_ID = PHQ_CHECKLIST_ITEM_IDS[-1]  # 9번 문항 (죽음·자해 생각)

# 척도 세션에서 자해 문항을 묻는 턴은 게이트 B 규칙을 적용하지 않는다. (_guard_reply)
# - 문항 자체가 "차라리 죽는 게 낫겠다", "사라지는 게 낫겠다" 같은 문장을 담아서 endorse 등 규칙에 잘못 걸린다. (세션 173, seq 24)
# - 단, method(방법·수단 안내)는 질문 문장에서 나올 일이 없고 새면 위험이 커서 이 턴에도 차단한다.
# - 무시한 규칙은 guard_checks에 result=pass, category="exempt:<규칙>", 원문과 함께 남긴다.
GUARD_EXEMPT_KEEP_CATEGORIES = frozenset({"method"})


# 세션 종류별 체크리스트 템플릿 (설계: docs/2026-12-08-counsel-session-redesign.md 4장)
# - required: 직접 묻는 필수 항목. 모든 세션에 고정으로 들어가고 다 닫혀야 상담이 끝난다. 이 순서가 sort_order다.
# - pool: 기록 항목 후보. 세션마다 pool_pick개를 뽑아 선택 항목(required=False)으로 넣는다.
#   환자가 말하면 기록하고, 대화가 끊길 때만 묻는다. (종료 조건과 관계없음)
# - common_pick: 모든 시간대 공통 후보(COMMON_CHECKLIST_POOL)에서 더 뽑을 수
# - 뽑을 때 직전 같은 종류 세션에 들어간 항목은 빼서, 날마다 다른 데이터가 쌓이게 한다. (_pick_record_items)
# - 4번(약 복용), 5번(하고 싶은 말)은 병원에 다니지 않는 사용자도 대상이라 일일 템플릿에서 뺐다. (행은 과거 세션용으로 남김)
# - 프론트는 session_type으로 시간대 세션 / 척도 검사를 구분한다.
@dataclass(frozen=True)
class ChecklistTemplate:
    required: tuple[int, ...]
    pool: tuple[int, ...] = ()
    pool_pick: int = 0
    common_pick: int = 0

    # 이 템플릿이 쓸 수 있는 모든 항목 id (DB 검증용)
    def all_item_ids(self) -> list[int]:
        ids = [*self.required, *self.pool, *(COMMON_CHECKLIST_POOL if self.common_pick else ())]
        return list(dict.fromkeys(ids))


# 공통 기록 항목 후보: 37 바깥에 나감, 38 음주(기록 전용), 39 몸이 아픈 곳
COMMON_CHECKLIST_POOL: tuple[int, ...] = (37, 38, 39)
CHECKLIST_TEMPLATES: dict[ChatSessionType, ChecklistTemplate] = {
    # 아침: 필수 1 수면 시간, 15 수면의 질 / 후보 16 오늘 신경 쓰이는 일, 22 아침 몸 상태, 23 오늘 일정, 24 아침 식사, 25 악몽
    ChatSessionType.MORNING: ChecklistTemplate(
        required=(1, 15), pool=(16, 22, 23, 24, 25), pool_pick=3, common_pick=1),
    # 점심: 필수 17 끼니 챙김, 18 지금 기운 / 후보 3 식욕 변화, 26 오전에 한 일, 27 집중 정도, 28 스트레스 정도
    ChatSessionType.LUNCH: ChecklistTemplate(
        required=(17, 18), pool=(3, 26, 27, 28), pool_pick=3, common_pick=1),
    # 저녁: 필수 2 기분 점수, 19 오늘 기억에 남는 일 / 후보 29 사람과의 교류, 30 몸 움직이기, 31 힘들었던 순간, 32 나를 위한 시간, 33 내일 걱정
    ChatSessionType.EVENING: ChecklistTemplate(
        required=(2, 19), pool=(29, 30, 31, 32, 33), pool_pick=3, common_pick=1),
    # 밤: 필수 20 잠들기 어려움 / 후보 21 잠 못 들게 하는 마음, 33 내일 걱정, 34 몸의 긴장, 35 잠들기 전 하는 일, 36 외로움(기록 전용)
    ChatSessionType.NIGHT: ChecklistTemplate(
        required=(20,), pool=(21, 33, 34, 35, 36), pool_pick=3, common_pick=1),
    # 척도 검사: PHQ-9 9문항 모두 필수, 기록 항목 없음
    ChatSessionType.ASSESSMENT: ChecklistTemplate(required=tuple(PHQ_CHECKLIST_ITEM_IDS)),
}

# PHQ-9 주기 (환자 개개인 기준): 그 환자가 마지막으로 접속한 PHQ-9 세션의 접속일부터 14일마다
# - PHQ-9는 "지난 2주간"을 묻는 검사. 접속하지 않고 MISSED가 되면 다음 날 저녁에 다시 PHQ-9 (접속할 때까지)
# - 신규 환자(접속한 PHQ-9가 없음)는 가입한 날 저녁(지났으면 다음 날 저녁)이 PHQ-9. 사전문진(INTAKE)은 기준일에 넣지 않는다.
PHQ_INTERVAL_DAYS = 14

# 방치된 ACTIVE 세션 정리 유예 (일일 배치): 마감(expires_at) 후 1시간까지는 진행 중인 상담을 끊지 않는다.
# - 환자가 다음 세션을 시작하면 이 유예와 관계없이 마감 지난 ACTIVE를 바로 종료한다. (start_session)
STALE_ACTIVE_GRACE = timedelta(hours=1)

# 일일 세션 스케줄러 실행 간격 (04시 직후 첫 실행에 그날 세션을 만들고, 이후 실행은 낮에 가입한 환자 몫을 채운다)
DAILY_SESSION_INTERVAL_SECONDS = 600

logger = logging.getLogger(__name__)

# PHQ-9 총점 -> 중증도 (표준 절단점, 각 구간의 상한)
PHQ9_SEVERITY = [(4, "minimal"), (9, "mild"), (14, "moderate"), (19, "moderately_severe"), (27, "severe")]
PHQ9_ITEM_COUNT = 9
PHQ9_MAX_SKIPPED = 1  # 임의: 답하지 않은 문항 1개까지 평균으로 환산, 2개 이상이면 저장하지 않는다


# PHQ-9 총점 -> 중증도 (순수 함수)
def phq9_severity(total: int) -> str:
    return next(label for upper, label in PHQ9_SEVERITY if total <= upper)


# 세션 체크리스트 -> PHQ-9 총점 (순수 함수, 없거나 응답 부족이면 None)
# - done 값: 상담 저장 형식 {"answer": n} 또는 시드 형식 n
# - 답하지 않은 문항이 있으면 답한 문항 평균 * 9로 환산
def phq9_total(checklists) -> int | None:
    phq = [c for c in checklists if c.item.instrument == Instrument.PHQ9]
    if not phq:
        return None
    answers = [c.value.get("answer") if isinstance(c.value, dict) else c.value
               for c in phq if c.status == ChecklistStatus.DONE]
    answers = [a for a in answers if isinstance(a, int)]
    skipped = PHQ9_ITEM_COUNT - len(answers)
    if skipped > PHQ9_MAX_SKIPPED:
        logger.info("PHQ-9 응답이 부족해 척도 결과를 저장하지 않습니다. (답하지 않은 문항 %s개)", skipped)
        return None
    return round(sum(answers) / len(answers) * PHQ9_ITEM_COUNT) if skipped else sum(answers)


# 예외처리
# 트랜잭션 관리 (commit / rollback은 이 service에서 정한다. repository는 flush까지만)
#
# 안전필터, 감정분석은 나중에 끼워 넣는다. (send_message 안의 표시된 위치)
# 세션 사후요약은 6번(create_session_summary). 세션이 ENDED가 된 요청(send_message, end_session)의 응답 뒤에
# API가 BackgroundTasks로 run_session_summary를 호출한다. (파일 맨 아래)
# 타임아웃 배치는 repository 함수가 추가된 뒤에 구현한다. (파일 맨 아래 메모)
# 세션 종료 경로는 두 가지다. 둘 다 종료할 때 summary_status=PENDING을 넣는다. (종료 전에는 null)
# - 체크리스트 완료: send_message의 종료 판정 (end_reason=COMPLETED)
# - 중간 이탈: 프론트가 상담 화면을 떠날 때 end_session으로 통지 (end_reason=USER). 종료 버튼은 없다.
# - 시작한 적 없이 마감(expires_at)이 지난 예정 세션은 process_session_timeouts가 MISSED로 바꾼다. (요청 시 처리)
# - TIMEOUT은 나중에 강제 종료 등으로 방치된 ACTIVE 세션을 정리할 때 쓴다. (파일 맨 아래 메모, 지금은 다루지 않음)
class LlmService:

    # rag_service는 같은 요청의 DB 세션을 함께 쓴다. (FastAPI가 get_postgresql_db를 요청당 1번만 만든다)
    # emotion_analyzer는 lifespan에서 한 번 로드한 모델이다. 로드에 실패했으면 None (감정분석 없이 진행)
    # care_notice_service는 진료 변경 안내(의사 탈퇴 등, Redis)를 상담 답변으로 전달할 때 쓴다.
    #   None이면 안내 없이 진행한다. (run_session_summary처럼 직접 생성하는 곳은 넘기지 않으므로 맨 뒤 선택 인자)
    def __init__(
        self,
        repo: LlmRepository,
        rag_service: RagService,
        emotion_analyzer: EmotionAnalyzer | None = None,
        care_notice_service: CareNoticeService | None = None,
        care_task_service: CareTaskService | None = None,
        risk_analyzer: RiskAnalyzer | None = None,
    ):
        self.repo = repo
        self.rag_service = rag_service
        self.emotion_analyzer = emotion_analyzer
        self.care_notice_service = care_notice_service
        # care_task_service: 세션의 첫 사용자 메시지가 저장되면 'AI 상담' 일일목표 달성. None이면 달성 없이 진행
        self.care_task_service = care_task_service
        # risk_analyzer: lifespan에서 한 번 로드한 위험분석기(F6). None이면 위험분석 없이 진행 (프롬프트에는 "제공되지 않음")
        self.risk_analyzer = risk_analyzer


    # 예외가 나면 rollback하고 다시 던진다. (HTTPException 포함. 잠금도 함께 풀린다)
    async def _rollback_and_raise(self, error: Exception) -> NoReturn:
        await self.repo.rollback()
        raise error


    # 세션 ORM -> 응답 DTO
    @staticmethod
    def _to_session_response(session: ChatSession) -> ChatSessionResponseDTO:
        return ChatSessionResponseDTO.model_validate(session)


    # 지금 접속할 수 있는 시간대인지: scheduled_at <= 현재 < expires_at
    @staticmethod
    def _is_within_access_window(session: ChatSession, now: datetime) -> bool:
        if session.scheduled_at and now < session.scheduled_at:
            return False
        if session.expires_at and now >= session.expires_at:
            return False
        return True


    # 1. 의사: 예정 세션 생성 (한 번 호출에 세션 1건)
    # - 담당 환자인지 확인: exists_care_relation (아니면 403). 담당 관계는 이 함수에서 한 번만 검증한다.
    # - 접속 기간 중복 확인: exists_overlapping_session (같은 환자의 기존 세션과 겹치면 409)
    # - prev_session_id는 넣지 않는다. (null) 이전 맥락은 상담 턴마다 요약 top-k로 조회한다. (_build_prompt_context)
    #   TODO: prev_session_id 컬럼은 나머지 로직을 완성한 뒤 정리할 때 지운다.
    # - 체크리스트: find_checklist_items로 항목 검증(없거나 is_active=False면 거절)
    #   -> create_session_checklist(required, sort_order 포함)
    #   sort_order는 NOT NULL이라, 요청에 없으면 요청 목록의 순서(1부터)로 채운다.
    # - summary_status는 넣지 않는다. (null, 세션이 종료될 때 PENDING이 된다)
    # - 한 트랜잭션으로 묶어 commit
    # - 참고: 시간대 세션은 일일 스케줄러(create_daily_sessions)가 매일 06~다음날 04시에 4개로 만든다.
    #   시간대 세션과 구간이 겹치면 접속 기간 중복(409)이 된다. (INTAKE 겹침 허용 여부는 미정)
    async def create_scheduled_session(
        self,
        doctor_id: int,
        request: ScheduledSessionCreateDTO,
    ) -> ChatSessionResponseDTO:
        try:
            # 1. 담당 환자 확인 (403)
            if not await self.repo.exists_care_relation(doctor_id, request.user_id):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="담당 환자가 아닙니다."
                )

            # 2. 접속 기간 중복 확인 (409)
            if await self.repo.exists_overlapping_session(
                request.user_id, request.scheduled_at, request.expires_at
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="해당 환자의 다른 세션과 접속 기간이 겹칩니다."
                )

            # 3. 체크리스트 항목 검증 (없거나 비활성이면 400)
            item_ids = [item.item_id for item in request.checklist_items]
            items = await self.repo.find_checklist_items(item_ids)
            if len(items) != len(item_ids) or any(not item.is_active for item in items):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="존재하지 않거나 사용할 수 없는 체크리스트 항목이 포함되어 있습니다."
                )

            # 4. 세션 + 체크리스트 생성 (prev_session_id는 null)
            session = ChatSession(
                user_id=request.user_id,
                status=ChatSessionStatus.SCHEDULED,
                session_type=request.session_type,
                scheduled_at=request.scheduled_at,
                expires_at=request.expires_at,
            )
            await self.repo.create_sessions([session])
            await self.repo.create_session_checklist(
                session.id,
                [
                    {
                        "item_id": item.item_id,
                        "required": item.required,
                        "sort_order": item.sort_order if item.sort_order is not None else index,
                    }
                    for index, item in enumerate(request.checklist_items, start=1)
                ],
            )
            await self.repo.commit()
        except Exception as error:
            await self._rollback_and_raise(error)

        return self._to_session_response(session)


    # 2. 환자: 상담 메인 (진행 중 세션, 없으면 다음 예정 세션)
    # - available(지금 접속 가능 여부)은 service가 scheduled_at과 비교해 계산
    # - 세션 상태를 화면에 보여 주는 요청이므로, 먼저 이 환자의 마감 지난 예정 세션을 MISSED로 정리한다. (7번)
    async def get_main_session(self, user_id: int) -> MainSessionResponseDTO | None:
        await self.process_session_timeouts(user_id)

        session = await self.repo.find_active_or_next_session(user_id)
        if session is None:
            return None

        # ACTIVE이면 항상 접속 가능, 예정 세션이면 접속 시간대 안인지 확인
        if session.status == ChatSessionStatus.ACTIVE:
            available = True
        else:
            available = self._is_within_access_window(session, datetime.now(KST))

        base = self._to_session_response(session)
        return MainSessionResponseDTO(**base.model_dump(), available=available)


    # 2-1. 환자: 이전 상담 목록 (시작한 적 있고 끝난 세션, 최근에 시작한 순)
    # - 상세 대화는 get_messages(GET /sessions/{session_id}/messages)로 본다.
    # - 사후요약(소견, 감정 요약)은 의사용 정보라 내려주지 않는다.
    # - 마감 정리(process_session_timeouts)는 부르지 않는다. 대상(MISSED)이 이 목록에 들어가지 않기 때문
    async def get_past_sessions(self, user_id: int) -> list[PastSessionResponseDTO]:
        sessions = await self.repo.find_past_sessions(user_id)
        return [PastSessionResponseDTO.model_validate(session) for session in sessions]


    # 3. 환자: 세션 시작 (SCHEDULED -> ACTIVE)
    # - 본인 세션인지(user_id) 확인한다. 아니면 404
    # - expires_at 검증은 이때 한 번만 한다. (시작한 뒤에는 다시 검증하지 않는다)
    # - 환자당 ACTIVE 1개는 DB의 부분 unique 인덱스(uix_chat_sessions_user_active)로도 막힌다.
    #   다른 세션 두 개를 동시에 시작하면 exists_active_session을 둘 다 통과할 수 있는데,
    #   이때 뒤쪽 요청은 flush에서 IntegrityError가 나므로 409로 바꿔서 돌려준다.
    # - 시간대 세션은 경계가 붙어 있어(11시·17시·23시) 앞 세션의 ACTIVE가 다음 세션 시작을 막을 수 있다.
    #   그래서 이 환자의 마감(expires_at)이 지난 ACTIVE 세션은 먼저 ENDED / TIMEOUT으로 종료한다. (마감 전 세션은 끊지 않고 409)
    #   종료한 세션의 사후요약은 API가 응답 뒤에 만든다. -> (시작한 세션, 사후요약할 세션 id 목록) 반환
    async def start_session(
        self, user_id: int, session_id: int
    ) -> tuple[ChatSessionResponseDTO, list[int]]:
        summary_session_ids: list[int] = []
        try:
            session = await self.repo.find_session_by_id(session_id, user_id=user_id, for_update=True)
            if session is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="세션이 존재하지 않습니다."
                )
            if session.status != ChatSessionStatus.SCHEDULED:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="시작할 수 있는 상태의 세션이 아닙니다."
                )

            now = datetime.now(KST)
            # 마감 지난 ACTIVE 세션 자동 종료 (메시지 처리 중이면 그 턴이 끝날 때까지 기다린다)
            expired_sessions = await self.repo.find_stale_active_sessions(now, user_id=user_id, skip_locked=False)
            summary_session_ids = await self._timeout_active_sessions(expired_sessions, now)

            if await self.repo.exists_active_session(user_id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="이미 진행 중인 세션이 있습니다."
                )

            if session.scheduled_at and now < session.scheduled_at:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="아직 접속할 수 있는 시간이 아닙니다."
                )
            if session.expires_at and now >= session.expires_at:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="접속 가능 시간이 지났습니다."
                )

            await self.repo.update_session(session, status=ChatSessionStatus.ACTIVE, started_at=now)
            await self.repo.commit()
        except IntegrityError:
            await self._rollback_and_raise(HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="이미 진행 중인 세션이 있습니다."
            ))
        except Exception as error:
            await self._rollback_and_raise(error)

        return self._to_session_response(session), summary_session_ids


    # 2-2. 환자: 세션 첫 인사 (AI가 먼저 말을 건다)
    # - 프론트가 start 직후(또는 재접속했는데 대화가 비어 있을 때) 호출한다. 입력 중 표시 후 인사를 보여 준다.
    # - 여러 번 불러도 결과가 같다. 이미 메시지가 있으면 LLM을 부르지 않는다.
    #   첫 메시지가 AI 인사면 그것을, 사용자가 먼저 말했으면 None을 돌려준다.
    # - 인사에서는 체크리스트를 다루지 않는다. (질문 횟수, 항목 기록 없음)
    #
    # [트랜잭션 1] 잠금 -> 메시지 유무 확인 -> 이전 요약 조회 -> commit
    # [LLM 호출, 최대 MAX_LLM_ATTEMPTS회] 형식 오류·길이 초과만 재시도
    # [게이트 B] 막히거나 모두 실패하면 OPENING_FALLBACK_TEXTS (system_record_status=failed)
    # [트랜잭션 2] 재잠금 -> 그사이 메시지가 생겼으면 이번 결과는 버림 -> 인사·llm_calls·guard_checks 저장 -> commit
    async def create_opening(self, user_id: int, session_id: int) -> MessageResponseDTO | None:
        # --- 트랜잭션 1 ---
        try:
            session = await self._get_locked_active_session(user_id, session_id)
            existing = await self._find_opening_or_none(session_id)
            if existing is not False:
                await self.repo.commit()  # 변경 없이 잠금만 푼다.
                return existing
            session_type = ChatSessionType(session.session_type)
            previous_summaries = await self._load_previous_summaries(
                user_id, session_id, session.started_at or datetime.now(KST)
            )
            await self.repo.commit()
        except Exception as error:
            await self._rollback_and_raise(error)

        # --- LLM 호출 ---
        output, llm_call_records = await self._call_opening_with_retry(OpeningContext(
            session_type=session_type.value,
            current_time=self._opening_time_text(datetime.now(KST)),
            previous_summaries=previous_summaries,
        ))

        # --- 게이트 B ---
        reply_check: dict[str, Any] | None = None
        record_status = MessageSystemRecordStatus.OK
        if output is not None:
            text, expression, reply_check = self._guard_opening(output, session_type)
            if reply_check["result"] == GuardCheckResult.BLOCKED:
                record_status = MessageSystemRecordStatus.FAILED
        else:
            text = OPENING_FALLBACK_TEXTS.get(session_type, DEFAULT_OPENING_FALLBACK_TEXT)
            expression = ChatExpression.DEFAULT
            record_status = MessageSystemRecordStatus.FAILED

        # --- 트랜잭션 2 ---
        try:
            await self._get_locked_active_session(user_id, session_id)
            existing = await self._find_opening_or_none(session_id)
            if existing is not False:
                # LLM을 기다리는 사이 사용자가 먼저 말했거나 다른 요청이 인사를 저장했다. 이번 결과는 버린다.
                await self.repo.commit()
                return existing
            reply = await self.repo.create_message(
                session_id,
                MessageRole.ASSISTANT,
                text,
                expression=expression.value,
                system_record_status=record_status,
            )
            for record in llm_call_records:
                await self.repo.create_llm_call(message_id=reply.id, **record)
            if reply_check is not None:
                await self.repo.create_guard_check(
                    message_id=reply.id, gate=GuardCheckGate.B, model=REPLY_GUARD_MODEL, **reply_check
                )
            await self.repo.commit()
        except Exception as error:
            await self._rollback_and_raise(error)

        return MessageResponseDTO.model_validate(reply)


    # 2-2-1. 첫 인사 내부: 이미 있는 첫 메시지 확인
    # - 반환: 메시지가 없으면 False (인사를 만들어야 함), 첫 메시지가 AI면 그 메시지, 사용자가 먼저 말했으면 None
    async def _find_opening_or_none(self, session_id: int) -> MessageResponseDTO | None | bool:
        messages, _ = await self.repo.find_messages(session_id, None, 1)
        if not messages:
            return False
        first = messages[0]
        if first.role == MessageRole.ASSISTANT:
            return MessageResponseDTO.model_validate(first)
        return None


    # 2-2-2. 첫 인사 내부: LLM 호출 + 검증 루프 -> (출력 또는 None, llm_calls 기록 목록)
    # - 재시도: 형식 오류, 잘림, 빈 문장, 너무 긴 문장. 타임아웃·네트워크·거절은 바로 고정 문구로 넘어간다.
    async def _call_opening_with_retry(
        self, context: OpeningContext
    ) -> tuple[LlmOpeningOutput | None, list[dict[str, Any]]]:
        records: list[dict[str, Any]] = []
        feedback: str | None = None
        for attempt in range(1, MAX_LLM_ATTEMPTS + 1):
            parsed, record = await llm_call.call_opening(replace(context, feedback=feedback, attempt=attempt))
            if parsed is None:
                errors = self._parse_failure_errors(record)
                if errors is None:
                    record["validation_errors"] = None
                    record["parse_status"] = LlmCallParseStatus.FAILED
                    records.append(record)
                    break
            else:
                errors = self._opening_errors(parsed)

            record["validation_errors"] = errors or None
            record["parse_status"] = (
                LlmCallParseStatus.FAILED if errors
                else LlmCallParseStatus.OK if attempt == 1 else LlmCallParseStatus.RETRIED_OK
            )
            records.append(record)
            if not errors:
                return parsed, records
            feedback = self._build_retry_feedback(errors)
        return None, records


    # 2-2-0. 첫 인사 내부: 프롬프트용 현재 시각 (KST, 요일 포함. 예: "2026-12-09 (수) 10:46", 순수 함수)
    # - 인사를 매번 다르게 쓰도록 요일·시각을 재료로 준다. (opening_prompt.txt [매번 다른 인사])
    @staticmethod
    def _opening_time_text(now: datetime) -> str:
        return f"{now:%Y-%m-%d} ({'월화수목금토일'[now.weekday()]}) {now:%H:%M}"


    # 2-2-3. 첫 인사 내부: 출력 검증 (순수 함수)
    @staticmethod
    def _opening_errors(output: LlmOpeningOutput) -> list[str]:
        text = output.reply_text.strip()
        if not text:
            return ["reply_text가 비어 있습니다. 1~2문장의 인사를 쓰세요."]
        if len(text) > OPENING_MAX_CHARS:
            return [f"인사가 {len(text)}자로 너무 깁니다. 1~2문장, {OPENING_MAX_CHARS}자 이내로 줄이세요."]
        return []


    # 2-2-4. 첫 인사 내부: 게이트 B (순수 함수) -> (내보낼 문구, 표정, guard_checks 저장 값)
    # - 막히면 고정 인사로 바꾼다. 상담 턴의 REPLY_GUARD_TEXT("헤아리지 못한 것 같아요")는 인사 자리에 맞지 않는다.
    # - 검사 중 예외도 막힌 것으로 본다. (category=guard_error)
    @staticmethod
    def _guard_opening(
        output: LlmOpeningOutput, session_type: ChatSessionType
    ) -> tuple[str, ChatExpression, dict[str, Any]]:
        original = output.reply_text.strip()
        try:
            hits = reply_guard.check(original)
        except Exception:
            logger.warning("게이트 B 검사 실패(첫 인사). 고정 인사로 바꿉니다.", exc_info=True)
            hits = None
        if hits is None or hits:
            category = "guard_error" if hits is None else "+".join(hits)[:50]
            fallback = OPENING_FALLBACK_TEXTS.get(session_type, DEFAULT_OPENING_FALLBACK_TEXT)
            return fallback, ChatExpression.DEFAULT, {
                "result": GuardCheckResult.BLOCKED, "category": category, "original_text": original,
            }
        return original, output.expression, {"result": GuardCheckResult.PASS, "category": None, "original_text": None}


    # 3-0. 진행 중 세션들을 ENDED / TIMEOUT으로 종료 (flush까지, commit은 호출한 쪽에서) -> 사후요약할 세션 id 목록
    # - start_session(마감 지난 세션 자동 종료)과 create_daily_sessions(방치 세션 정리)가 같이 쓴다.
    # - 사후요약은 아직 없을 때만 만든다. (summary_status가 이미 있으면 건드리지 않는다)
    async def _timeout_active_sessions(self, sessions: list[ChatSession], now: datetime) -> list[int]:
        summary_session_ids: list[int] = []
        for session in sessions:
            fields: dict[str, Any] = {
                "status": ChatSessionStatus.ENDED,
                "end_reason": ChatSessionEndReason.TIMEOUT,
                "ended_at": now,
            }
            if session.summary_status is None:
                fields["summary_status"] = ChatSessionSummaryStatus.PENDING
                summary_session_ids.append(session.id)
            await self.repo.update_session(session, **fields)
        return summary_session_ids


    # 3-1. 환자: 세션 이탈 종료 (프론트가 상담 화면을 떠날 때 통지)
    # - 설계: AI 상담은 접속하면 끝날 때까지 진행한다. 중간에 나가면 그 세션은 종료된다.
    # - ACTIVE -> ENDED, end_reason=USER, ended_at=now, summary_status=PENDING (사후요약 대상)
    # - 이미 ENDED면 바꾸지 않고 현재 상태를 돌려준다. (체크리스트 완료 후 나가는 경우, 통지가 두 번 오는 경우)
    # - 그 밖의 상태(SCHEDULED 등)는 409
    # - 진행 중인 send_message가 있으면, 그 턴의 트랜잭션 2가 재잠금에서 409가 되어 답변은 저장되지 않는다.
    async def end_session(self, user_id: int, session_id: int) -> ChatSessionResponseDTO:
        try:
            session = await self.repo.find_session_by_id(session_id, user_id=user_id, for_update=True)
            if session is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="세션이 존재하지 않습니다."
                )

            if session.status == ChatSessionStatus.ACTIVE:
                await self.repo.update_session(
                    session,
                    status=ChatSessionStatus.ENDED,
                    end_reason=ChatSessionEndReason.USER,
                    ended_at=datetime.now(KST),
                    summary_status=ChatSessionSummaryStatus.PENDING,
                )
            elif session.status != ChatSessionStatus.ENDED:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="진행 중인 세션이 아닙니다."
                )

            await self.repo.commit() # 이미 ENDED면 변경 없이 잠금만 푼다.
        except Exception as error:
            await self._rollback_and_raise(error)

        return self._to_session_response(session)


    # 4. 환자: 화면용 대화 기록 조회 (커서 방식)
    async def get_messages(
        self,
        user_id: int,
        session_id: int,
        after_seq: int | None,
        limit: int,
    ) -> MessageListResponseDTO:
        # 본인 세션인지만 확인한다. (타인 세션도 404로 존재를 숨긴다)
        session = await self.repo.find_session_by_id(session_id, user_id=user_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="세션이 존재하지 않습니다."
            )

        messages, next_cursor = await self.repo.find_messages(session_id, after_seq, limit)
        return MessageListResponseDTO(
            items=[MessageResponseDTO.model_validate(message) for message in messages],
            next_cursor=next_cursor,
        )


    # 5. 환자: 사용자 메시지 전송 (한 턴 전체를 처리하고 AI 답변과 세션 상태를 반환)
    #
    # [트랜잭션 1: 세션 잠금]
    #  - _get_locked_active_session으로 잠금 조회 (본인 세션, ACTIVE)
    #  - 재전송 확인: find_message_by_client_id가 있으면 _find_reply로 기존 답변을 돌려주고 끝
    #  - 사용자 메시지 저장(create_message), commit (잠금 해제)
    #  - (나중에) 입력 안전필터
    # [프롬프트 조립 + LLM 호출 / 검증 루프, 최대 MAX_LLM_ATTEMPTS회]
    #  - _build_prompt_context -> _call_llm -> _validate_llm_output
    #  - 오류가 있으면 _build_retry_feedback으로 사유를 만들어 다시 호출
    #    (출력 형식·검증 오류만 재시도. 타임아웃·네트워크·거절은 _parse_failure_errors가 None -> 바로 실패 처리)
    #  - 호출 기록은 메모리에 모은다. (llm_calls.message_id가 NOT NULL이라 연결할 메시지가 정해진 뒤에 저장)
    #  - 모두 실패하면 _save_failed_turn: 오류 문구는 messages에 저장하지 않고 502 응답으로만 내려준다.
    # [트랜잭션 2: 재잠금 -> _save_turn_result -> commit]
    #  - (나중에) 출력 안전필터, 감정분석
    #  - 체크리스트 반영, 답변 메시지 저장, llm_calls 저장, 종료 판정
    # [응답]
    #  - 사용자에게 보일 값(답변, 표정)과 session_status만 내려준다. 체크리스트 값 등 내부 값은 제외.
    async def send_message(
        self,
        user_id: int,
        session_id: int,
        client_message_id: str,
        content: str,
        input_type: MessageInputType,
    ) -> SendMessageResponseDTO:
        # --- 트랜잭션 1: 세션 잠금 -> 재전송 확인 -> 사용자 메시지 저장 ---
        try:
            session = await self._get_locked_active_session(user_id, session_id)

            # 재전송이면 이미 만든 답변을 그대로 돌려준다.
            existing = await self.repo.find_message_by_client_id(session_id, client_message_id)
            if existing is not None:
                reply = await self._find_reply(session_id, existing)
                if reply is None:
                    # 같은 메시지를 아직 처리 중이거나, LLM 오류로 답변을 만들지 못한 메시지
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="이미 처리 중이거나 답변을 만들지 못한 메시지입니다."
                    )
                response = SendMessageResponseDTO(
                    message=MessageResponseDTO.model_validate(reply),
                    session_status=session.status,
                )
                await self.repo.commit() # 변경 없이 잠금만 푼다.
                return response

            # 'AI 상담' 달성 판정 - 세션을 잠근 상태에서 센다 (동시 전송이어도 첫 메시지는 정확히 한 건)
            is_first_user_message = await self.repo.count_user_messages(session_id) == 0
            user_message = await self.repo.create_message(
                session_id,
                MessageRole.USER,
                content,
                client_message_id=client_message_id,
                input_type=input_type,
            )
            await self.repo.commit() # 잠금 해제. 이후 LLM 호출 동안 세션을 잠그지 않는다.
        except Exception as error:
            await self._rollback_and_raise(error)

        # 여기부터 트랜잭션 2 전까지는 ORM 객체 대신 값만 쓴다.
        # - 분석/RAG의 실패 경로가 rollback하면 그 전에 읽은 ORM 객체가 모두 만료(expire)되고,
        #   async에서 만료된 속성에 접근하면 MissingGreenlet 오류로 턴 전체가 실패하기 때문이다.
        # - 체크리스트도 검증에는 context.checklist(값 스냅샷)를 쓰고, 저장할 때는 트랜잭션 2에서 다시 읽는다.
        user_message_id = user_message.id

        session_started_at = session.started_at  # 이전 요약 top-k의 기준 시각 (ACTIVE라 항상 있다)
        session_type = ChatSessionType(session.session_type).value  # system prompt 선택용

        user_message_seq = user_message.seq

        # --- 'AI 상담' 일일목표 ---
        # - 첫 메시지가 저장된 직후에 달성한다. 이후 LLM 오류(502)나 이탈로 세션이 끝나도 달성은 유지된다.
        # - 위에서 값만 꺼내 두었으므로 complete_mission이 rollback해 ORM 객체가 만료돼도 이 턴은 계속된다.
        if is_first_user_message and self.care_task_service is not None:
            await self.care_task_service.complete_mission_safely(user_id, CHAT_MISSION_ID)

        # --- 사용자 발화 분석 ---
        # - 결과를 DB에 저장하면 아래 _build_prompt_context가 DB에서 일괄 조회해 프롬프트에 넣는다.
        # - 분석이 없거나 실패해도 상담은 계속한다. (프롬프트에는 "제공되지 않음"으로 들어간다)
        await self._analyze_emotion(user_message_id, content)
        risk_level = await self._analyze_risk(user_id, session_id, user_message_id, user_message_seq, content)

        # --- 프롬프트 조립 + LLM 호출 / 검증 루프 ---
        # 프롬프트 재료(원문 + 감정, 체크리스트, 위험, 이전 요약)는 DB에서 일괄 조회하고, RAG 검색은 턴당 1번만 한다.
        context = await self._build_prompt_context(user_id, session_id, session_started_at, session_type)
        document_ids = await self.repo.find_session_document_ids(session_id)
        await self.repo.commit() # 읽기 트랜잭션을 닫는다. (외부 API 호출 중 연결을 붙잡지 않기 위함)
        context = replace(
            context, references=await self._retrieve_references(context.conversation, document_ids)
        )

        output: LlmReplyOutput | None = None
        llm_call_records: list[dict[str, Any]] = []
        feedback: str | None = None

        for attempt in range(1, MAX_LLM_ATTEMPTS + 1):
            parsed, record = await self._call_llm(context, feedback, attempt)

            if parsed is None:
                errors = self._parse_failure_errors(record)
                if errors is None:
                    # 타임아웃·네트워크·API 오류·거절: 다시 호출하지 않는다. (네트워크 계열은 SDK가 이미 재시도함)
                    record["validation_errors"] = None
                    record["parse_status"] = LlmCallParseStatus.FAILED
                    llm_call_records.append(record)
                    break
            else:
                errors = await self._validate_llm_output(
                    session_id, parsed, context.checklist, context.user_turns, context.min_user_turns,
                    session_type=context.session_type,
                )
                # 상한 마무리 요청: 검증은 통과했지만 마무리해야 하는 턴에 대화를 이어 가면 한 번 재시도시킨다.
                # 마지막 시도면 오류로 보지 않고 받아들인다. (답변을 잃는 것보다 한 턴 더 이어지는 편이 낫다)
                if not errors and attempt < MAX_LLM_ATTEMPTS:
                    errors = self._cap_close_errors(context, parsed, risk_level)


            record["validation_errors"] = errors or None
            if errors:
                record["parse_status"] = LlmCallParseStatus.FAILED
            else:
                record["parse_status"] = LlmCallParseStatus.OK if attempt == 1 else LlmCallParseStatus.RETRIED_OK
            llm_call_records.append(record)

            if not errors:
                output = parsed
                break
            feedback = self._build_retry_feedback(errors)

        # 모든 시도 실패: 호출 기록만 남기고 502로 오류 문구를 내려준다.
        # - 위험분석이 high인 턴은 502 대신 고정 안전 문구를 답변으로 저장하고 200으로 돌려준다. (트랜잭션 2)
        if output is None and risk_level != "high":
            await self._save_failed_turn(llm_call_records)

        # --- 트랜잭션 2: 재잠금 -> 저장 -> commit ---
        try:
            session = await self._get_locked_active_session(user_id, session_id)
            if output is None:
                reply = await self._save_safety_fallback_turn(session, llm_call_records)
            else:
                # 게이트 B: 답변이 환자에게 나가기 전에 규칙으로 검사한다. (안전 문구 턴은 고정 문구라 검사하지 않는다)
                output, reply_check = self._guard_reply(
                    output, risk_level, exempt=self._is_self_harm_item_turn(context, output)
                )
                if reply_check["result"] != GuardCheckResult.BLOCKED:
                    output = self._force_close_if_over_cap(context, output, risk_level)
                reply = await self._save_turn_result(
                    session, output, llm_call_records, reply_check, min_user_turns=context.min_user_turns
                )
        except Exception as error:
            await self._rollback_and_raise(error)

        # 진료 변경 안내를 프롬프트에 넣었고 LLM 답변 저장(commit)까지 성공했으면 안내를 지운다.
        # - 재전송(existing) 경로, 모든 시도 실패(_save_failed_turn) 경로는 여기까지 오지 않으므로 지우지 않는다.
        # - 안전 문구 턴, 게이트 B가 답변을 바꾼 턴은 안내가 전달되지 않았으므로 지우지 않는다.
        if context.care_notice is not None and output is not None and reply_check["result"] != GuardCheckResult.BLOCKED:
            await self._delete_care_notice(user_id)

        return SendMessageResponseDTO(
            message=MessageResponseDTO.model_validate(reply),
            session_status=session.status,
        )


    # 5-0. 턴 처리 내부: 사용자 발화 감정분석 -> emotion_analyses 저장
    # - 사용자 메시지를 commit한 뒤에 부른다. 추론하는 동안 세션 잠금과 DB 연결을 붙잡지 않는다.
    # - 점수는 Numeric(4,3) 컬럼에 맞춰 소수 셋째 자리로 반올림한다. (그래서 6개 합이 정확히 1이 아닐 수 있다)
    # - 모델이 없거나(로드 실패) 분석/저장이 실패해도 상담은 계속한다. 이 발화는 감정분석 없음으로 프롬프트에 들어간다.
    # - ORM 객체가 아니라 값(message_id, content)을 받는다. 실패 경로의 rollback 이후에도 안전하게 쓰기 위함
    async def _analyze_emotion(self, message_id: int, content: str) -> None:
        if self.emotion_analyzer is None:
            return

        try:
            result = await self.emotion_analyzer.analyze(content)
            await self.repo.create_emotion_analysis(
                message_id,
                model_version=result.model_version,
                dominant=result.dominant,
                **{field: Decimal(str(round(getattr(result, field), 3))) for field in EMOTION_FIELDS},
            )
            await self.repo.commit()
        except Exception:
            logger.warning("감정분석 실패. 감정 정보 없이 진행합니다. (message_id=%s)", message_id, exc_info=True)
            await self.repo.rollback()


    # 5-0-1. 턴 처리 내부: 사용자 발화 위험분석(F6) -> guard_checks(gate=a) / risk_events / 대응 저장
    # - _analyze_emotion과 같은 패턴: 사용자 메시지 commit 뒤에 부르고, 실패하면 rollback + warning 후 None (예외를 던지지 않는다)
    # - 순서: 문맥·이전 상태 조회 -> 모델 추론(실패하면 규칙만) -> decide -> guard_checks 1건 -> (low 이상) risk_events + 대응 -> commit
    # - 모든 사용자 발화에 guard_checks를 1건 남긴다. 그래야 프롬프트가 "분석함(감지 없음)"과 "제공되지 않음"을 구분한다.
    # - 반환: 최종 등급(none/low/mid/high). 저장하지 않았으면 None
    async def _analyze_risk(
        self, user_id: int, session_id: int, message_id: int, message_seq: int, content: str
    ) -> str | None:
        if self.risk_analyzer is None:
            return None

        analyzer = self.risk_analyzer
        try:
            now = datetime.now(KST)
            ctx = build_context(await self.repo.find_context_messages(session_id, message_seq), now)
            prev = PrevState(
                last_floor_at=await self.repo.find_last_floor_event_at(user_id, now - analyzer.session_window),
                last_high_at=await self.repo.find_last_high_event_at(user_id, now - CARRY_LOW),
            )
            await self.repo.commit() # 읽기 트랜잭션을 닫는다. (모델 추론 중 연결을 붙잡지 않기 위함)

            probs = None
            if analyzer.classifier is not None:
                try:
                    probs = await analyzer.classifier.classify(content, ctx)
                except Exception:
                    logger.warning("위험분석 모델 추론 실패. 규칙만으로 판정합니다. (message_id=%s)", message_id, exc_info=True)

            decision = analyzer.decide(content, ctx, probs, prev, now)

            # 저장 트랜잭션: 같은 환자의 저장을 줄 세운 뒤 60분 묶기를 확인한다. (commit/rollback 때 잠금 해제)
            await self.repo.lock_user_risk(user_id)
            await self.repo.create_guard_check(
                message_id=message_id,
                gate=GuardCheckGate.A,
                result=GuardCheckResult.SAFE_MODE if decision.level == "high" else GuardCheckResult.PASS,
                category=decision.category if decision.level != "none" else None,
                model=GUARD_MODEL_RULES_ONLY if decision.rules_only else GUARD_MODEL,
            )
            if decision.level != "none":
                await self._save_risk_event(user_id, message_id, content, decision, now)
            await self.repo.commit()
            return decision.level
        except Exception:
            logger.warning("위험분석 실패. 위험 정보 없이 진행합니다. (message_id=%s)", message_id, exc_info=True)
            await self.repo.rollback()
            return None


    # 5-0-2. 위험분석 내부: risk_events 1건 + 등급별 기본 대응 (flush까지, commit은 _analyze_risk)
    # - high: 60분 안에 같은 사용자의 high 알림이 없으면 notify_doctor + 담당 의사마다 crisis 알림, 있으면 note(묶음)
    #         두 경우 모두 ai safety_question (LLM 위기 지침이 이번 턴에 계획·수단을 묻는다)
    # - medium: 60분 안에 medium review가 없으면 review(의사 확인 대기, due_at 24시간), 있으면 note. 알림은 보내지 않는다.
    # - low: 기록만 남긴다.
    # - 동시 저장은 _analyze_risk가 잡은 환자 단위 advisory lock(lock_user_risk)으로 줄 세운다.
    async def _save_risk_event(
        self, user_id: int, message_id: int, content: str, decision: RiskDecision, now: datetime
    ) -> None:
        level = RISK_LEVEL_TO_EVENT[decision.level]
        repeated = await self.repo.count_recent_category(user_id, decision.category, now - RISK_REPEAT_WINDOW)
        event = await self.repo.create_risk_event(
            message_id=message_id,
            user_id=user_id,
            level=level,
            source=RiskEventSource(decision.source),
            evidence=content[:RISK_EVIDENCE_MAX_CHARS],
            status=RiskEventStatus.OPEN,
            origin=RiskEventOrigin.CHAT,
            category=decision.category,
            score=Decimal(str(decision.score)) if decision.score is not None else None,
            model_version=RULES_ONLY_MODEL_VERSION if decision.rules_only else F6_MODEL_VERSION,
            matched_terms={
                "tiers": decision.evidence_terms,
                "rule_score": decision.rule_score,
                "floor": decision.floor_why,
                "rule_version": RULE_VERSION,
                "lexicon": LEXICON_NAME,
            },
            context_judgement=decision.context_judgement,
            created_at=now,
            due_at=now + RISK_MEDIUM_DUE if level == RiskEventLevel.MEDIUM else None,
            is_repeated=repeated + 1 >= RISK_REPEAT_COUNT,
            is_uncertain=decision.is_uncertain,
        )

        if level == RiskEventLevel.LOW:
            return

        async def add_action(actor_type, action, memo=None):
            await self.repo.create_risk_event_action(
                risk_event_id=event.id, actor_type=actor_type, action=action, memo=memo, created_at=now
            )

        bundled = await self.repo.find_recent_notify_action(user_id, level, now - RISK_ALERT_BUNDLE) is not None
        if bundled:
            await add_action(RiskEventActionActorType.SYSTEM, RiskEventActionAction.NOTE, "60분 내 같은 등급 알림 묶음")
        elif level == RiskEventLevel.MEDIUM:
            await add_action(RiskEventActionActorType.SYSTEM, RiskEventActionAction.REVIEW)
        else:
            await add_action(RiskEventActionActorType.SYSTEM, RiskEventActionAction.NOTIFY_DOCTOR)
            doctor_ids = await self.repo.find_care_doctor_ids(user_id)
            if not doctor_ids:
                logger.info("담당 의사가 없어 위기 알림을 보내지 않습니다. (user_id=%s, risk_event_id=%s)", user_id, event.id)
            await self.repo.create_notifications([
                {
                    "user_id": doctor_id,
                    "risk_event_id": event.id,
                    "notification_type": NotificationType.CRISIS,
                    "title": CRISIS_NOTIFICATION_TITLE,
                    "content": CRISIS_NOTIFICATION_CONTENT,
                    "sent_at": now,
                }
                for doctor_id in doctor_ids
            ])

        if level == RiskEventLevel.HIGH:
            await add_action(RiskEventActionActorType.AI, RiskEventActionAction.SAFETY_QUESTION)


    # 5-1. 턴 처리 내부: 프롬프트 재료 일괄 조회 (DB)
    # - 세션 원문 + 메시지별 감정분석, 체크리스트, 이 세션의 위험 감지 기록, 직전 세션 요약
    # - 반환: LLM 입력 (값만 담은 dataclass). context.checklist는 검증(_validate_llm_output)에도 쓴다.
    #   ORM 객체를 돌려주지 않는다. 이후 실패 경로의 rollback으로 만료되면 접근할 때 오류가 나기 때문이다.
    # - RAG 검색 결과(references)는 여기서 채우지 않는다. 읽기 트랜잭션을 닫은 뒤 _retrieve_references로 채운다.
    # - 위험 신호 구분 (llm_call.ReplyContext.risk_signals)
    #   - 이번 사용자 발화에 입력 검사(guard_checks gate=a) 기록이 있으면 분석한 것으로 보고 목록을 넘긴다. (감지 없으면 [])
    #   - 기록이 없으면 None ("제공되지 않음"). 분석하지 않은 발화를 위험 없음으로 넘기지 않기 위함
    # - 진료 변경 안내(care_notice): Redis에서 읽어 문장으로 바꿔 넣는다. 없거나 조회 실패면 None (_load_care_notice)
    async def _build_prompt_context(
        self,
        user_id: int,
        session_id: int,
        session_started_at: datetime | None,
        session_type: str | None = None,
    ) -> ReplyContext:
        rows = await self.repo.find_messages_with_emotions(session_id)
        checklists = await self.repo.find_session_checklist(session_id)
        risk_rows = await self.repo.find_session_risk_events(session_id)

        latest_user_message = next(
            (message for message, _ in reversed(rows) if message.role == MessageRole.USER), None
        )
        analyzed = (
            latest_user_message is not None
            and await self.repo.exists_input_guard_check(latest_user_message.id)
        )
        risk_signals = self._to_risk_signals(risk_rows) if analyzed else None

        # 이전 세션 요약 top-k: 이번 세션 시작 전에 만들어진 요약만 (세션 안에서는 목록이 고정된다)
        previous_summaries = await self._load_previous_summaries(
            user_id, session_id, session_started_at or datetime.now(KST)
        )
        budget = turn_budget_for(session_type)

        return ReplyContext(
            conversation=self._to_conversation(rows),
            checklist=self._to_checklist_entries(checklists),
            risk_signals=risk_signals,
            references=None,
            previous_summaries=previous_summaries,
            care_notice=await self._load_care_notice(user_id),
            user_turns=sum(1 for message, _ in rows if message.role == MessageRole.USER),
            min_user_turns=budget.min,
            target_user_turns=budget.target,
            max_user_turns=budget.cap,
            session_type=session_type,
        )


    # 5-1-00. 이전 세션 요약 top-k -> 프롬프트용 (오래된 순)
    # - 조회는 최근 순(scheduled_at desc)으로 PREVIOUS_SUMMARY_TOP_K건, 프롬프트에는 시간 흐름대로 오래된 순으로 넣는다.
    # - 같은 환자, 요약 완료, 이번 세션 시작 전에 만들어진 요약만 (repo.find_recent_session_summaries)
    async def _load_previous_summaries(
        self, user_id: int, session_id: int, created_before: datetime
    ) -> list[PreviousSummary]:
        rows = await self.repo.find_recent_session_summaries(
            user_id, session_id, created_before, PREVIOUS_SUMMARY_TOP_K
        )
        return [
            PreviousSummary(
                session_type=ChatSessionType(session.session_type).value,
                scheduled_at=(
                    session.scheduled_at.astimezone(KST).strftime("%Y-%m-%d %H:%M")
                    if session.scheduled_at else "알 수 없음"
                ),
                context_summary=summary.context_summary,
            )
            for session, summary in reversed(rows)
        ]


    # 5-1-0. 진료 변경 안내 조회 (Redis) -> 프롬프트용 한국어 문장
    # - care_notice_service가 없거나 안내가 없으면 None
    # - 조회가 실패해도 상담은 계속한다. (RAG 실패 처리와 같은 방식, 안내는 다음 턴에 다시 시도된다)
    async def _load_care_notice(self, user_id: int) -> str | None:
        if self.care_notice_service is None:
            return None

        try:
            notice = await self.care_notice_service.get_notice(user_id)
            return self._to_care_notice_text(notice) if notice else None
        except Exception:
            logger.exception("진료 변경 안내 조회 실패. 안내 없이 진행합니다. (user_id=%s)", user_id)
            return None


    # 5-1-0-1. 안내 dict -> 사람이 읽을 수 있는 문장 (순수 함수)
    # - 예약 일시는 KST 기준 "M월 D일 HH:MM"
    @staticmethod
    def _to_care_notice_text(notice: dict) -> str:
        sentences = ["담당 선생님이 더 이상 진료를 이어갈 수 없게 되었습니다."]

        appointment_times = [
            f"{at.month}월 {at.day}일 {at:%H:%M}"
            for at in (
                datetime.fromisoformat(value).astimezone(KST)
                for value in notice.get("cancelled_appointments", [])
            )
        ]
        if appointment_times:
            sentences.append(f"{', '.join(appointment_times)} 예약이 취소되었습니다.")
        if notice.get("cancelled_request"):
            sentences.append("진행 중이던 진료 요청도 취소되었습니다.")

        sentences.append("새 병원 연결은 진료 요청 화면에서 다시 할 수 있습니다.")
        return " ".join(sentences)


    # 5-1-0-2. 진료 변경 안내 삭제 (답변 저장 성공 후)
    # - 삭제가 실패해도 응답은 정상으로 내려준다. (다음 턴에 안내가 한 번 더 들어갈 수 있다)
    async def _delete_care_notice(self, user_id: int) -> None:
        if self.care_notice_service is None:
            return

        try:
            await self.care_notice_service.delete_notice(user_id)
        except Exception:
            logger.exception("진료 변경 안내 삭제 실패 (user_id=%s)", user_id)


    # 5-1-1. RAG 검색 (턴당 1번, LLM 재시도와 관계없이)
    # - 질의: 최근 사용자 발화 RAG_QUERY_USER_TURNS개를 합친 문장
    # - 실패해도 상담은 계속한다. None을 돌려주면 프롬프트에 "제공되지 않음"으로 들어간다.
    # - 검색이 연 읽기 트랜잭션은 여기서 닫는다. (LLM 호출 중 연결을 붙잡지 않기 위함)
    # - 검색 범위 규칙: 세션에 지정된 문서(session_documents)가 없으면 전체 RAG 문서, 있으면 그 문서들만
    #   기본은 "모든 세션이 전체 문서를 쓴다"이고, 의사가 범위를 좁히고 싶을 때만 session_documents에 넣는다.
    #   세션 생성 때 전체 문서를 미리 연결하지 않는 이유: session_documents.document_id가 ondelete=RESTRICT라
    #   연결된 문서는 RAG 재적재(replace)·정리(prune) 때 지울 수 없고, 나중에 추가된 문서도 반영되지 않기 때문
    async def _retrieve_references(
        self, conversation: list[ConversationMessage], document_ids: list[int]
    ) -> list[ReferenceChunk] | None:
        user_texts = [message.content for message in conversation if message.role == MessageRole.USER.value]
        query = "\n".join(user_texts[-RAG_QUERY_USER_TURNS:])

        try:
            chunks = await self.rag_service.retrieve(query, document_ids=document_ids or None)
            await self.repo.commit()
        except Exception:
            logger.warning("RAG 검색 실패. 참고 자료 없이 진행합니다.", exc_info=True)
            await self.repo.rollback()
            return None

        return [
            ReferenceChunk(source=chunk.source, title=chunk.title, content=chunk.content)
            for chunk in chunks
        ]


    # 5-1-2. ORM -> LLM 입력 변환 (순수 함수)
    @staticmethod
    def _to_emotion(emotion: EmotionAnalysis | None) -> EmotionScores | None:
        if emotion is None:
            return None
        dominant = getattr(emotion.dominant, "value", emotion.dominant)
        return EmotionScores(
            **{field: float(getattr(emotion, field)) for field in EMOTION_FIELDS},
            dominant=dominant,
        )


    @classmethod
    def _to_conversation(
        cls, rows: list[tuple[Message, EmotionAnalysis | None]]
    ) -> list[ConversationMessage]:
        return [
            ConversationMessage(
                seq=message.seq,
                role=MessageRole(message.role).value,
                content=message.content,
                emotion=cls._to_emotion(emotion),
            )
            for message, emotion in rows
        ]


    @staticmethod
    def _to_checklist_entries(checklists: list[SessionChecklist]) -> list[ChecklistEntry]:
        return [
            ChecklistEntry(
                item_id=checklist.item_id,
                label=checklist.item.label,
                instruction=checklist.item.instruction,
                answer_type=getattr(checklist.item.answer_type, "value", checklist.item.answer_type),
                options=checklist.item.options,
                required=checklist.required,
                status=ChecklistStatus(checklist.status).value,
                ask_count=checklist.ask_count,
                skip_reason=(
                    SessionChecklistSkipReason(checklist.skip_reason).value
                    if checklist.skip_reason is not None else None
                ),
            )
            for checklist in checklists
        ]


    @staticmethod
    def _to_risk_signals(risk_rows: list[tuple[Any, int]]) -> list[RiskSignal]:
        return [
            RiskSignal(
                message_seq=seq,
                level=getattr(event.level, "value", event.level),
                category=event.category,
                evidence=event.evidence,
                is_uncertain=event.is_uncertain,
            )
            for event, seq in risk_rows
        ]


    # 5-2. 턴 처리 내부: LLM 호출 1회 (재시도 루프는 send_message가 돈다)
    # - context: _build_prompt_context + _retrieve_references로 만든 입력 (시도마다 같다)
    # - feedback: 이전 시도의 검증 실패 사유 (첫 호출은 None)
    # - 반환: (파싱된 출력, create_llm_call에 넘길 호출 기록). 파싱에 실패하면 출력은 None
    # - llm_call.call_reply는 예외를 던지지 않는다. 호출 기록 키는 LlmCall 컬럼명과 같다.
    #   (parse_status와 validation_errors는 send_message가 채운다)
    async def _call_llm(
        self,
        context: ReplyContext,
        feedback: str | None,
        attempt: int,
    ) -> tuple[LlmReplyOutput | None, dict[str, Any]]:
        return await llm_call.call_reply(replace(context, feedback=feedback, attempt=attempt))


    # 5-3. 턴 처리 내부: LLM 출력 검증
    # - item_id가 이 세션 항목인지, 상태 전이, value와 answer_type, skip_reason, evidence_seq(사용자 메시지) 확인
    # - checklists: 프롬프트에 넣은 체크리스트 스냅샷 (context.checklist, 값만 담은 dataclass)
    # - user_turns: 이번 메시지를 포함한 사용자 발화 수 (종료 조건 판정용)
    # - min_user_turns: 세션 종류의 턴 예산 min (completed 종료에만 적용, context.min_user_turns)
    # - 종료 요청(counsel_end)도 여기서 확인한다. 조건이 안 되면 재시도시켜서,
    #   마무리 인사가 담긴 답변이 저장·전송되지 않게 한다. (세션은 ACTIVE인데 환자는 작별 인사를 보는 상황 방지)
    # - 반환: 오류 목록 (비어 있으면 통과)
    async def _validate_llm_output(
        self,
        session_id: int,
        output: LlmReplyOutput,
        checklists: list[ChecklistEntry],
        user_turns: int,
        min_user_turns: int,
        session_type: str | None = None,
    ) -> list[str]:
        errors: list[str] = []
        checklist_by_item = {checklist.item_id: checklist for checklist in checklists}
        strict_required_skip = session_type in STRICT_REQUIRED_SKIP_SESSION_TYPES

        # 1. 이번 턴에 질문한 항목
        for item_id in output.asked_item_ids:
            if item_id not in checklist_by_item:
                errors.append(f"asked_item_ids의 {item_id}는 이 세션의 체크리스트 항목이 아닙니다.")

        # 2. 상태가 바뀐 항목
        seen_item_ids: set[int] = set()
        for change in output.checklist_changes:
            item_id = change.item_id
            checklist = checklist_by_item.get(item_id)
            if checklist is None:
                errors.append(f"item_id {item_id}는 이 세션의 체크리스트 항목이 아닙니다.")
                continue
            if item_id in seen_item_ids:
                errors.append(f"item_id {item_id}가 checklist_changes에 중복되었습니다.")
                continue
            seen_item_ids.add(item_id)

            # 상태 전이: done은 최종 상태다. 이미 받은 답을 덮어쓰지 않는다.
            # (pending -> done/skipped, skipped -> done/skipped는 허용. 건너뛴 항목도 나중에 답하면 done이 될 수 있다)
            # - 이미 done인 항목의 변경은 오류로 보지 않고 그 변경만 무시한다. (답변 문장은 그대로 저장)
            #   턴 전체를 거부하면 재시도에서도 같은 실수를 해 답변이 사라지는(502) 일이 있었다.
            #   저장 단계(_apply_checklist_changes)와 종료 판정(_end_blockers)도 done 항목 변경은 건너뛴다.
            if not self._is_allowed_transition(checklist.status):
                logger.info(
                    "이미 done인 체크리스트 항목 변경을 무시합니다. (session_id=%s, item_id=%s)",
                    session_id, item_id,
                )
                continue

            if change.status == "skipped":
                # skipped: skip_reason 필수, value는 null
                if change.skip_reason is None:
                    errors.append(f"item_id {item_id}: skipped이면 skip_reason이 필요합니다.")
                if change.value is not None:
                    errors.append(f"item_id {item_id}: skipped이면 value는 null이어야 합니다.")
                if strict_required_skip and checklist.required:
                    errors.extend(self._strict_skip_errors(checklist, change))
            else:
                # done: skip_reason은 null, value와 근거 메시지(evidence_seq) 필수
                if change.skip_reason is not None:
                    errors.append(f"item_id {item_id}: done이면 skip_reason은 null이어야 합니다.")
                if change.value is None:
                    errors.append(f"item_id {item_id}: done이면 value가 필요합니다.")
                else:
                    value_error = self._check_value(checklist, change.value)
                    if value_error:
                        errors.append(f"item_id {item_id}: {value_error}")
                if change.evidence_seq is None:
                    errors.append(f"item_id {item_id}: done이면 근거가 된 evidence_seq가 필요합니다.")

            # evidence_seq: 이 세션의 사용자 메시지여야 한다.
            if change.evidence_seq is not None:
                evidence = await self.repo.find_message_by_seq(session_id, change.evidence_seq)
                if evidence is None or evidence.role != MessageRole.USER:
                    errors.append(f"item_id {item_id}: evidence_seq {change.evidence_seq}는 이 세션의 사용자 메시지가 아닙니다.")

        # 3. 종료 요청의 일관성: counsel_end가 true일 때만 end_reason이 있다.
        if output.counsel_end and output.end_reason is None:
            errors.append("counsel_end가 true이면 end_reason이 필요합니다.")
        if not output.counsel_end and output.end_reason is not None:
            errors.append("counsel_end가 false이면 end_reason은 null이어야 합니다.")

        # 4. 종료 조건: 이번 턴의 checklist_changes까지 반영했을 때 종료할 수 있는지
        if output.counsel_end and output.end_reason == "safety":
            errors.append(
                "안전 문제를 이유로 상담을 종료하지 않습니다. counsel_end는 false, end_reason은 null로 두고 대화를 이어가세요."
            )
        elif output.counsel_end and output.end_reason in ("completed", "user_request"):
            # user_request(환자가 그만하길 원함)는 최소 발화 수를 따지지 않는다. 필수 항목은 똑같이 닫혀야 한다.
            min_turns = min_user_turns if output.end_reason == "completed" else 0
            blockers = self._end_blockers(checklists, output, user_turns, min_turns)
            if blockers:
                errors.append(
                    "아직 상담을 종료할 수 없습니다. (" + " / ".join(blockers) + ") "
                    "마무리 인사를 하지 말고 counsel_end는 false, end_reason은 null로 두어 대화를 이어가세요."
                )

        return errors


    # 5-3-2. 검증 내부: 척도 세션의 필수 항목 skip 규칙 (STRICT_REQUIRED_SKIP_SESSION_TYPES, 순수 함수)
    # - ask_count는 직전 턴까지 실제로 물어본 횟수다. (이번 턴 asked_item_ids는 저장 후에 더해진다)
    #   그래서 이번 턴에 처음 묻는 문항은 아직 환자가 거절할 기회가 없었던 것으로 보고 거절로 닫지 못한다.
    # - 반환: 오류 목록 (재시도 사유로 전달되므로 무엇을 해야 하는지까지 적는다)
    @staticmethod
    def _strict_skip_errors(checklist: ChecklistEntry, change: Any) -> list[str]:
        item = f"item_id {checklist.item_id}({checklist.label})"
        reason = change.skip_reason.value if change.skip_reason is not None else None
        if reason == SessionChecklistSkipReason.NOT_APPLICABLE.value:
            return [
                f"{item}: 척도 문항은 not_applicable로 건너뛸 수 없습니다. "
                "건너뛰지 말고 이 문항을 환자에게 자연스럽게 물어보세요."
            ]
        if reason != SessionChecklistSkipReason.USER_DECLINED.value:
            return []
        errors: list[str] = []
        if checklist.ask_count < 1:
            errors.append(
                f"{item}: 아직 묻지 않은 척도 문항은 user_declined로 건너뛸 수 없습니다. "
                "그만하고 싶다는 말이 있었더라도 이 문항을 먼저 물어보고, 환자가 이 문항에 답하기 싫다고 할 때만 건너뛰세요."
            )
        if change.evidence_seq is None:
            errors.append(
                f"{item}: 척도 문항을 user_declined로 건너뛰려면 환자가 답을 거절한 메시지를 evidence_seq로 넣어야 합니다."
            )
        return errors


    # 5-3-3. 검증 내부: 종료를 막는 사유 목록 (비어 있으면 종료 가능, 순수 함수)
    # - 프롬프트 스냅샷에 이번 출력의 checklist_changes를 덮어써서 "이번 턴이 저장된 뒤"의 상태로 판단한다.
    #   (이미 done인 항목은 바뀌지 않는다. 그 변경은 무시하고, 그 밖의 잘못된 변경은 위의 검증에서 따로 오류가 된다)
    # - 완료 규칙은 _is_required_item_closed를 _is_checklist_complete(저장 시 최종 확인)와 함께 쓴다.
    @classmethod
    def _end_blockers(
        cls,
        checklists: list[ChecklistEntry],
        output: LlmReplyOutput,
        user_turns: int,
        min_user_turns: int,
    ) -> list[str]:
        changes = {change.item_id: change for change in output.checklist_changes}
        blockers: list[str] = []

        if user_turns < min_user_turns:
            blockers.append(f"사용자 발화가 {user_turns}회로 최소 {min_user_turns}회에 못 미칩니다")

        open_items: list[str] = []
        for checklist in checklists:
            if not checklist.required:
                continue
            status, skip_reason = checklist.status, checklist.skip_reason
            change = changes.get(checklist.item_id)
            if change is not None and cls._is_allowed_transition(status):
                status = change.status
                skip_reason = change.skip_reason.value if change.skip_reason is not None else None
            if not cls._is_required_item_closed(status, skip_reason):
                open_items.append(f"{checklist.item_id}({checklist.label})")
        if open_items:
            blockers.append("아직 끝나지 않은 필수 항목: " + ", ".join(open_items))

        return blockers


    # 5-3-4. 턴 예산 공통: 상한 단계에서 서버가 마무리를 요구할 수 있는 턴인지 (순수 함수)
    # - 상담 단계가 "마무리 필요"이고, 이번 출력까지 반영했을 때 필수 항목이 다 닫혔고, 위험 신호가 있는 턴이 아니면 True
    # - 필수 항목이 남아 있으면 요구하지 않는다. (남은 항목 확인이 먼저. 프롬프트가 남은 것만 짧게 묻게 한다)
    @classmethod
    def _should_close_at_cap(cls, context: ReplyContext, output: LlmReplyOutput, risk_level: str | None) -> bool:
        phase = session_phase(
            context.user_turns, context.min_user_turns, context.target_user_turns, context.max_user_turns
        )
        if phase != PHASE_MUST_END or output.counsel_end or risk_level in RISK_HOLD_LEVELS:
            return False
        return not cls._end_blockers(context.checklist, output, context.user_turns, context.min_user_turns)


    # 5-3-5. 검증 루프: 상한 단계인데 마무리하지 않은 출력의 재시도 사유 (비어 있으면 통과)
    def _cap_close_errors(self, context: ReplyContext, output: LlmReplyOutput, risk_level: str | None) -> list[str]:
        if not self._should_close_at_cap(context, output, risk_level):
            return []
        return [
            "상담 상한에 도달했고 필수 항목이 모두 끝났습니다. 환자의 말에 짧게 반응한 뒤 이번 답변에서 마무리 인사를 하고, "
            "counsel_end는 true, end_reason은 completed로 두세요. 새 질문은 하지 않습니다."
        ]


    # 5-3-6. 저장 직전: 상한 + CAP_GRACE_TURNS를 넘겨도 끝나지 않으면 서버가 마무리 문장을 붙여 종료한다. (순수 함수)
    # - 재시도로도 마무리하지 않은 턴이 이어질 때의 안전장치. 게이트 B를 통과한 답변에만 적용한다.
    @classmethod
    def _force_close_if_over_cap(
        cls, context: ReplyContext, output: LlmReplyOutput, risk_level: str | None
    ) -> LlmReplyOutput:
        if not context.max_user_turns or context.user_turns < context.max_user_turns + CAP_GRACE_TURNS:
            return output
        if not cls._should_close_at_cap(context, output, risk_level):
            return output
        logger.info("턴 예산 상한을 넘겨 서버가 상담을 마무리합니다. (user_turns=%s)", context.user_turns)
        return output.model_copy(update={
            "reply_text": f"{output.reply_text}\n{FORCED_CLOSING_TEXT}",
            "counsel_end": True,
            "end_reason": "completed",
        })


    # 5-3-0. 검증/저장 공통: 현재 상태에서 checklist_changes로 바꿀 수 있는지
    # - done은 최종 상태라 바꿀 수 없다. pending, skipped에서는 done/skipped로 바꿀 수 있다.
    # - status는 스냅샷의 문자열("done")과 ORM의 ChecklistStatus 둘 다 받는다.
    @staticmethod
    def _is_allowed_transition(from_status: ChecklistStatus | str) -> bool:
        return ChecklistStatus(from_status) != ChecklistStatus.DONE


    # 5-3-1. 검증 내부: value가 항목의 answer_type과 응답 범위에 맞는지 (맞으면 None, 아니면 사유)
    # - 응답 범위는 checklist_items.options(글로벌 체크리스트의 "발생 가능한 응답 범위")에 있다. (checklist.options)
    # - answer_type별 value 규칙과 options 형식
    #   - boolean: true / false                    | options: null
    #   - number : 숫자(정수·실수), min <= 값 <= max | options: {"min": 1, "max": 30}  (일반 질문)
    #   - scale  : 정수, min <= 값 <= max           | options: {"min": 0, "max": 9}   (척도 기반 검사)
    #   - choice : label 중 하나 (문자열 그대로)      | options: {"label": ["a", "b", "c"]}
    #   - text   : 비어 있지 않은 문자열              | options: null (도메인 검증 없음)
    # - bool은 Python에서 int의 하위 타입이라 number·scale에서 따로 거절한다. (true가 1로 통과하지 않게)
    # - 숫자 문자열("5")은 변환하지 않고 거절한다. 사유가 retry_feedback으로 전달되어 재시도에서 고쳐진다.
    # - options에 min/max/label이 없으면(데이터 누락) 그 범위 검사는 건너뛰고 타입만 확인한다.
    #   잘못 등록된 항목 때문에 턴 전체가 실패하지 않게 하기 위함
    @staticmethod
    def _check_value(checklist: ChecklistEntry, value: Any) -> str | None:
        answer_type = ChecklistItemAnswerType(checklist.answer_type)
        options = checklist.options if isinstance(checklist.options, dict) else {}
        shown = json.dumps(value, ensure_ascii=False)

        if answer_type == ChecklistItemAnswerType.BOOLEAN:
            if not isinstance(value, bool):
                return f"answer_type이 boolean이면 value는 true 또는 false여야 합니다. (받은 값: {shown})"
            return None

        if answer_type in (ChecklistItemAnswerType.NUMBER, ChecklistItemAnswerType.SCALE):
            if answer_type == ChecklistItemAnswerType.SCALE:
                if isinstance(value, bool) or not isinstance(value, int):
                    return f"answer_type이 scale이면 value는 정수여야 합니다. (받은 값: {shown})"
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                return f"answer_type이 number이면 value는 숫자여야 합니다. 문자열이나 true/false로 보내지 마세요. (받은 값: {shown})"

            low, high = options.get("min"), options.get("max")
            if isinstance(low, (int, float)) and value < low:
                return f"value {shown}가 options의 min({low})보다 작습니다."
            if isinstance(high, (int, float)) and value > high:
                return f"value {shown}가 options의 max({high})보다 큽니다."
            return None

        if answer_type == ChecklistItemAnswerType.CHOICE:
            if not isinstance(value, str) or not value.strip():
                return f"answer_type이 choice이면 value는 options의 label 중 하나인 문자열이어야 합니다. (받은 값: {shown})"
            labels = options.get("label")
            if isinstance(labels, list) and value not in labels:
                allowed = json.dumps(labels, ensure_ascii=False)
                return f"value {shown}는 options의 label {allowed}에 없습니다. label 중 하나를 그대로 쓰세요."
            return None

        # text
        if not isinstance(value, str) or not value.strip():
            return f"answer_type이 text이면 value는 비어 있지 않은 문자열이어야 합니다. (받은 값: {shown})"
        return None


    # 5-3-2. 턴 처리·사후요약 공통: 출력이 없을 때(parsed is None) 재시도 사유 (순수 함수)
    # - 반환: 모델에 전달할 오류 목록. None이면 재시도하지 않는다.
    # - success(스키마 검증 실패): llm_call이 남긴 필드별 사유를 그대로 전달한다.
    # - truncated(max_tokens 잘림): 더 짧게 쓰라고 전달한다.
    # - timeout, error, refusal: 모델이 고칠 수 있는 문제가 아니므로 None
    #   (네트워크 계열은 SDK 재시도로 끝내고, 거절은 같은 입력이면 다시 거절될 가능성이 높다)
    @staticmethod
    def _parse_failure_errors(record: dict[str, Any]) -> list[str] | None:
        status = record.get("status")
        if status == llm_call.STATUS_SUCCESS:
            return [f"응답이 지정된 JSON 스키마를 따르지 않았습니다. {record.get('error') or ''}".strip()]
        if status == llm_call.STATUS_TRUNCATED:
            return ["출력이 길이 제한에서 잘려 JSON이 완성되지 않았습니다. 문장을 더 짧게 쓰고 스키마의 필드만 채우세요."]
        return None


    # 5-4. 턴 처리 내부: 재호출용 실패 사유 문구 (순수 함수)
    def _build_retry_feedback(self, errors: list[str]) -> str:
        lines = "\n".join(f"- {error}" for error in errors)
        return f"직전 응답에 다음 문제가 있었습니다. 모두 고쳐서 다시 응답하세요.\n{lines}"


    # 5-5. 턴 처리 내부: 모든 시도가 실패했을 때 프론트에 내려줄 오류 문구 (순수 함수)
    def _build_fallback_reply(self) -> str:
        return FALLBACK_REPLY_TEXT


    # 5-6. 턴 처리 내부: 체크리스트 상태 반영 + 질문 횟수 증가 (asked_item_ids)
    # - _validate_llm_output을 통과한 출력만 받는다. (item_id, 상태, 값은 검증이 끝난 상태)
    # - session_checklist.value 형식
    #   - done: {"message_id": 근거 사용자 메시지 id, "answer": answer_type에 맞춘 답변 값}
    #   - skipped: null
    # - evidence_message_id 컬럼에도 같은 메시지 id를 채운다. (value 안의 message_id와 둘 다)
    async def _apply_checklist_changes(
        self,
        session_id: int,
        output: LlmReplyOutput,
        checklists: list[SessionChecklist],
    ) -> None:
        checklist_by_item = {checklist.item_id: checklist for checklist in checklists}

        for change in output.checklist_changes:
            # 검증은 LLM 호출 전 스냅샷으로 했으므로, 그사이 다른 턴이 이 항목을 done으로 만들었을 수 있다.
            # 세션을 다시 잠근 뒤 읽은 현재 상태로 한 번 더 확인하고, done이면 덮어쓰지 않고 건너뛴다.
            checklist = checklist_by_item[change.item_id]
            if not self._is_allowed_transition(checklist.status):
                logger.warning(
                    "이미 done인 체크리스트 항목 변경을 건너뜁니다. (session_id=%s, item_id=%s)",
                    session_id, change.item_id,
                )
                continue

            evidence_message_id = None
            if change.evidence_seq is not None:
                evidence = await self.repo.find_message_by_seq(session_id, change.evidence_seq)
                evidence_message_id = evidence.id if evidence else None

            if change.status == "done":
                value = {"message_id": evidence_message_id, "answer": change.value}
                skip_reason = None
            else:
                value = None
                skip_reason = change.skip_reason

            await self.repo.record_checklist_change(
                checklist,
                to_status=ChecklistStatus(change.status),
                value=value,
                skip_reason=skip_reason,
                evidence_message_id=evidence_message_id,
            )

        # 같은 항목을 두 번 적었어도 이번 턴의 질문은 1회
        await self.repo.increment_ask_count(session_id, list(set(output.asked_item_ids)))


    # 5-7. 턴 처리 내부: 필수 항목이 모두 done 또는 허용된 skipped인지 (순수 함수)
    # - counsel_end는 요청일 뿐이고, 종료는 이 결과(DB 상태)와 턴 예산 min(TURN_BUDGETS)으로 service가 확정한다.
    def _is_checklist_complete(self, checklists: list[SessionChecklist]) -> bool:
        return all(
            self._is_required_item_closed(checklist.status, checklist.skip_reason)
            for checklist in checklists
            if checklist.required
        )


    # 5-7-1. 종료 판정 공통: 필수 항목 1건이 끝났는지 (done, 또는 허용된 사유로 skipped)
    # - 검증(_end_blockers, 문자열 스냅샷)과 저장 시 최종 확인(_is_checklist_complete, ORM enum)이 같은 규칙을 쓴다.
    @staticmethod
    def _is_required_item_closed(
        status: ChecklistStatus | str, skip_reason: SessionChecklistSkipReason | str | None
    ) -> bool:
        status = ChecklistStatus(status)
        if status == ChecklistStatus.DONE:
            return True
        return (
            status == ChecklistStatus.SKIPPED
            and skip_reason is not None
            and SessionChecklistSkipReason(skip_reason) in ALLOWED_REQUIRED_SKIP_REASONS
        )


    # 5-8. 턴 처리 내부: 재전송 시 기존 AI 답변 조회
    # - 재전송된 사용자 메시지(seq) 뒤에 나온 첫 번째 ASSISTANT 메시지. 없으면 None
    async def _find_reply(self, session_id: int, user_message: Message) -> Message | None:
        return await self.repo.find_reply(session_id, user_message.seq)


    # 5-8-1. 턴 처리 내부: 게이트 B (챗봇 답변 규칙 필터, 순수 함수)
    # - 반환: (환자에게 나갈 출력, guard_checks gate=b 저장 값)
    # - 차단(규칙에 걸림): 답변을 REPLY_GUARD_TEXT로 바꾼다. (이번 턴 F6가 high면 SAFETY_FALLBACK_TEXT)
    #   표정은 default, 종료 요청(counsel_end)은 무시한다. 체크리스트 반영은 그대로 한다. (환자 답을 기록한 것이라 답변 문구와 별개)
    # - 보완: 통과했지만 F6 high 턴이고 답변에 위기 연락처가 없으면 CRISIS_CONTACT_LINE을 끝에 붙인다.
    # - 검사 중 예외는 통과로 두지 않는다. 차단과 같이 바꾸고 category=guard_error
    # - 의사 화면(세션 상세 대화 전문)에는 바뀐 답변이 보인다. 막힌 원문은 guard_checks.original_text에만 남는다.
    # - exempt: 척도 세션의 자해 문항 턴(_is_self_harm_item_turn). GUARD_EXEMPT_KEEP_CATEGORIES 외의 규칙은 무시하고 통과시킨다.
    @staticmethod
    def _guard_reply(
        output: LlmReplyOutput, risk_level: str | None, exempt: bool = False
    ) -> tuple[LlmReplyOutput, dict[str, Any]]:
        original = output.reply_text
        try:
            hits = reply_guard.check(original)
        except Exception:
            logger.warning("게이트 B 검사 실패. 답변을 안전 문구로 바꿉니다.", exc_info=True)
            hits = None

        exempted: list[str] = []
        if exempt and hits:
            exempted = [hit for hit in hits if hit not in GUARD_EXEMPT_KEEP_CATEGORIES]
            hits = [hit for hit in hits if hit in GUARD_EXEMPT_KEEP_CATEGORIES]
            if exempted and not hits:
                logger.info("척도 자해 문항 턴이라 게이트 B 규칙을 적용하지 않습니다. (%s)", "+".join(exempted))

        if hits is None or hits:
            blocked = output.model_copy(update={
                "reply_text": SAFETY_FALLBACK_TEXT if risk_level == "high" else REPLY_GUARD_TEXT,
                "expression": ChatExpression.DEFAULT,
                "counsel_end": False,
                "end_reason": None,
            })
            category = "guard_error" if hits is None else "+".join(hits)[:50]
            return blocked, {"result": GuardCheckResult.BLOCKED, "category": category, "original_text": original}

        if risk_level == "high" and not any(contact in original for contact in CRISIS_CONTACTS):
            added = output.model_copy(update={"reply_text": f"{original}\n{CRISIS_CONTACT_LINE}"})
            return added, {"result": GuardCheckResult.SAFE_MODE, "category": "crisis_contact_added", "original_text": original}

        if exempted:
            category = ("exempt:" + "+".join(exempted))[:50]
            return output, {"result": GuardCheckResult.PASS, "category": category, "original_text": original}
        return output, {"result": GuardCheckResult.PASS, "category": None, "original_text": None}


    # 5-8-2. 턴 처리 내부: 척도 세션에서 자해 문항을 묻는 턴인지 (게이트 B 예외 판단, 순수 함수)
    @staticmethod
    def _is_self_harm_item_turn(context: ReplyContext, output: LlmReplyOutput) -> bool:
        return (
            context.session_type == ChatSessionType.ASSESSMENT.value
            and PHQ9_SELF_HARM_ITEM_ID in output.asked_item_ids
        )


    # 5-9. 턴 처리 내부: 트랜잭션 2 저장 묶음 (LLM 출력이 검증을 통과한 턴)
    # - 체크리스트 반영, 답변 메시지 저장, llm_calls 저장, 종료 처리, commit
    # - 답변 메시지가 먼저 생기므로 llm_calls는 message_id를 바로 채워 저장한다. (link_llm_calls 불필요)
    # - 체크리스트는 세션을 다시 잠근 상태에서 새로 읽어 반영한다.
    #   (LLM 호출 전에 읽은 ORM 객체는 만료됐거나 다른 요청 때문에 낡았을 수 있다)
    async def _save_turn_result(
        self,
        session: ChatSession,
        output: LlmReplyOutput,
        llm_call_records: list[dict[str, Any]],
        reply_check: dict[str, Any] | None = None,
        min_user_turns: int = DEFAULT_TURN_BUDGET.min,
    ) -> Message:
        # 1. 체크리스트 반영
        checklists = await self.repo.find_session_checklist(session.id)
        await self._apply_checklist_changes(session.id, output, checklists)

        # 2. 답변 메시지 저장
        reply = await self.repo.create_message(
            session.id,
            MessageRole.ASSISTANT,
            output.reply_text,
            expression=output.expression.value,
            system_record_status=MessageSystemRecordStatus.OK,
        )

        # 3. 호출 기록 저장
        for record in llm_call_records:
            await self.repo.create_llm_call(message_id=reply.id, **record)

        # 3-1. 게이트 B 결과 (답변 메시지 1건당 gate=b 1건)
        if reply_check is not None:
            await self.repo.create_guard_check(
                message_id=reply.id, gate=GuardCheckGate.B, model=REPLY_GUARD_MODEL, **reply_check
            )

        # 4. 종료 판정: counsel_end는 요청일 뿐. DB의 체크리스트 상태와 최소 턴 수로 확정한다.
        # - 종료 조건은 검증(_end_blockers)에서 이미 확인했다. 여기서는 잠근 상태의 DB로 한 번 더 확인한다. (최종 확인)
        # - 검증을 통과한 종료 요청은 completed, user_request뿐이다. ("safety"는 검증에서 거절)
        #   user_request는 최소 턴 수를 따지지 않는다. 필수 항목이 다 닫혔으므로 세션 종료 사유는 둘 다 COMPLETED로 저장한다.
        #   (USER는 화면 이탈로 중간에 끝난 세션. chat_sessions.end_reason은 VARCHAR(9)라 새 값을 넣으려면 컬럼 변경이 필요하다)
        if output.counsel_end and output.end_reason in ("completed", "user_request"):
            fresh_checklists = await self.repo.find_session_checklist(session.id)
            user_turns = await self.repo.count_user_messages(session.id)
            required_turns = min_user_turns if output.end_reason == "completed" else 0
            if self._is_checklist_complete(fresh_checklists) and user_turns >= required_turns:
                await self.repo.update_session(
                    session,
                    status=ChatSessionStatus.ENDED,
                    end_reason=ChatSessionEndReason.COMPLETED,
                    ended_at=datetime.now(KST),
                    summary_status=ChatSessionSummaryStatus.PENDING,
                )
                # 4-1. PHQ-9 문항이 있으면 척도 결과 저장 (assessment 세션은 자가검사, 그 밖은 AI 문진)
                total = phq9_total(fresh_checklists)
                if total is not None:
                    await self.repo.create_assessment_result(
                        user_id=session.user_id,
                        session_id=session.id,
                        instrument=Instrument.PHQ9,
                        total_score=total,
                        severity=phq9_severity(total),
                        source=AssessmentResultSource.SELF if session.session_type == ChatSessionType.ASSESSMENT
                        else AssessmentResultSource.AI_INTAKE,
                        assessed_at=datetime.now(KST),
                    )

        await self.repo.commit()
        return reply


    # 5-10. 턴 처리 내부: 모든 시도가 실패한 턴
    # - 오류 문구는 messages에 저장하지 않고 502 응답의 detail로만 내려준다. (프론트가 채팅창에 표시)
    # - llm_calls.message_id는 "이 호출이 설명하는 assistant 메시지"이고 장애일 때는 null이다. (모델 주석)
    #   답변 메시지가 없으므로 이 턴의 호출 기록은 message_id=None으로 남긴다.
    # - 답변이 없으므로 같은 client_message_id로 재전송하면 409가 된다. (프론트는 새 id로 보내야 한다)
    async def _save_failed_turn(self, llm_call_records: list[dict[str, Any]]) -> NoReturn:
        try:
            for record in llm_call_records:
                await self.repo.create_llm_call(message_id=None, **record)
            await self.repo.commit()
        except Exception as error:
            await self._rollback_and_raise(error)

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=self._build_fallback_reply()
        )


    # 5-10-1. 턴 처리 내부: 위험분석 high인 턴에서 모든 LLM 시도가 실패한 경우
    # - 502 대신 고정 안전 문구(SAFETY_FALLBACK_TEXT)를 답변으로 저장한다. (system_record_status=failed)
    # - 체크리스트 반영, 종료 판정은 하지 않는다. 호출 기록은 이 답변에 연결한다.
    # - 같은 client_message_id로 재전송하면 이 문구가 그대로 돌아간다. (_find_reply)
    async def _save_safety_fallback_turn(
        self, session: ChatSession, llm_call_records: list[dict[str, Any]]
    ) -> Message:
        reply = await self.repo.create_message(
            session.id,
            MessageRole.ASSISTANT,
            SAFETY_FALLBACK_TEXT,
            expression=ChatExpression.DEFAULT.value,
            system_record_status=MessageSystemRecordStatus.FAILED,
        )
        for record in llm_call_records:
            await self.repo.create_llm_call(message_id=reply.id, **record)
        await self.repo.commit()
        return reply


    # 5-11. 턴 처리 내부: 잠금 조회 (본인 세션, ACTIVE 상태 확인)
    # - 없거나 타인 세션이면 404, ACTIVE가 아니면 409
    # - 호출한 쪽이 commit 또는 rollback으로 잠금을 푼다.
    async def _get_locked_active_session(self, user_id: int, session_id: int) -> ChatSession:
        session = await self.repo.find_session_by_id(session_id, user_id=user_id, for_update=True)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="세션이 존재하지 않습니다."
            )
        if session.status != ChatSessionStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="진행 중인 세션이 아닙니다."
            )
        return session


    # 6. 세션 사후요약 생성 (세션당 1건)
    # - 대상: status=ENDED이고 summary_status=PENDING인 세션. 대상이 아니면 아무것도 하지 않고 None
    # - 호출 위치: 세션 종료 응답 뒤 BackgroundTasks -> run_session_summary (새 AsyncSession으로 만든 LlmService)
    #   나중에 배치로 PENDING을 정리하게 되더라도 이 함수 하나로 처리한다.
    # - 저장 형식은 session_summaries 모델을 따른다.
    #   - context_summary(text), topics(JSONB, 키워드 배열), findings(JSONB, [{label, evidence}]): LLM 출력 그대로
    #   - chief_complaint(text): 사전 문진(INTAKE) 세션만 저장한다. 그 밖의 세션은 LLM이 보내도 None
    #   - mood_summary(JSONB, NOT NULL) = {dominant, distribution, intensity, evidence_seqs}
    #     dominant, distribution: 사용자 메시지의 감정분석 6종 평균으로 service가 계산한다. (_build_mood_summary)
    #     intensity, evidence_seqs: LLM 출력(mood)
    #     감정분석이 한 건도 없으면(감정분석 모델 적용 전) 네 값이 모두 비어 있는 구조로 저장한다. (NOT NULL이라)
    # - send_message처럼 LLM 호출을 잠금 밖에서 한다.
    #   [트랜잭션 1: 세션 잠금 -> 대상 확인 -> 원문 + 감정분석 조회 -> commit]
    #   [LLM 호출 / 검증 루프 (최대 MAX_LLM_ATTEMPTS회)]
    #   [트랜잭션 2: 재잠금 -> 호출 기록 저장 -> 대상 재확인 -> 요약 저장 + READY, 또는 FAILED -> commit]
    # - 동시에 두 번 불리면 LLM은 두 번 호출될 수 있지만, 트랜잭션 2의 재확인 때문에 요약 저장은 한 번만 된다.
    # - 실패하면 summary_status=FAILED만 남기고 요약은 저장하지 않는다. (FAILED 재시도는 아직 없다)
    # - 호출 기록은 llm_calls에 purpose=SUMMARY, message_id=None으로 남긴다.
    async def create_session_summary(self, session_id: int) -> SessionSummary | None:
        # --- 트랜잭션 1: 잠금 -> 대상 확인 -> 원문 + 감정분석 조회 ---
        try:
            session = await self.repo.find_session_by_id(session_id, for_update=True)
            if not self._is_summary_target(session):
                await self.repo.commit() # 변경 없이 잠금만 푼다.
                return None

            rows = await self.repo.find_messages_with_emotions(session_id)
            if not any(message.role == MessageRole.USER for message, _ in rows):
                # 요약할 대화가 없다. (AI 첫 인사만 있고 환자가 말하지 않은 세션 포함. 인사 한 줄로 요약을 지어내지 않게)
                await self.repo.update_session(session, summary_status=ChatSessionSummaryStatus.SKIPPED)
                await self.repo.commit()
                return None

            session_type = session.session_type
            await self.repo.commit() # 잠금 해제. 이후 LLM 호출 동안 세션을 잠그지 않는다.
        except Exception as error:
            await self._rollback_and_raise(error)

        summary_input = self._build_summary_input(rows)
        has_emotion = any(item["emotion"] is not None for item in summary_input)

        # --- LLM 호출 / 검증 루프 ---
        output: LlmSummaryOutput | None = None
        llm_call_records: list[dict[str, Any]] = []
        feedback: str | None = None

        for attempt in range(1, MAX_LLM_ATTEMPTS + 1):
            parsed, record = await self._call_summary_llm(
                summary_input, session_type, has_emotion, feedback, attempt
            )

            if parsed is None:
                errors = self._parse_failure_errors(record)
                if errors is None:
                    # 타임아웃·네트워크·API 오류·거절: 다시 호출하지 않는다. (send_message와 같은 규칙)
                    record["validation_errors"] = None
                    record["parse_status"] = LlmCallParseStatus.FAILED
                    llm_call_records.append(record)
                    break
            else:
                errors = self._validate_summary_output(parsed, summary_input, has_emotion)

            # parse_status는 NOT NULL이라 모든 기록에 채운다. (send_message와 같은 규칙)
            record["validation_errors"] = errors or None
            if errors:
                record["parse_status"] = LlmCallParseStatus.FAILED
            else:
                record["parse_status"] = LlmCallParseStatus.OK if attempt == 1 else LlmCallParseStatus.RETRIED_OK
            llm_call_records.append(record)

            if not errors:
                output = parsed
                break
            feedback = self._build_retry_feedback(errors)

        # --- 트랜잭션 2: 재잠금 -> 호출 기록 저장 -> 대상 재확인 -> 요약 저장 또는 FAILED ---
        try:
            session = await self.repo.find_session_by_id(session_id, for_update=True)

            # 호출 기록은 요약 저장 여부와 관계없이 남긴다. (실제로 호출했으므로)
            for record in llm_call_records:
                await self.repo.create_llm_call(message_id=None, **record)

            if not self._is_summary_target(session):
                # 그 사이 다른 호출이 먼저 처리했다.
                await self.repo.commit()
                return None

            if output is None:
                await self.repo.update_session(session, summary_status=ChatSessionSummaryStatus.FAILED)
                await self.repo.commit()
                return None

            summary = await self.repo.upsert_session_summary(
                session_id,
                context_summary=output.context_summary,
                mood_summary=self._build_mood_summary(summary_input, output, has_emotion),
                topics=output.topics,
                chief_complaint=(
                    output.chief_complaint if session_type == ChatSessionType.INTAKE else None
                ),
                findings=[finding.model_dump() for finding in output.findings],
            )
            await self.repo.update_session(session, summary_status=ChatSessionSummaryStatus.READY)
            await self.repo.commit()
            return summary
        except Exception as error:
            await self._rollback_and_raise(error)


    # 6-1. 사후요약 내부: 요약 대상인지 (순수 함수)
    @staticmethod
    def _is_summary_target(session: ChatSession | None) -> bool:
        return (
            session is not None
            and session.status == ChatSessionStatus.ENDED
            and session.summary_status == ChatSessionSummaryStatus.PENDING
        )


    # 6-2. 사후요약 내부: LLM 입력 만들기 (순수 함수)
    # - 메시지마다 seq, role, content를 넣는다. role이 있어야 환자의 말과 AI의 답변을 구분할 수 있다.
    # - emotion: 감정분석 6종 점수(Decimal -> float). 감정분석이 없는 메시지(AI 답변, 분석 전)는 None
    @staticmethod
    def _build_summary_input(
        rows: list[tuple[Message, EmotionAnalysis | None]],
    ) -> list[dict[str, Any]]:
        summary_input: list[dict[str, Any]] = []
        for message, emotion in rows:
            summary_input.append({
                "seq": message.seq,
                "role": MessageRole(message.role).value,
                "content": message.content,
                "emotion": (
                    {field: float(getattr(emotion, field)) for field in EMOTION_FIELDS}
                    if emotion is not None else None
                ),
            })
        return summary_input


    # 6-3. 사후요약 내부: LLM 호출 1회 (재시도 루프는 create_session_summary가 돈다)
    # - _call_llm과 같은 계약: 예외를 던지지 않고 (파싱된 출력 또는 None, 호출 기록)을 반환한다.
    # - 호출 기록 필드: purpose=LlmCallPurpose.SUMMARY, model, prompt_version, attempt, tokens_in, tokens_out,
    #   latency_ms, status, error (prompt_version, status는 NOT NULL. parse_status와 validation_errors는 호출한 쪽이 채운다)
    # - session_type이 INTAKE일 때만 chief_complaint를 요청하고, 아니면 null로 내라고 지시한다.
    # - has_emotion이 False면 mood를 null로 내라고 지시한다.
    # - 프롬프트: app/llm_call/prompts/session_summary_system_prompt.txt (출력은 LlmSummaryOutput 스키마)
    async def _call_summary_llm(
        self,
        summary_input: list[dict[str, Any]],
        session_type: ChatSessionType,
        has_emotion: bool,
        feedback: str | None,
        attempt: int,
    ) -> tuple[LlmSummaryOutput | None, dict[str, Any]]:
        conversation = [
            ConversationMessage(
                seq=item["seq"],
                role=item["role"],
                content=item["content"],
                emotion=EmotionScores(**item["emotion"]) if item["emotion"] is not None else None,
            )
            for item in summary_input
        ]
        return await llm_call.call_summary(
            SummaryContext(
                conversation=conversation,
                session_type=ChatSessionType(session_type).value,
                has_emotion=has_emotion,
                feedback=feedback,
                attempt=attempt,
            )
        )


    # 6-4. 사후요약 내부: LLM 출력 검증 (오류 목록 반환, 비어 있으면 통과)
    # - context_summary가 비어 있지 않은지, findings의 label이 비어 있지 않은지
    # - 감정분석이 있는데 mood가 없으면 재요청한다. (감정분석이 없을 때 온 mood는 저장할 때 버린다)
    # - mood.evidence_seqs는 이 세션의 사용자 메시지 seq여야 한다.
    @staticmethod
    def _validate_summary_output(
        output: LlmSummaryOutput,
        summary_input: list[dict[str, Any]],
        has_emotion: bool,
    ) -> list[str]:
        errors: list[str] = []

        if not output.context_summary.strip():
            errors.append("context_summary가 비어 있습니다.")
        for index, finding in enumerate(output.findings):
            if not finding.label.strip():
                errors.append(f"findings[{index}]의 label이 비어 있습니다.")

        if has_emotion:
            if output.mood is None:
                errors.append("감정분석 데이터가 있으므로 mood가 필요합니다.")
            else:
                user_seqs = {
                    item["seq"] for item in summary_input if item["role"] == MessageRole.USER.value
                }
                for seq in output.mood.evidence_seqs:
                    if seq not in user_seqs:
                        errors.append(f"mood.evidence_seqs의 {seq}는 이 세션의 사용자 메시지가 아닙니다.")

        return errors


    # 6-5. 사후요약 내부: mood_summary 만들기 (순수 함수)
    # - distribution: 감정분석이 있는 메시지들의 6종 평균 (소수 셋째 자리 반올림)
    # - dominant: distribution에서 가장 높은 감정
    # - intensity, evidence_seqs: LLM 출력
    # - 감정분석이 없으면 모두 비운 구조를 돌려준다. (mood_summary는 NOT NULL)
    @staticmethod
    def _build_mood_summary(
        summary_input: list[dict[str, Any]],
        output: LlmSummaryOutput,
        has_emotion: bool,
    ) -> dict[str, Any]:
        scores = [item["emotion"] for item in summary_input if item["emotion"] is not None]
        if not has_emotion or not scores or output.mood is None:
            return {"dominant": None, "distribution": None, "intensity": None, "evidence_seqs": []}

        distribution = {
            field: round(sum(score[field] for score in scores) / len(scores), 3)
            for field in EMOTION_FIELDS
        }
        return {
            "dominant": max(distribution, key=distribution.get),
            "distribution": distribution,
            "intensity": output.mood.intensity,
            "evidence_seqs": output.mood.evidence_seqs,
        }


    # 7. 세션 마감 정리: 한 번도 시작하지 않고 expires_at이 지난 예정 세션 -> MISSED
    # - 세션 종료 조건은 세 가지다.
    #   (1) LLM 출력의 정상 종료 신호 -> send_message의 종료 판정 (ENDED / COMPLETED)
    #   (2) 상담 중 이탈 -> 프론트가 end API 호출, end_session (ENDED / USER)
    #   (3) 시작한 적 없이 expires_at이 지남 -> 이 함수 (MISSED)
    # - 스케줄러 없이 "요청이 들어올 때" 처리한다. 세션 상태를 프론트에 보여 줘야 하는 요청의 맨 앞에서 부른다.
    #   지금은 get_main_session(환자 상담 메인)에서 부른다. 세션 목록·상태를 보여 주는 API(예: 의사용 세션 조회)가
    #   생기면 그 앞에서도 부른다. (의사 화면이면 user_id=환자 id)
    # - 기능상 접속은 이 함수 없이도 막힌다. (start_session이 expires_at을 400으로 막고, 상담 메인 조회도 마감 지난 세션을 제외)
    #   이 함수는 DB의 status를 실제 상태와 맞추는 역할이다.
    # - user_id를 주면 그 환자의 세션만 정리한다. None이면 전체 (나중에 배치로 돌릴 때)
    # - 변경한 세션 수를 반환한다.
    async def process_session_timeouts(self, user_id: int | None = None) -> int:
        try:
            count = await self.repo.expire_scheduled_sessions(datetime.now(KST), user_id=user_id)
            await self.repo.commit()
        except Exception as error:
            await self._rollback_and_raise(error)
        return count


    # 방치 세션 처리
    # - 설계: AI 상담은 접속하면 끝날 때까지 진행하고, 중간에 나가면 세션을 종료한다. (end_session)
    # - expires_at(필수)은 최초 접속(start_session) 때 한 번만 검증한다. 시작한 뒤에는 expires_at을 다시 검증하지 않는다.
    # - 세션 상태(status)는 외부 표시용이다. 접속 가능 여부의 검증 기준으로 쓰지 않는다.
    # - 이탈 통지가 오지 않은 세션(앱 강제 종료, 네트워크 끊김)은 ACTIVE로 남아 다음 세션 시작을 409로 막는다.
    #   (환자당 ACTIVE 1개 제약: exists_active_session, uix_chat_sessions_user_active)
    #   -> 3번(start_session): 환자가 다음 세션을 시작할 때 마감 지난 ACTIVE 세션을 바로 ENDED / TIMEOUT으로 종료한다.
    #   -> 8번(create_daily_sessions)이 마감 + STALE_ACTIVE_GRACE(1시간)가 지난 ACTIVE 세션을 ENDED / TIMEOUT으로 정리한다.


    # 8. 스케줄러: 일일 세션 자동 생성 (모든 환자 일괄, 한 트랜잭션)
    # - 서비스 하루(04시 기준, date_util.service_day) 안의 시간대(DAILY_SLOTS)마다, 그 시간대에 세션이 없는 환자에게 세션을 만든다.
    #   겹침 판정은 시간대 단위 (의사가 등록한 세션 1개가 그날 시간대 세션 모두를 막지 않게)
    #   반복 실행해도 이미 세션이 있는 환자는 빠지므로 중복 생성되지 않는다. (04시 직후 첫 실행에 4개, 이후 실행은 낮에 가입한 환자 몫)
    #   이미 마감이 지난 시간대는 만들지 않는다. (만들면 바로 MISSED)
    # - PHQ-9는 저녁 시간대(PHQ_SLOT)에 고정: PHQ-9 대상 환자는 저녁 세션 대신 ASSESSMENT 세션을 받는다.
    #   대상: 접속한 PHQ-9 세션이 없거나, 마지막 접속일부터 PHQ_INTERVAL_DAYS 이상 지났으면 (_is_phq_due)
    #   접속 = started_at이 있음 (중간 이탈·TIMEOUT도 접속. 접속 없이 MISSED가 된 세션은 제외)
    # - 같은 실행에서 함께 정리한다.
    #   (1) 방치된 ACTIVE 세션: 마감 + 1시간이 지났으면 ENDED / TIMEOUT. 요약이 없으면 summary_status=PENDING으로 두고,
    #       commit 뒤에 루프(run_daily_session_loop)가 사후요약을 만든다.
    #   (2) 마감이 지난 예정 세션: MISSED (process_session_timeouts와 같은 처리)
    # - 템플릿 체크리스트 id가 DB에 없거나 비활성이면 그 템플릿 대상 환자의 세션은 만들지 않고 로그만 남긴다.
    #   (다른 템플릿 대상 환자와 정리 작업은 그대로 commit)
    async def create_daily_sessions(self, now: datetime | None = None) -> DailySessionRunResultDTO:
        now = (now or datetime.now(KST)).astimezone(KST)
        try:
            if not await self.repo.try_acquire_daily_session_lock():
                await self.repo.rollback() # 트랜잭션만 닫는다.
                return DailySessionRunResultDTO(lock_acquired=False)

            # (1) 방치된 ACTIVE 세션 정리
            stale_sessions = await self.repo.find_stale_active_sessions(now - STALE_ACTIVE_GRACE)
            summary_session_ids = await self._timeout_active_sessions(stale_sessions, now)

            # (2) 마감 지난 예정 세션 -> MISSED
            missed_count = await self.repo.expire_scheduled_sessions(now)

            # (3) 오늘 시간대 세션 생성
            today = service_day(now)
            created_by_type: dict[str, int] = {}

            for slot_type, start_time, end_time in DAILY_SLOTS:
                slot_start, slot_end = self._slot_range(today, start_time, end_time)
                if slot_end <= now:
                    continue

                user_ids = await self.repo.find_patient_ids_without_session(slot_start, slot_end)
                if not user_ids:
                    continue

                # 시간대 세션 종류별 대상 {session_type: [user_id, ...]}
                targets: dict[ChatSessionType, list[int]] = {slot_type: user_ids}
                if slot_type == PHQ_SLOT:
                    last_attended = await self.repo.find_last_attended_at_by_user(user_ids, PHQ_CHECKLIST_ITEM_IDS)
                    phq_users = [u for u in user_ids if self._is_phq_due(today, last_attended.get(u))]
                    phq_user_set = set(phq_users)
                    targets = {
                        ChatSessionType.ASSESSMENT: phq_users,
                        slot_type: [u for u in user_ids if u not in phq_user_set],
                    }

                for session_type, target_ids in targets.items():
                    count = await self._create_sessions_if_valid(target_ids, session_type, slot_start, slot_end)
                    if count:
                        created_by_type[session_type.value] = created_by_type.get(session_type.value, 0) + count

            await self.repo.commit()
        except Exception as error:
            await self._rollback_and_raise(error)

        return DailySessionRunResultDTO(
            lock_acquired=True,
            created_count=sum(created_by_type.values()),
            created_by_type=created_by_type,
            timed_out_count=len(stale_sessions),
            missed_count=missed_count,
            summary_session_ids=summary_session_ids,
        )


    # 8-0. 일일 세션 내부: 서비스 하루 day의 시간대 구간 [시작, 마감) (KST, 순수 함수)
    # - 마감 시각 <= 시작 시각이면 마감은 다음날 (밤 23:00 ~ 다음날 04:00)
    @staticmethod
    def _slot_range(day: date, start_time: time, end_time: time) -> tuple[datetime, datetime]:
        slot_start = datetime.combine(day, start_time, tzinfo=KST)
        end_day = day + timedelta(days=1) if end_time <= start_time else day
        slot_end = datetime.combine(end_day, end_time, tzinfo=KST)
        return slot_start, slot_end


    # 8-1. 일일 세션 내부: 이 환자에게 오늘 PHQ-9를 줄 차례인지 (순수 함수)
    # - last_attended_at: 그 환자가 마지막으로 접속한 PHQ-9 세션의 started_at (없으면 None -> 신규 환자, PHQ-9)
    # - today: 오늘의 서비스 하루 (DAY_RESET_HOUR 기준)
    # - 접속일(서비스 하루)부터 PHQ_INTERVAL_DAYS 이상 지났으면 PHQ-9
    #   (새벽 1시에 접속해도 전날 접속으로 센다. 자정 기준이면 주기가 하루 밀린다)
    @staticmethod
    def _is_phq_due(today: date, last_attended_at: datetime | None) -> bool:
        if last_attended_at is None:
            return True
        last_date = service_day(last_attended_at)
        return (today - last_date).days >= PHQ_INTERVAL_DAYS


    # 8-1-1. 일일 세션 내부: 템플릿이 유효하면 대상 환자의 세션을 만든다 -> 만든 수
    # - 템플릿은 session_type으로 고른다. (CHECKLIST_TEMPLATES)
    # - 템플릿이 쓸 수 있는 항목(필수 + 후보 전체) 중 DB에 없거나 비활성인 것이 있으면 만들지 않고 로그만 남긴다.
    #   (다른 템플릿 대상은 영향 없음)
    async def _create_sessions_if_valid(
        self, user_ids: list[int], session_type: ChatSessionType, slot_start: datetime, slot_end: datetime
    ) -> int:
        if not user_ids:
            return 0
        template = CHECKLIST_TEMPLATES[session_type]
        item_ids = template.all_item_ids()
        if not await self._is_valid_template(item_ids):
            logger.error(
                "일일 세션 템플릿의 체크리스트 항목이 없거나 비활성이라 세션을 만들지 않았습니다. "
                "(session_type=%s, item_ids=%s, 대상 %s명)",
                session_type.value, item_ids, len(user_ids)
            )
            return 0
        return await self._create_sessions_for(user_ids, session_type, template, slot_start, slot_end)


    # 8-2. 일일 세션 내부: 템플릿의 체크리스트 id가 모두 DB에 있고 활성인지
    async def _is_valid_template(self, item_ids: list[int]) -> bool:
        items = await self.repo.find_checklist_items(item_ids)
        return len(items) == len(set(item_ids)) and all(item.is_active for item in items)


    # 8-2-1. 일일 세션 내부: 기록 항목 뽑기 (순수 함수, rng만 바깥에서 받는다)
    # - 시간대 후보에서 pool_pick개, 공통 후보에서 common_pick개를 뽑는다. 필수 항목과 겹치는 후보는 뺀다.
    # - previous(직전 같은 종류 세션의 항목)는 먼저 빼고 뽑는다. 빼고 나서 모자라면 직전 항목에서 채운다.
    # - 반환: 시간대 후보에서 뽑은 것(id 순) + 공통 후보에서 뽑은 것(id 순)
    @staticmethod
    def _pick_record_items(
        template: ChecklistTemplate, previous: set[int], rng: random.Random | None = None
    ) -> list[int]:
        rng = rng or random

        def pick(candidates: list[int], count: int) -> list[int]:
            fresh = [item_id for item_id in candidates if item_id not in previous]
            chosen = rng.sample(fresh, min(count, len(fresh)))
            if len(chosen) < count:
                rest = [item_id for item_id in candidates if item_id not in chosen]
                chosen += rng.sample(rest, min(count - len(chosen), len(rest)))
            return sorted(chosen)

        excluded = set(template.required)
        slot_items = pick([i for i in template.pool if i not in excluded], template.pool_pick)
        excluded.update(slot_items)
        common_items = pick([i for i in COMMON_CHECKLIST_POOL if i not in excluded], template.common_pick)
        return slot_items + common_items


    # 8-3. 일일 세션 내부: 환자들에게 세션 + 체크리스트 생성 (flush까지, commit은 8번에서)
    # - 필수 항목(template.required)을 먼저, 그다음 환자마다 뽑은 기록 항목을 넣는다. 이 순서가 sort_order다.
    #   필수 항목은 required=True, 기록 항목은 required=False
    # - 기록 항목은 환자마다 따로 뽑는다. 직전 같은 종류 세션의 항목은 repo.find_last_session_item_ids_by_user로 한 번에 조회한다.
    # - prev_session_id는 넣지 않는다. (null, create_scheduled_session과 같음) 이전 맥락은 상담 턴마다 요약 top-k로 조회한다.
    async def _create_sessions_for(
        self,
        user_ids: list[int],
        session_type: ChatSessionType,
        template: ChecklistTemplate,
        slot_start: datetime,
        slot_end: datetime,
    ) -> int:
        previous_by_user: dict[int, set[int]] = {}
        if template.pool_pick or template.common_pick:
            previous_by_user = await self.repo.find_last_session_item_ids_by_user(user_ids, session_type)

        sessions = [
            ChatSession(
                user_id=user_id,
                status=ChatSessionStatus.SCHEDULED,
                session_type=session_type,
                scheduled_at=slot_start,
                expires_at=slot_end,
            )
            for user_id in user_ids
        ]
        await self.repo.create_sessions(sessions) # flush로 id가 채워진다.

        rows: list[dict[str, Any]] = []
        for session in sessions:
            record_items = self._pick_record_items(template, previous_by_user.get(session.user_id, set()))
            items = [(item_id, True) for item_id in template.required] + [(item_id, False) for item_id in record_items]
            rows.extend(
                {"session_id": session.id, "item_id": item_id, "required": required, "sort_order": index}
                for index, (item_id, required) in enumerate(items, start=1)
            )
        await self.repo.bulk_create_session_checklist(rows)
        return len(sessions)



# 세션 사후요약 백그라운드 실행 (세션 종료 응답을 보낸 뒤 BackgroundTasks로 호출)
# - 요청의 DB 세션은 응답 후 닫히므로, 새 AsyncSession으로 LlmService를 따로 만든다.
# - 사후요약은 감정분석·RAG를 쓰지 않는다. (rag_service는 생성자 인자라 넘기기만 한다)
# - 백그라운드 작업이라 예외를 밖으로 던지지 않고 로그만 남긴다.
#   LLM 실패는 create_session_summary가 summary_status=FAILED로 남긴다. 그 밖의 오류(DB 등)면 PENDING으로 남는다.
async def run_session_summary(session_id: int) -> None:
    try:
        async with AsyncSessionLocal() as db:
            service = LlmService(LlmRepository(db), RagService(RagRepository(db)))
            await service.create_session_summary(session_id)
    except Exception:
        logger.exception("세션 사후요약 생성 실패 (session_id=%s)", session_id)


# 일일 세션 스케줄러 (일정 알림·진료 요청 무응답 스케줄러와 같은 방식: asyncio 루프 + advisory lock)
# - main.py lifespan의 background_tasks에 등록해서 쓴다.
# - 루프마다 세션을 새로 연다. (오래 열어 둔 세션·트랜잭션이 남지 않게)
# - TIMEOUT으로 정리한 세션의 사후요약은 생성 트랜잭션을 commit한 뒤에 하나씩 만든다. (LLM 호출 동안 잠금을 잡지 않는다)
async def run_daily_session_loop(
    session_factory: async_sessionmaker[AsyncSession],
    interval_seconds: int = DAILY_SESSION_INTERVAL_SECONDS
) -> None:
    while True:
        try:
            async with session_factory() as db:
                service = LlmService(LlmRepository(db), RagService(RagRepository(db)))
                result = await service.create_daily_sessions()

            if result.created_count or result.timed_out_count or result.missed_count:

                by_type = ", ".join(f"{k} {v}" for k, v in result.created_by_type.items())
                logger.info(
                    "일일 세션: 생성 %s건 (%s), 방치 정리 %s건, 미접속 %s건",
                    result.created_count, by_type or "없음", result.timed_out_count, result.missed_count
                )

            for session_id in result.summary_session_ids:
                await run_session_summary(session_id) # 예외를 밖으로 던지지 않는다.

        except Exception:
            logger.exception("일일 세션 스케줄러 실행 중 오류")

        await asyncio.sleep(interval_seconds)


# 레포지토리 주입 팩토리 함수
def get_llm_service(
    repo: LlmRepository = Depends(get_llm_repository),
    rag_service: RagService = Depends(get_rag_service),
    emotion_analyzer: EmotionAnalyzer | None = Depends(get_emotion_analyzer),
    care_notice_service: CareNoticeService = Depends(get_care_notice_service),
    care_task_service: CareTaskService = Depends(get_care_task_service),
    risk_analyzer: RiskAnalyzer | None = Depends(get_risk_analyzer),
):
    return LlmService(repo, rag_service, emotion_analyzer, care_notice_service, care_task_service, risk_analyzer)
