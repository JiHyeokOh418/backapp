import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

import anthropic
from anthropic import AsyncAnthropic
from pydantic import BaseModel, ValidationError

from app.enums.chat_session_enum import ChatSessionType
from app.enums.llm_call_enum import LlmCallPurpose
from app.schema.llm_schema import LlmOpeningOutput, LlmReplyOutput, LlmSummaryOutput

logger = logging.getLogger(__name__)

# Claude 호출 (상담 턴 / 사후 요약)
# - DB에 접근하지 않는다. 필요한 값은 service가 조회해서 아래 dataclass로 넘긴다.
# - 예외를 밖으로 던지지 않는다. 항상 (파싱된 출력 또는 None, 호출 기록 dict)를 반환한다.
#   호출 기록은 service가 create_llm_call(message_id=..., **record)로 그대로 저장한다. (키 = LlmCall 컬럼명)
#   parse_status, validation_errors, message_id는 service가 채운다.
# - 함수 안에서 재시도하지 않는다. (재시도 루프는 service. SDK 자동 재시도도 최소로 둔다)
# - 대화 이력은 멀티턴 messages가 아니라 user 메시지 1개 안의 <conversation> 태그로 넣는다.
#
# 사용자 발화 처리 순서 (service에서)
# 1. 사용자 발화는 먼저 감정분석 모델과 위험분석 모델을 통과한다. (emotion_analyses, risk_events에 저장)
# 2. 그 결과를 ConversationMessage.emotion, ReplyContext.risk_signals로 담아 넘기면 여기서 프롬프트에 조립한다.
#
# structured output
# - messages.parse()는 응답이 스키마에 맞지 않으면(거절, 잘린 출력) SDK 안에서 바로 ValidationError를 던져
#   stop_reason과 토큰 사용량을 잃는다. 그래서 messages.create()에 스키마를 직접 넘기고 파싱은 여기서 한다.
#   스키마 변환은 parse()와 같은 anthropic.transform_schema를 쓴다.

# 1. 설정값
LLM_MODEL = os.getenv("LLM_MODEL", "claude-haiku-5-5")
LLM_SUMMARY_MODEL = os.getenv("LLM_SUMMARY_MODEL", LLM_MODEL)
LLM_EFFORT = os.getenv("LLM_EFFORT", "low")  # 상담 턴은 응답 속도가 중요하다
LLM_SUMMARY_EFFORT = os.getenv("LLM_SUMMARY_EFFORT", "medium")
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "8000"))  # thinking도 포함되므로 여유 있게
LLM_SUMMARY_MAX_TOKENS = int(os.getenv("LLM_SUMMARY_MAX_TOKENS", "8000"))
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "60"))
# 타임아웃·네트워크·API 오류는 SDK 재시도만 한다. (service 재시도 루프는 출력 형식 오류만 다시 호출한다)
LLM_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "1"))
ERROR_TEXT_LIMIT = 500  # llm_calls.error에 남길 최대 길이

PROMPT_DIR = Path(__file__).parent / "prompts"
REPLY_PROMPT_FILE = "rag_counseling_system_prompt.txt"
REPLY_PROMPT_PREFIX = "counsel"
SUMMARY_PROMPT_FILE = "session_summary_system_prompt.txt"
OPENING_PROMPT_FILE = "opening_prompt.txt"  # 세션 첫 인사 (모든 세션 종류 공용, 종류는 user 메시지로 넘긴다)

# 세션 종류(session_type 값) -> 상담 턴 system prompt (파일명, 버전 접두사, 합치는 방식)
# - append : 기본 상담 프롬프트(REPLY_PROMPT_FILE) 뒤에 이 파일의 본문을 덧붙인다. 시간대 세션 4종
#            (시간대 파일에는 시간 인지에 필요한 차이만 쓴다. 기본을 고치면 4종에 함께 반영된다)
#            버전 예: counsel-1.4+morning-1.0
# - replace: 이 파일 하나로 기본 프롬프트를 대신한다. 척도 검사(PHQ-9)
#            (진행·마무리·체크리스트 규칙이 크게 달라 기본 전체를 복사해 고친 독립 파일. 기본을 고치면 손으로 맞춘다)
# - 목록에 없는 종류(INTAKE, 기존 COUNSELING)는 REPLY_PROMPT_FILE만 쓴다.
# - 버전이 llm_calls.prompt_version(VARCHAR 50)에 남는다.
PROMPT_APPEND = "append"
PROMPT_REPLACE = "replace"
REPLY_PROMPT_BY_SESSION_TYPE: dict[str, tuple[str, str, str]] = {
    ChatSessionType.MORNING.value: ("morning_prompt.txt", "morning", PROMPT_APPEND),
    ChatSessionType.LUNCH.value: ("lunch_prompt.txt", "lunch", PROMPT_APPEND),
    ChatSessionType.EVENING.value: ("evening_prompt.txt", "evening", PROMPT_APPEND),
    ChatSessionType.NIGHT.value: ("night_prompt.txt", "night", PROMPT_APPEND),
    ChatSessionType.ASSESSMENT.value: ("assessment_prompt.txt", "assessment", PROMPT_REPLACE),
}

# RAG 문서 source -> 프롬프트 태그. 목록에 없는 문서는 reference_qna로 넣는다.
REFERENCE_TAG_BY_SOURCE = {
    "01_hospital_counseling_guidelines.txt": "hospital_guidelines",
    "02_doctor_counseling_style_demo.txt": "doctor_style",
}
REFERENCE_TAGS = ("hospital_guidelines", "doctor_style", "reference_qna")
DEFAULT_REFERENCE_TAG = "reference_qna"

NOT_PROVIDED = "제공되지 않음"

# llm_calls.status 값
# - success  : 호출 성공 (출력이 스키마를 통과하지 못했으면 error에 상세 사유가 남는다)
# - error    : API·네트워크 오류, 예상하지 못한 예외
# - timeout  : 타임아웃
# - refusal  : 안전 분류기 거절
# - truncated: max_tokens에서 출력이 잘림
STATUS_SUCCESS = "success"
STATUS_ERROR = "error"
STATUS_TIMEOUT = "timeout"
STATUS_REFUSAL = "refusal"
STATUS_TRUNCATED = "truncated"

EMOTION_FIELDS = ("anger", "joy", "anxiety", "embarrassment", "sadness", "hurt")


# 2. 입력 데이터 (service가 ORM에서 값만 옮겨 담는다)
# 감정분석 모델 결과 (6분류 점수 0~1)
@dataclass(frozen=True)
class EmotionScores:
    anger: float
    joy: float
    anxiety: float
    embarrassment: float
    sadness: float
    hurt: float
    dominant: str | None = None


# 위험분석 모델 결과 1건 (RiskEvent)
@dataclass(frozen=True)
class RiskSignal:
    message_seq: int  # 위험이 감지된 사용자 메시지의 seq
    level: str  # low / medium / high
    category: str | None = None
    evidence: str | None = None
    is_uncertain: bool = False


# 대화 메시지 1건
# - emotion: 사용자 메시지의 감정분석 결과 (assistant 메시지, 분석 전이면 None)
@dataclass(frozen=True)
class ConversationMessage:
    seq: int
    role: str  # user / assistant
    content: str
    emotion: EmotionScores | None = None


# 세션 체크리스트 항목 1건
@dataclass(frozen=True)
class ChecklistEntry:
    item_id: int
    label: str
    instruction: str
    answer_type: str
    options: Any  # 응답 범위 (JSONB 그대로). number·scale {"min","max"}, choice {"label": [...]}, 그 밖에는 null
    required: bool
    status: str  # pending / done / skipped
    ask_count: int
    skip_reason: str | None = None  # skipped일 때의 사유 (종료 조건 판정용, 프롬프트에는 넣지 않는다)


# RAG 검색 결과 1건
@dataclass(frozen=True)
class ReferenceChunk:
    source: str | None
    title: str
    content: str


# 이전 세션 요약 1건 (top-k 이전 맥락)
@dataclass(frozen=True)
class PreviousSummary:
    session_type: str  # morning / assessment 등
    scheduled_at: str  # 배치 시각 (KST, "2026-12-07 06:00")
    context_summary: str


# 상담 턴 입력
@dataclass(frozen=True)
class ReplyContext:
    conversation: list[ConversationMessage]  # seq 순, 이번 사용자 메시지 포함
    checklist: list[ChecklistEntry]
    # 위험분석 결과 (이번 세션의 감지 건. 이번 발화와 이전 발화를 seq로 구분한다)
    # - None: 분석 결과가 없다 (모델 적용 전, 오류). 위험이 없다는 뜻이 아니다.
    # - []: 분석했고 감지된 신호가 없다.
    risk_signals: list[RiskSignal] | None
    # RAG 검색 결과. None이면 검색 실패 또는 미사용 (RAG 없이 진행)
    references: list[ReferenceChunk] | None
    # 이전 세션 요약 top-k (오래된 순). 빈 목록이면 이전 세션 요약이 없다.
    previous_summaries: list[PreviousSummary] = field(default_factory=list)
    care_notice: str | None = None  # 서버가 만든 진료 변경 안내 문장 (의사 탈퇴 등). 없으면 None
    user_turns: int = 0  # 이번 메시지를 포함한 사용자 발화 수
    # 턴 예산 (service의 TURN_BUDGETS, 세션 종류별). 0이면 그 기준을 쓰지 않는다.
    min_user_turns: int = 0     # 이보다 적으면 completed로 종료할 수 없다
    target_user_turns: int = 0  # 이 이상이면 마무리를 권한다
    max_user_turns: int = 0     # 이 이상이면 이번 답변에서 마무리한다
    feedback: str | None = None  # 직전 시도의 검증 실패 사유
    attempt: int = 1
    session_type: str | None = None  # 세션 종류 값 (morning / assessment / intake 등). system prompt 선택용


# 사후 요약 입력
@dataclass(frozen=True)
class SummaryContext:
    conversation: list[ConversationMessage]  # 세션 전체, 사용자 메시지에 emotion 포함
    session_type: str  # intake / 그 밖
    has_emotion: bool
    feedback: str | None = None
    attempt: int = 1


# 세션 첫 인사 입력
# - 체크리스트, 위험·감정 분석, RAG는 넣지 않는다. 인사는 가볍게 문을 여는 역할만 한다.
@dataclass(frozen=True)
class OpeningContext:
    session_type: str  # morning / assessment 등
    current_time: str  # 현재 시각 (KST, "2026-12-09 09:12")
    previous_summaries: list[PreviousSummary] = field(default_factory=list)
    feedback: str | None = None
    attempt: int = 1

# 3. 클라이언트 / 프롬프트 (프로세스당 1번만 만든다)
@lru_cache(maxsize=1)
def get_client() -> AsyncAnthropic:
    # API 키는 ANTHROPIC_API_KEY 환경 변수에서 SDK가 읽는다.
    return AsyncAnthropic(timeout=LLM_TIMEOUT, max_retries=LLM_MAX_RETRIES)


@dataclass(frozen=True)
class PromptFile:
    text: str
    version: str  # llm_calls.prompt_version (예: counsel-0.3)


@lru_cache(maxsize=None)
def load_prompt(file_name: str, prefix: str) -> PromptFile:
    text = (PROMPT_DIR / file_name).read_text(encoding="utf-8").strip()
    # 파일 머리의 "버전: 0.3" 줄에서 버전을 읽는다. 프롬프트를 고치면 버전만 올리면 기록이 구분된다.
    match = re.search(r"^버전:\s*(\S+)", text, re.MULTILINE)
    version = match.group(1) if match else "unknown"
    return PromptFile(text=text, version=f"{prefix}-{version}")


# 덧붙이는 파일의 본문: 머리(문서명·버전·상태 줄)를 빼고 첫 [섹션]부터 (순수 함수)
def _prompt_body(text: str) -> str:
    match = re.search(r"^\[", text, re.MULTILINE)
    return text[match.start():].strip() if match else text


# 세션 종류에 맞는 상담 턴 system prompt
# - append: 기본 + 시간대 본문. replace: 그 파일 하나
# - 매핑된 파일이 비어 있으면(아직 작성 전) 기본 상담 프롬프트만 쓰고 경고를 남긴다.
#   빈 system prompt로 호출하면 출력 규칙이 빠져 검증 실패가 반복되기 때문이다.
# - 세션 종류마다 내용이 고정이라 prompt caching이 유지된다.
# - 결과를 캐시하므로 경고는 프로세스당 종류별 1번만 남는다. (프롬프트 파일을 고치면 서버 재시작 필요, load_prompt와 같다)
@lru_cache(maxsize=None)
def get_reply_prompt(session_type: str | None) -> PromptFile:
    base = load_prompt(REPLY_PROMPT_FILE, REPLY_PROMPT_PREFIX)
    mapped = REPLY_PROMPT_BY_SESSION_TYPE.get(session_type) if session_type else None
    if mapped is None:
        return base

    file_name, prefix, mode = mapped
    prompt = load_prompt(file_name, prefix)
    if not prompt.text:
        logger.warning(
            "세션 종류 %s의 프롬프트 파일(%s)이 비어 있어 기본 상담 프롬프트(%s)만 씁니다.",
            session_type, file_name, REPLY_PROMPT_FILE
        )
        return base
    if mode == PROMPT_REPLACE:
        return prompt
    return PromptFile(
        text=f"{base.text}\n\n{_prompt_body(prompt.text)}",
        version=f"{base.version}+{prompt.version}",
    )


@lru_cache(maxsize=None)
def _output_schema(output_model: type[BaseModel]) -> dict[str, Any]:
    return anthropic.transform_schema(output_model.model_json_schema())


# 4. 프롬프트 조립 (순수 함수)
# 사용자 발화나 문서에 태그 문자열이 들어 있으면 구조가 깨지므로 꺾쇠를 이스케이프한다.
def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _tag(name: str, body: str) -> str:
    return f"<{name}>\n{body}\n</{name}>"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _render_emotion(emotion: EmotionScores) -> str:
    scores = ", ".join(f"{name}={getattr(emotion, name):.2f}" for name in EMOTION_FIELDS)
    return f"{scores}, dominant={emotion.dominant}" if emotion.dominant else scores


def _render_message(message: ConversationMessage, with_emotion: bool) -> str:
    header = f"seq={message.seq}, role={message.role}"
    if with_emotion and message.emotion is not None:
        header += f", emotion: {_render_emotion(message.emotion)}"
    return f"[{header}] {_escape(message.content)}"


def _render_conversation(conversation: list[ConversationMessage], with_emotion: bool) -> str:
    if not conversation:
        return NOT_PROVIDED
    return "\n".join(_render_message(message, with_emotion) for message in conversation)


def _render_checklist(checklist: list[ChecklistEntry]) -> str:
    if not checklist:
        return NOT_PROVIDED
    lines: list[str] = []
    for entry in checklist:
        lines.append(
            f"- item_id={entry.item_id} | label={_escape(entry.label)} | answer_type={entry.answer_type}"
            f" | required={str(entry.required).lower()} | status={entry.status} | ask_count={entry.ask_count}"
        )
        lines.append(f"  instruction: {_escape(entry.instruction)}")
        if entry.options is not None:
            lines.append(f"  options: {_escape(_json(entry.options))}")
    return "\n".join(lines)


def _latest_user_seq(conversation: list[ConversationMessage]) -> int | None:
    user_seqs = [message.seq for message in conversation if message.role == "user"]
    return max(user_seqs) if user_seqs else None


def _render_risk_fields(signal: RiskSignal) -> str:
    parts = [f"level={signal.level}"]
    if signal.category:
        parts.append(f"category={_escape(signal.category)}")
    parts.append(f"is_uncertain={str(signal.is_uncertain).lower()}")
    if signal.evidence:
        parts.append(f"evidence={_escape(signal.evidence)}")
    return ", ".join(parts)


def _render_risk(risk_signals: list[RiskSignal] | None, latest_user_seq: int | None) -> str:
    if risk_signals is None:
        return NOT_PROVIDED

    current = [signal for signal in risk_signals if signal.message_seq == latest_user_seq]
    previous = sorted(
        (signal for signal in risk_signals if signal.message_seq != latest_user_seq),
        key=lambda signal: signal.message_seq,
    )

    lines = [f"이번 발화(seq={latest_user_seq}):"]
    if current:
        lines.extend(f"- {_render_risk_fields(signal)}" for signal in current)
    else:
        lines.append("- 감지된 위험 신호 없음")
    if previous:
        lines.append("이전 발화:")
        lines.extend(f"- seq={signal.message_seq}, {_render_risk_fields(signal)}" for signal in previous)
    return "\n".join(lines)


def _render_current_emotion(conversation: list[ConversationMessage], latest_user_seq: int | None) -> str:
    for message in conversation:
        if message.seq == latest_user_seq and message.emotion is not None:
            return f"이번 발화(seq={latest_user_seq}): {_render_emotion(message.emotion)}"
    return NOT_PROVIDED


def _render_references(references: list[ReferenceChunk] | None) -> dict[str, str]:
    grouped: dict[str, list[str]] = {tag: [] for tag in REFERENCE_TAGS}
    for chunk in references or []:
        tag = REFERENCE_TAG_BY_SOURCE.get(chunk.source or "", DEFAULT_REFERENCE_TAG)
        grouped[tag].append(f"[출처: {_escape(chunk.title)}]\n{_escape(chunk.content)}")
    return {tag: "\n\n".join(items) if items else NOT_PROVIDED for tag, items in grouped.items()}


# 상담 단계 (프롬프트 [상담 길이와 마무리]의 단계 이름과 같다)
PHASE_PROGRESS = "진행"
PHASE_CAN_END = "마무리 가능"
PHASE_SHOULD_END = "마무리 권장"
PHASE_MUST_END = "마무리 필요"


# 사용자 발화 수 -> 상담 단계 (순수 함수, service의 종료 판정도 같은 함수를 쓴다)
# - 기준이 0이면 그 단계는 쓰지 않는다. (예: target 0이면 "마무리 권장" 없이 바로 "마무리 필요"까지 "마무리 가능")
def session_phase(user_turns: int, min_turns: int, target_turns: int, max_turns: int) -> str:
    if max_turns and user_turns >= max_turns:
        return PHASE_MUST_END
    if target_turns and user_turns >= target_turns:
        return PHASE_SHOULD_END
    if user_turns >= min_turns:
        return PHASE_CAN_END
    return PHASE_PROGRESS


# 세션 상태 -> 프롬프트용 문장
# - 지금 단계와 남은 턴, 종료 조건을 미리 알려서, 조건이 안 되는데 마무리 인사를 하는 출력(재시도 대상)을 줄인다.
def _render_session_state(context: ReplyContext) -> str:
    user_turns, min_turns = context.user_turns, context.min_user_turns
    target_turns, max_turns = context.target_user_turns, context.max_user_turns
    phase = session_phase(user_turns, min_turns, target_turns, max_turns)

    lines = [
        "상담이 진행 중이다.",
        f"사용자 발화 수: {user_turns}회 (이번 발화 포함)",
        f"상담 단계: {phase}",
    ]
    if phase == PHASE_PROGRESS:
        lines.append(
            f"사용자 발화가 {min_turns}회 이상이어야 completed로 종료할 수 있다. "
            "환자가 그만하고 싶다는 뜻을 밝혔고 필수 항목이 모두 끝났을 때만 user_request로 종료할 수 있다."
        )
    elif phase == PHASE_CAN_END:
        if target_turns:
            lines.append(f"마무리 권장까지 {target_turns - user_turns}회 남았다.")
        lines.append("필수 항목이 모두 끝났어도 바로 마무리하지 말고, 남은 기록 항목으로 대화를 이어 간다.")
    elif phase == PHASE_SHOULD_END:
        lines.append("지금 이야기가 일단락되면 마무리한다. 새 화제나 기록 항목을 꺼내지 않는다. 필수 항목이 모두 끝났다면 종료할 수 있다.")
    else:
        lines.append(
            "이번 답변에서 마무리한다. 필수 항목이 모두 끝났다면 마무리 인사를 하고 counsel_end를 true, end_reason을 completed로 둔다. "
            "필수 항목이 남아 있으면 남은 것만 짧게 확인한다. 위험 신호가 있는 턴이면 마무리보다 안전 대응을 먼저 한다."
        )
    return "\n".join(lines)


# 이전 세션 요약 top-k -> 오래된 순, 세션마다 배치 시각과 종류를 머리에 붙인다.
def _render_previous_summaries(summaries: list[PreviousSummary]) -> str:
    if not summaries:
        return NOT_PROVIDED
    return "\n\n".join(
        f"[{summary.scheduled_at} {summary.session_type}]\n{_escape(summary.context_summary)}"
        for summary in summaries
    )


# 상담 턴 user 메시지
# - 순서: 세션 상태 -> 이전 요약 -> 체크리스트 -> 위험/감정 분석 -> RAG -> 대화 원문 -> 재시도 사유(맨 끝)
def build_reply_user_content(context: ReplyContext) -> str:
    latest_user_seq = _latest_user_seq(context.conversation)
    references = _render_references(context.references)

    sections = [
        _tag("session_state", _render_session_state(context)),
        _tag("previous_session_summary", _render_previous_summaries(context.previous_summaries)),
        _tag("care_notice", _escape(context.care_notice) if context.care_notice else NOT_PROVIDED),
        _tag("checklist", _render_checklist(context.checklist)),
        _tag("risk_analysis", _render_risk(context.risk_signals, latest_user_seq)),
        _tag("emotion_analysis", _render_current_emotion(context.conversation, latest_user_seq)),
        *(_tag(tag, references[tag]) for tag in REFERENCE_TAGS),
        _tag("conversation", _render_conversation(context.conversation, with_emotion=False)),
    ]
    if context.feedback:
        sections.append(_tag("retry_feedback", _escape(context.feedback)))
    return "\n\n".join(sections)


# 세션 첫 인사 user 메시지
def build_opening_user_content(context: OpeningContext) -> str:
    session_info = f"session_type={context.session_type}\n현재 시각: {context.current_time}"
    sections = [
        _tag("session_info", session_info),
        _tag("previous_session_summary", _render_previous_summaries(context.previous_summaries)),
    ]
    if context.feedback:
        sections.append(_tag("retry_feedback", _escape(context.feedback)))
    return "\n\n".join(sections)

# 사후 요약 user 메시지
def build_summary_user_content(context: SummaryContext) -> str:
    session_info = (
        f"session_type={context.session_type}\n"
        f"감정 분석 데이터: {'있음' if context.has_emotion else '없음'}"
    )
    sections = [
        _tag("session_info", session_info),
        _tag("conversation", _render_conversation(context.conversation, with_emotion=True)),
    ]
    if context.feedback:
        sections.append(_tag("retry_feedback", _escape(context.feedback)))
    return "\n\n".join(sections)


# 5. 호출
OutputT = TypeVar("OutputT", bound=BaseModel)


def _error_text(error: Exception) -> str:
    # 상담 원문이나 프롬프트가 섞이지 않도록 예외 종류와 짧은 메시지만 남긴다.
    if isinstance(error, anthropic.APIStatusError):
        text = f"{type(error).__name__}(status={error.status_code}): {error.message}"
    else:
        text = f"{type(error).__name__}: {error}"
    return text[:ERROR_TEXT_LIMIT]


def _schema_error_text(error: ValidationError) -> str:
    # 필드 경로와 사유만 남긴다. (input은 상담 원문이 섞일 수 있어 넣지 않는다)
    details = "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or '(전체)'}: {item['msg']}"
        for item in error.errors(include_url=False, include_context=False, include_input=False)
    )
    return f"출력 스키마 검증 실패 ({error.error_count()}건): {details}"[:ERROR_TEXT_LIMIT]


def _sum_input_tokens(usage: Any) -> int | None:
    if usage is None:
        return None
    return (
        (usage.input_tokens or 0)
        + (usage.cache_read_input_tokens or 0)
        + (usage.cache_creation_input_tokens or 0)
    )


def _finish(record: dict[str, Any], started: float) -> dict[str, Any]:
    record["latency_ms"] = int((time.perf_counter() - started) * 1000)
    return record


# 공통 호출 1회
# - 반환: (파싱된 출력 또는 None, 호출 기록)
async def _call(
    *,
    purpose: LlmCallPurpose,
    model: str,
    effort: str,
    max_tokens: int,
    prompt: PromptFile,
    user_content: str,
    output_model: type[OutputT],
    attempt: int,
) -> tuple[OutputT | None, dict[str, Any]]:
    record: dict[str, Any] = {
        "purpose": purpose,
        "model": model,
        "prompt_version": prompt.version,
        "attempt": attempt,
        "tokens_in": None,
        "tokens_out": None,
        "latency_ms": None,
        "status": STATUS_ERROR,
        "error": None,
    }
    started = time.perf_counter()

    try:
        response = await get_client().messages.create(
            model=model,
            max_tokens=max_tokens,
            # 고정 system prompt는 캐시한다. 매 턴 바뀌는 내용은 모두 user 메시지에 있다.
            system=[{"type": "text", "text": prompt.text, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user_content}],
            output_config={
                "effort": effort,
                "format": {"type": "json_schema", "schema": _output_schema(output_model)},
            },
        )
    except anthropic.APITimeoutError as error:  # APIConnectionError의 하위 클래스라 먼저 잡는다
        record.update(status=STATUS_TIMEOUT, error=_error_text(error))
        return None, _finish(record, started)
    except (anthropic.RateLimitError, anthropic.APIStatusError, anthropic.APIConnectionError) as error:
        record.update(status=STATUS_ERROR, error=_error_text(error))
        return None, _finish(record, started)
    except Exception as error:  # 계약상 밖으로 던지지 않는다. (예상하지 못한 오류)
        logger.exception("LLM 호출 중 예상하지 못한 오류 (purpose=%s)", purpose.value)
        record.update(status=STATUS_ERROR, error=_error_text(error))
        return None, _finish(record, started)

    record.update(
        model=response.model or model,
        tokens_in=_sum_input_tokens(response.usage),
        tokens_out=response.usage.output_tokens if response.usage else None,
    )

    # 안전 분류기 거절: 출력이 스키마를 따르지 않을 수 있다. 같은 입력이면 다시 거절될 가능성이 높다.
    if response.stop_reason == "refusal":
        category = getattr(response.stop_details, "category", None) if response.stop_details else None
        record.update(status=STATUS_REFUSAL, error=f"refusal (category={category})")
        return None, _finish(record, started)

    # 출력이 max_tokens에서 잘렸다. JSON이 불완전하다.
    if response.stop_reason == "max_tokens":
        record.update(status=STATUS_TRUNCATED, error=f"max_tokens({max_tokens})에서 출력이 잘렸습니다.")
        return None, _finish(record, started)

    # 응답이 thinking 블록으로 시작할 수 있으므로 위치가 아니라 type으로 text를 찾는다.
    text = "".join(block.text for block in response.content if block.type == "text")
    record["status"] = STATUS_SUCCESS
    try:
        output = output_model.model_validate_json(text)
    except ValidationError as error:
        # 호출은 성공했지만 출력이 스키마를 통과하지 못했다. (parse_status는 service가 FAILED로 채운다)
        # 상세 사유는 service가 retry_feedback으로 모델에 다시 전달한다.
        record["error"] = _schema_error_text(error)
        return None, _finish(record, started)

    return output, _finish(record, started)


# 6. 상담 턴 1회
async def call_reply(context: ReplyContext) -> tuple[LlmReplyOutput | None, dict[str, Any]]:
    return await _call(
        purpose=LlmCallPurpose.REPLY,
        model=LLM_MODEL,
        effort=LLM_EFFORT,
        max_tokens=LLM_MAX_TOKENS,
        prompt=get_reply_prompt(context.session_type),
        user_content=build_reply_user_content(context),
        output_model=LlmReplyOutput,
        attempt=context.attempt,
    )


# 7. 사후 요약 1회
async def call_summary(context: SummaryContext) -> tuple[LlmSummaryOutput | None, dict[str, Any]]:
    return await _call(
        purpose=LlmCallPurpose.SUMMARY,
        model=LLM_SUMMARY_MODEL,
        effort=LLM_SUMMARY_EFFORT,
        max_tokens=LLM_SUMMARY_MAX_TOKENS,
        prompt=load_prompt(SUMMARY_PROMPT_FILE, "summary"),
        user_content=build_summary_user_content(context),
        output_model=LlmSummaryOutput,
        attempt=context.attempt,
    )


# 8. 세션 첫 인사 1회
# - 상담 턴과 같은 모델·effort를 쓴다. (환자가 입장해서 기다리는 응답이라 속도가 중요하다)
async def call_opening(context: OpeningContext) -> tuple[LlmOpeningOutput | None, dict[str, Any]]:
    return await _call(
        purpose=LlmCallPurpose.OPENING,
        model=LLM_MODEL,
        effort=LLM_EFFORT,
        max_tokens=LLM_MAX_TOKENS,
        prompt=load_prompt(OPENING_PROMPT_FILE, "opening"),
        user_content=build_opening_user_content(context),
        output_model=LlmOpeningOutput,
        attempt=context.attempt,
    )
