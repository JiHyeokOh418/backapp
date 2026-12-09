from datetime import datetime, timedelta, timezone
from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.infrastructure.postgresql import get_postgresql_db
from fastapi import Depends

# 모델, ORM
from app.models.chat_session_model import ChatSession
from app.models.message_model import Message
from app.models.checklist_item_model import ChecklistItem
from app.models.session_checklist_model import SessionChecklist
from app.models.checklist_event_model import ChecklistEvent
from app.models.llm_call_model import LlmCall
from app.models.session_summary_model import SessionSummary
from app.models.session_document_model import SessionDocument
from app.models.care_relation_model import CareRelation
from app.models.emotion_analysis_model import EmotionAnalysis
from app.models.risk_event_model import RiskEvent
from app.models.guard_check_model import GuardCheck
from app.models.risk_event_action_model import RiskEventAction
from app.models.notification_model import Notification
from app.models.user_model import User
from app.models.assessment_result_model import AssessmentResult
from app.enums.risk_event_enum import RiskEventLevel, RiskEventOrigin
from app.enums.risk_event_action_enum import RiskEventActionAction
from app.enums.guard_check_enum import GuardCheckGate
from app.enums.chat_session_enum import ChatSessionStatus, ChatSessionSummaryStatus, ChatSessionType
from app.enums.message_enum import MessageRole
from app.enums.common_enum import ChecklistStatus
from app.enums.session_checklist_enum import SessionChecklistSkipReason
from app.enums.user_enum import UserRole, UserSignupChannel
from sqlalchemy import select, update, insert, func, exists, or_, and_

KST = timezone(timedelta(hours=9)) # UTC+9

# 일일 세션 스케줄러 중복 실행 방지용 advisory lock 번호
# (일정 알림 20261125, 진료 요청 20261126·20261127과 겹치지 않게)
DAILY_SESSION_LOCK_KEY = 20261129
# 위험분석 저장: 같은 환자의 위험 저장·알림을 줄 세운다 (동시 high 알림 중복 방지)
RISK_EVENT_LOCK_KEY = 20261206


# AI 상담(세션, 메시지, 체크리스트, LLM 호출) DB 접근
# - 다른 repository와 달리 함수 안에서 commit하지 않는다. (flush까지만)
#   한 턴의 저장(답변 메시지 + 체크리스트 갱신 + 이력 + 호출 기록 연결)을 한 트랜잭션으로 묶어야 하기 때문.
#   commit / rollback 시점은 service가 아래 commit(), rollback()으로 정한다.
class LlmRepository:

    # 생성자 주입
    def __init__(self, db: AsyncSession):
        self.db = db


    # 트랜잭션
    # 0-1. 확정
    async def commit(self) -> None:
        await self.db.commit()


    # 0-2. 되돌리기
    async def rollback(self) -> None:
        await self.db.rollback()


    # 세션
    # 1. 예정 세션 일괄 생성 (의사 등록)
    # - flush하면 각 세션의 id가 채워져서, 같은 트랜잭션 안에서 바로 체크리스트 생성에 쓸 수 있다.
    # - prev_session_id(직전 세션)는 service가 find_latest_session_summary로 미리 찾아서 ChatSession에 넣은 뒤 넘긴다. (없으면 None)
    async def create_sessions(self, sessions: list[ChatSession]) -> list[ChatSession]:
        self.db.add_all(sessions)
        await self.db.flush()
        return sessions


    # 2. 세션 1건 조회
    # - user_id를 주면 본인 세션만 (환자용), 안 주면 id로만 (의사용)
    # - for_update=True: 행 잠금(SELECT ... FOR UPDATE). 시작, 메시지 저장, 종료처럼 상태를 바꿀 때 사용
    #   잠금은 트랜잭션이 끝날 때(commit/rollback) 풀린다. 잠근 채로 LLM을 호출하지 않는다.
    async def find_session_by_id(
        self, session_id: int, user_id: int | None = None, for_update: bool = False
    ) -> ChatSession | None:
        query = select(ChatSession).where(ChatSession.id == session_id)

        if user_id is not None:
            query = query.where(ChatSession.user_id == user_id)
        if for_update:
            # populate_existing: 같은 AsyncSession에서 이미 읽은 객체여도 DB의 최신 값으로 덮어쓴다.
            # (send_message는 트랜잭션 1, 2에서 같은 세션을 다시 잠그는데, 그 사이 다른 요청이 상태를 바꿀 수 있다)
            query = query.with_for_update().execution_options(populate_existing=True)

        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 3. 상담 메인: 진행 중(active) 세션, 없으면 가장 가까운 예정(scheduled) 세션
    # - 접속 마감(expires_at)이 지난 예정 세션은 제외
    # - 지금 접속 가능한지(available)는 service가 scheduled_at과 비교해 계산
    async def find_active_or_next_session(self, user_id: int) -> ChatSession | None:
        active_query = (
            select(ChatSession)
            .where(
                ChatSession.user_id == user_id,
                ChatSession.status == ChatSessionStatus.ACTIVE
            )
            .limit(1)
        )
        result = await self.db.execute(active_query)
        active_session = result.scalar_one_or_none()
        if active_session:
            return active_session

        now = datetime.now(KST)
        next_query = (
            select(ChatSession)
            .where(
                ChatSession.user_id == user_id,
                ChatSession.status == ChatSessionStatus.SCHEDULED,
                (ChatSession.expires_at.is_(None)) | (ChatSession.expires_at > now)
            )
            .order_by(ChatSession.scheduled_at.asc(), ChatSession.id.asc())
            .limit(1)
        )
        result = await self.db.execute(next_query)
        return result.scalar_one_or_none()


    # 3-1. 이전 상담 목록: 시작한 적 있고 끝난 세션 (ENDED, ABANDONED), 최근에 시작한 순
    # - SCHEDULED, MISSED, CANCELLED는 대화가 없으므로 제외한다. ACTIVE는 "이전" 상담이 아니므로 제외한다.
    async def find_past_sessions(self, user_id: int) -> list[ChatSession]:
        query = (
            select(ChatSession)
            .where(
                ChatSession.user_id == user_id,
                ChatSession.status.in_([ChatSessionStatus.ENDED, ChatSessionStatus.ABANDONED]),
                ChatSession.started_at.is_not(None),
            )
            .order_by(ChatSession.started_at.desc(), ChatSession.id.desc())
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 4. 진행 중인 세션이 있는지 (세션 시작 전 확인)
    async def exists_active_session(self, user_id: int) -> bool:
        query = select(
            exists().where(
                ChatSession.user_id == user_id,
                ChatSession.status == ChatSessionStatus.ACTIVE
            )
        )
        result = await self.db.execute(query)
        return bool(result.scalar())


    # 4-1. 접속 기간(scheduled_at ~ expires_at)이 겹치는 세션이 있는지 (세션 등록 전 확인)
    # - 겹침 조건: 기존.scheduled_at < 새.expires_at AND 기존.expires_at > 새.scheduled_at
    # - 취소(CANCELLED)된 세션은 제외. 시각이 비어 있는 세션은 비교 결과가 NULL이라 자동으로 빠진다.
    async def exists_overlapping_session(
        self, user_id: int, scheduled_at: datetime, expires_at: datetime
    ) -> bool:
        query = select(
            exists().where(
                ChatSession.user_id == user_id,
                ChatSession.status != ChatSessionStatus.CANCELLED,
                ChatSession.scheduled_at < expires_at,
                ChatSession.expires_at > scheduled_at
            )
        )
        result = await self.db.execute(query)
        return bool(result.scalar())


    # 5. 세션 상태 갱신
    # - find_session_by_id(..., for_update=True)로 잠가서 읽은 객체를 넘긴다.
    #   (id로 UPDATE를 따로 보내면 메모리의 객체와 DB 값이 어긋난다)
    # - 예: update_session(session, status=ChatSessionStatus.ENDED, end_reason=ChatSessionEndReason.COMPLETED, ended_at=now)
    async def update_session(self, session: ChatSession, **fields: Any) -> ChatSession:
        for key, value in fields.items():
            if not hasattr(ChatSession, key):
                raise AttributeError(f"chat_sessions에 없는 컬럼: {key}")
            setattr(session, key, value)

        await self.db.flush()
        return session


    # 5-1. 마감(expires_at)이 지난 예정 세션을 MISSED로 일괄 변경 (변경한 행 수 반환)
    # - 대상: status=SCHEDULED이고 expires_at <= now (한 번도 시작하지 않은 세션)
    # - user_id를 주면 그 환자의 세션만, 안 주면 전체
    # - end_reason, ended_at, summary_status는 건드리지 않는다. (열린 적이 없어 "종료"가 아니고, 요약 대상도 아니다)
    # - start_session이 같은 행을 잠그고 있으면 그 트랜잭션이 끝날 때까지 기다린 뒤 WHERE를 다시 확인한다.
    #   그사이 ACTIVE가 됐으면 바꾸지 않는다. (PostgreSQL READ COMMITTED)
    async def expire_scheduled_sessions(self, now: datetime, user_id: int | None = None) -> int:
        query = (
            update(ChatSession)
            .where(
                ChatSession.status == ChatSessionStatus.SCHEDULED,
                ChatSession.expires_at.is_not(None),
                ChatSession.expires_at <= now,
            )
            .values(status=ChatSessionStatus.MISSED)
            # 같은 AsyncSession에 이미 읽은 객체가 있으면 메모리 값도 맞춰 준다.
            .execution_options(synchronize_session="fetch")
        )
        if user_id is not None:
            query = query.where(ChatSession.user_id == user_id)

        result = await self.db.execute(query)
        return result.rowcount or 0


    # 일일 세션 자동 생성 (스케줄러용)
    # 5-2. 이번 실행을 맡을 수 있는지 (다른 워커가 실행 중이면 False)
    # - 트랜잭션 단위 잠금이라 commit / rollback 때 자동으로 풀린다.
    # - 조회·생성·commit까지 같은 세션에서 이어서 해야 잠금이 유지된다.
    async def try_acquire_daily_session_lock(self) -> bool:
        result = await self.db.execute(
            select(func.pg_try_advisory_xact_lock(DAILY_SESSION_LOCK_KEY))
        )
        return bool(result.scalar())


    # 5-3. 기간(start ~ end)에 세션이 없는 환자 id 목록
    # - 대상: role=patient, 탈퇴하지 않은 회원
    # - 겹침 조건은 exists_overlapping_session과 같다. (취소된 세션 제외)
    #   이미 만든 오늘 세션뿐 아니라 의사가 등록한 세션과 겹치는 환자도 빠진다. (중복 생성 방지)
    async def find_patient_ids_without_session(self, start: datetime, end: datetime) -> list[int]:
        has_session = exists().where(
            ChatSession.user_id == User.id,
            ChatSession.status != ChatSessionStatus.CANCELLED,
            ChatSession.scheduled_at < end,
            ChatSession.expires_at > start
        )
        query = (
            select(User.id)
            .where(
                User.role == UserRole.PATIENT,
                User.signup_channel == UserSignupChannel.APP,
                User.deleted_at.is_(None),
                ~has_session
            )
            .order_by(User.id.asc())
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 5-4. 환자별로 척도 검사(PHQ-9) 세션에 마지막으로 "접속한" 시각 -> {user_id: started_at}
    # - PHQ-9 주기 판정용 (환자 개개인 기준)
    # - 접속 = started_at이 있음 (start_session에서 채운다). 정상 종료·중간 이탈·TIMEOUT·진행 중 모두 포함하고,
    #   접속 없이 마감된 MISSED, 시작 전 SCHEDULED, CANCELLED는 started_at이 없어서 빠진다.
    # - 대상: session_type=ASSESSMENT 세션
    #   + (전환기) 기존 COUNSELING 세션 중 legacy_item_ids(PHQ-9 문항)가 붙은 세션
    #   TODO: 기존 counseling 데이터를 assessment로 변환한 뒤 legacy 조건은 지운다.
    # - 사전문진(INTAKE)은 세지 않는다.
    # - 접속한 적이 없는 환자는 결과에 없다.
    async def find_last_attended_at_by_user(
        self, user_ids: list[int], legacy_item_ids: list[int] | None = None
    ) -> dict[int, datetime]:
        if not user_ids:
            return {}

        type_condition = ChatSession.session_type == ChatSessionType.ASSESSMENT
        if legacy_item_ids:
            has_legacy_item = exists().where(
                SessionChecklist.session_id == ChatSession.id,
                SessionChecklist.item_id.in_(legacy_item_ids)
            )
            type_condition = or_(
                type_condition,
                and_(ChatSession.session_type == ChatSessionType.COUNSELING, has_legacy_item)
            )

        query = (
            select(ChatSession.user_id, func.max(ChatSession.started_at))
            .where(
                ChatSession.user_id.in_(user_ids),
                ChatSession.started_at.is_not(None),
                type_condition
            )
            .group_by(ChatSession.user_id)
        )
        result = await self.db.execute(query)
        return {user_id: started_at for user_id, started_at in result.all()}


    # 5-5. 환자별 가장 최근 세션 요약의 session_id -> {user_id: session_id}
    # - (미사용) prev_session_id 연결을 끊으면서 쓰지 않는다. 이전 맥락은 find_recent_session_summaries(24번)
    #   TODO: prev_session_id 컬럼을 지울 때 함께 지운다.
    # - find_latest_session_summary(20번)를 여러 환자에게 한 번에 하는 버전 (직전 세션 prev_session_id용)
    # - 요약이 없는 환자는 결과에 없다.
    async def find_latest_summary_session_ids(self, user_ids: list[int]) -> dict[int, int]:
        if not user_ids:
            return {}

        query = (
            select(ChatSession.user_id, SessionSummary.session_id)
            .join(ChatSession, SessionSummary.session_id == ChatSession.id)
            .where(ChatSession.user_id.in_(user_ids))
            .order_by(ChatSession.user_id, SessionSummary.created_at.desc(), SessionSummary.id.desc())
            .distinct(ChatSession.user_id) # PostgreSQL DISTINCT ON: 환자별 첫 행(가장 최근)만
        )
        result = await self.db.execute(query)
        return {user_id: session_id for user_id, session_id in result.all()}


    # 5-6. 여러 세션의 체크리스트를 한 번에 생성 (생성한 행 수 반환)
    # - rows = [{"session_id": 1, "item_id": 3, "required": True, "sort_order": 1}, ...]
    # - create_session_checklist(14번)의 여러 세션 버전. status=pending, ask_count=0으로 시작
    # 환자마다 직전 같은 종류 세션에 들어간 체크리스트 항목 id -> {user_id: {item_id, ...}}
    # - 일일 세션 생성 때 기록 항목을 뽑으면서 직전 항목을 빼기 위해 쓴다.
    # - 직전 = 같은 session_type 중 scheduled_at이 가장 늦은 세션 (상태와 관계없이. 놓친 세션도 포함)
    # - 같은 종류 세션이 없는 환자는 결과에 없다.
    async def find_last_session_item_ids_by_user(
        self, user_ids: list[int], session_type: ChatSessionType
    ) -> dict[int, set[int]]:
        if not user_ids:
            return {}

        last_sessions = (
            select(ChatSession.id, ChatSession.user_id)
            .where(
                ChatSession.user_id.in_(user_ids),
                ChatSession.session_type == session_type,
                ChatSession.scheduled_at.is_not(None),
            )
            .distinct(ChatSession.user_id)
            .order_by(ChatSession.user_id, ChatSession.scheduled_at.desc(), ChatSession.id.desc())
            .subquery()
        )
        query = (
            select(last_sessions.c.user_id, SessionChecklist.item_id)
            .join(SessionChecklist, SessionChecklist.session_id == last_sessions.c.id)
        )
        result = await self.db.execute(query)
        item_ids_by_user: dict[int, set[int]] = {}
        for user_id, item_id in result.all():
            item_ids_by_user.setdefault(user_id, set()).add(item_id)
        return item_ids_by_user


    async def bulk_create_session_checklist(self, rows: list[dict]) -> int:
        if not rows:
            return 0

        await self.db.execute(
            insert(SessionChecklist),
            [{**row, "status": ChecklistStatus.PENDING, "ask_count": 0} for row in rows]
        )
        return len(rows)


    # 5-7. 마감이 지난 진행 중 세션 (status=ACTIVE이고 expires_at <= deadline)
    # - 이탈 통지가 오지 않아(앱 강제 종료, 네트워크 끊김) ACTIVE로 남은 세션을 정리할 때 쓴다.
    # - user_id를 주면 그 환자의 세션만 (start_session의 자동 종료), 안 주면 전체 (일일 배치)
    # - 행을 잠근다. skip_locked=True(배치)면 지금 메시지를 처리 중이라 잠겨 있는 세션은 건너뛴다. (다음 실행에서 다시 본다)
    #   skip_locked=False(세션 시작)면 그 턴이 끝날 때까지 기다린다.
    async def find_stale_active_sessions(
        self, deadline: datetime, user_id: int | None = None, skip_locked: bool = True
    ) -> list[ChatSession]:
        query = (
            select(ChatSession)
            .where(
                ChatSession.status == ChatSessionStatus.ACTIVE,
                ChatSession.expires_at.is_not(None),
                ChatSession.expires_at <= deadline
            )
            .with_for_update(skip_locked=skip_locked)
            .execution_options(populate_existing=True)
        )
        if user_id is not None:
            query = query.where(ChatSession.user_id == user_id)

        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 메시지
    # 6. 새 메시지 생성 (다음 seq 자동 부여)
    # - 반드시 find_session_by_id(..., for_update=True)로 세션을 잠근 상태에서 호출
    #   (잠금 없이 동시에 부르면 같은 seq가 계산되어 uq_messages_session_id_seq에 걸린다)
    # - fields: expression, client_message_id, system_record_status, input_type
    async def create_message(
        self, session_id: int, role: MessageRole, content: str, **fields: Any
    ) -> Message:
        seq_query = (
            select(func.coalesce(func.max(Message.seq), 0) + 1)
            .where(Message.session_id == session_id)
        )
        result = await self.db.execute(seq_query)
        next_seq = result.scalar_one()

        message = Message(session_id=session_id, seq=next_seq, role=role, content=content, **fields)
        self.db.add(message)
        await self.db.flush()
        return message


    # 7. 재전송 확인: 같은 client_message_id로 이미 저장된 사용자 메시지
    async def find_message_by_client_id(self, session_id: int, client_message_id: str) -> Message | None:
        query = (
            select(Message)
            .where(
                Message.session_id == session_id,
                Message.role == MessageRole.USER,
                Message.client_message_id == client_message_id
            )
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 8. 재전송 시 이미 만든 AI 답변
    # - after_seq(재전송된 사용자 메시지의 seq) 뒤에 나온 첫 번째 ASSISTANT 메시지
    # - after_seq 조건이 없으면, 첫 요청이 아직 처리 중일 때 이전 턴의 답변을 잘못 돌려주게 된다.
    # - 가장 최근(desc)이 아니라 첫 번째(asc)를 고른다. 뒤에 다른 턴이 이어졌으면 가장 최근 답변은 그 턴의 것이다.
    #   (사용자 메시지와 답변을 잇는 컬럼은 없다. 실패한 턴(답변 없음)을 같은 id로 재전송하면 다음 턴의 답변이 잡힐 수 있으므로,
    #    프론트는 502를 받은 메시지를 새 client_message_id로 보내야 한다)
    async def find_reply(self, session_id: int, after_seq: int) -> Message | None:
        query = (
            select(Message)
            .where(
                Message.session_id == session_id,
                Message.role == MessageRole.ASSISTANT,
                Message.seq > after_seq
            )
            .order_by(Message.seq.asc())
            .limit(1)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 9. 순번(seq)으로 메시지 조회 (LLM이 준 evidence_seq -> evidence_message_id 변환)
    async def find_message_by_seq(self, session_id: int, seq: int) -> Message | None:
        query = (
            select(Message)
            .where(
                Message.session_id == session_id,
                Message.seq == seq
            )
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 10. 프롬프트용 세션 원문 전체 (seq 순)
    async def find_messages_for_prompt(self, session_id: int) -> list[Message]:
        query = (
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.seq.asc())
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 11. 화면용 대화 기록 (after_seq 이후 limit개, 커서 방식)
    # - limit + 1개를 읽어서 다음 페이지가 있는지 판단한다.
    # - 반환: (메시지 목록, 다음 커서). 다음이 없으면 커서는 None
    async def find_messages(
        self, session_id: int, after_seq: int | None, limit: int
    ) -> tuple[list[Message], int | None]:
        query = select(Message).where(Message.session_id == session_id)

        if after_seq is not None:
            query = query.where(Message.seq > after_seq)

        query = query.order_by(Message.seq.asc()).limit(limit + 1)

        result = await self.db.execute(query)
        messages = list(result.scalars().all())

        has_next = len(messages) > limit
        messages = messages[:limit]
        next_cursor = messages[-1].seq if has_next else None
        return messages, next_cursor


    # 12. 사용자 메시지 수 (종료 판정의 최소 턴 수)
    async def count_user_messages(self, session_id: int) -> int:
        query = (
            select(func.count(Message.id))
            .where(
                Message.session_id == session_id,
                Message.role == MessageRole.USER
            )
        )
        result = await self.db.execute(query)
        return result.scalar_one()


    # 체크리스트
    # 13. 카탈로그 항목 조회 (의사가 고른 항목이 실제로 있는지, 활성인지 검증용)
    # - 받은 개수가 요청한 개수보다 적거나 is_active=False가 섞여 있으면 service가 거절
    async def find_checklist_items(self, item_ids: list[int]) -> list[ChecklistItem]:
        if not item_ids:
            return []

        query = select(ChecklistItem).where(ChecklistItem.id.in_(item_ids))
        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 14. 세션에 체크리스트 생성
    # - rows = [{"item_id": 3, "required": True, "sort_order": 1}, ...]
    # - status=pending, ask_count=0으로 시작
    async def create_session_checklist(self, session_id: int, rows: list[dict]) -> list[SessionChecklist]:
        checklists = [
            SessionChecklist(
                session_id=session_id,
                item_id=row["item_id"],
                required=row.get("required", False),
                sort_order=row.get("sort_order"),
                status=ChecklistStatus.PENDING,
                ask_count=0
            )
            for row in rows
        ]
        self.db.add_all(checklists)
        await self.db.flush()
        return checklists


    # 15. 세션에 지정된 체크리스트 (sort_order 순)
    # - 원본 항목(label, instruction, answer_type, options)을 selectinload로 함께 불러온다.
    #   (비동기에서는 지연 로딩이 안 되므로 row.item을 쓰려면 미리 불러와야 한다)
    # - 프롬프트 조립, LLM 출력 검증, 종료 판정(필수 항목이 모두 done/skipped인지)에 공통으로 쓴다.
    async def find_session_checklist(self, session_id: int) -> list[SessionChecklist]:
        query = (
            select(SessionChecklist)
            .options(selectinload(SessionChecklist.item))
            .where(SessionChecklist.session_id == session_id)
            .order_by(SessionChecklist.sort_order.asc(), SessionChecklist.id.asc())
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 16. 체크리스트 항목 상태 변경 + 이력(checklist_events) 추가
    # - 둘을 한 함수로 묶어서 이력이 빠지는 일을 막는다.
    # - 상태 전이가 허용되는지(예: done -> pending 금지)는 호출 전에 service가 검증한다.
    async def record_checklist_change(
        self,
        checklist: SessionChecklist,
        to_status: ChecklistStatus,
        value: Any = None,
        skip_reason: SessionChecklistSkipReason | None = None,
        evidence_message_id: int | None = None
    ) -> ChecklistEvent:
        event = ChecklistEvent(
            checklist_id=checklist.id,
            from_status=checklist.status,
            to_status=to_status,
            value=value
        )

        checklist.status = to_status
        checklist.value = value
        checklist.skip_reason = skip_reason
        checklist.evidence_message_id = evidence_message_id

        self.db.add(event)
        await self.db.flush()
        return event


    # 17. 이번 턴에 물어본 항목의 질문 횟수 +1
    # - 일괄 UPDATE라서 이미 읽어 둔 SessionChecklist 객체의 ask_count는 바뀌지 않는다.
    #   같은 턴에서 다시 볼 일이 있으면 find_session_checklist로 새로 읽는다.
    async def increment_ask_count(self, session_id: int, item_ids: list[int]) -> None:
        if not item_ids:
            return

        query = (
            update(SessionChecklist)
            .where(
                SessionChecklist.session_id == session_id,
                SessionChecklist.item_id.in_(item_ids)
            )
            .values(ask_count=SessionChecklist.ask_count + 1)
        )
        await self.db.execute(query)


    # LLM 호출 기록
    # 18. LLM 호출 1회 기록 (재시도도 1회씩)
    # - fields: message_id, purpose, model, prompt_version, attempt, parse_status,
    #   validation_errors, tokens_in, tokens_out, latency_ms, status, error
    # - message_id는 nullable이다. 이 호출이 설명하는 assistant 메시지 id이고, 실패한 턴과 사후요약은 None
    # - prompt_version, parse_status, status는 NOT NULL이다. (빠지면 flush에서 IntegrityError)
    async def create_llm_call(self, **fields: Any) -> LlmCall:
        llm_call = LlmCall(**fields)
        self.db.add(llm_call)
        await self.db.flush()
        return llm_call


    # 19. 이번 턴의 호출 기록들을 AI 답변 메시지에 연결
    async def link_llm_calls(self, llm_call_ids: list[int], message_id: int) -> None:
        if not llm_call_ids:
            return

        query = (
            update(LlmCall)
            .where(LlmCall.id.in_(llm_call_ids))
            .values(message_id=message_id)
        )
        await self.db.execute(query)


    # 세션 요약
    # 20. 유저의 가장 최근 세션 요약
    # - (미사용) prev_session_id 연결을 끊으면서 쓰지 않는다. 이전 맥락은 find_recent_session_summaries(24번)
    #   TODO: prev_session_id 컬럼을 지울 때 함께 지운다.
    # - 세션 등록 때 직전 세션(prev_session_id)을 찾는 데 쓴다. 반환값의 session_id가 직전 세션 id이다.
    # - 요약이 아직 없는 세션(진행 중, 요약 대기·실패·건너뜀)은 대상에서 빠진다. 없으면 None
    async def find_latest_session_summary(self, user_id: int) -> SessionSummary | None:
        query = (
            select(SessionSummary)
            .join(ChatSession, SessionSummary.session_id == ChatSession.id)
            .where(ChatSession.user_id == user_id)
            .order_by(SessionSummary.created_at.desc(), SessionSummary.id.desc())
            .limit(1)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 담당 관계
    # 21. 의사가 해당 환자의 담당인지 (세션 등록 때 1회 확인)
    # - memo_repository.exists_care_relation과 같은 쿼리 (종료되지 않은 관계만)
    async def exists_care_relation(self, doctor_id: int, patient_id: int) -> bool:
        query = (
            select(CareRelation.relation_id)
            .where(
                CareRelation.doctor_id == doctor_id,
                CareRelation.patient_id == patient_id,
                CareRelation.ended_at.is_(None)
            )
            .limit(1)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none() is not None


    # 세션 사후요약
    # 22. 사후요약 입력용: 세션 원문 전체(seq 순) + 메시지별 감정분석
    # - 감정분석은 사용자 메시지 1건당 1건이라는 전제로 LEFT JOIN한다. (AI 답변, 분석 전 메시지는 None)
    # - 1건이 넘게 붙으면 메시지가 중복되어 나오므로, 그 전제가 바뀌면 이 쿼리도 바꿔야 한다.
    async def find_messages_with_emotions(
        self, session_id: int
    ) -> list[tuple[Message, EmotionAnalysis | None]]:
        query = (
            select(Message, EmotionAnalysis)
            .outerjoin(EmotionAnalysis, EmotionAnalysis.message_id == Message.id)
            .where(Message.session_id == session_id)
            .order_by(Message.seq.asc())
        )
        result = await self.db.execute(query)
        return [(message, emotion) for message, emotion in result.all()]


    # 23. 사후요약 저장 (세션당 1건. 있으면 덮어쓰고, 없으면 새로 만든다)
    # - service가 세션 행을 잠근 상태에서 부르므로, 같은 세션의 요약을 동시에 두 번 만들지 않는다.
    # - fields는 session_summaries 컬럼명 그대로 (context_summary, mood_summary, topics, chief_complaint, findings)
    async def upsert_session_summary(self, session_id: int, **fields: Any) -> SessionSummary:
        for key in fields:
            if not hasattr(SessionSummary, key):
                raise AttributeError(f"session_summaries에 없는 컬럼: {key}")

        result = await self.db.execute(
            select(SessionSummary).where(SessionSummary.session_id == session_id)
        )
        summary = result.scalar_one_or_none()

        if summary is None:
            summary = SessionSummary(session_id=session_id, **fields)
            self.db.add(summary)
        else:
            for key, value in fields.items():
                setattr(summary, key, value)

        await self.db.flush()
        return summary


    # 23-1. 세션에 지정된 RAG 문서 id (session_documents)
    # - 빈 목록이면 지정된 문서가 없다는 뜻이다. 그때 검색 범위(전체 문서)는 service가 정한다.
    async def find_session_document_ids(self, session_id: int) -> list[int]:
        query = select(SessionDocument.document_id).where(SessionDocument.session_id == session_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 24. 세션 1건의 사후요약 -> 없으면 None
    async def find_session_summary(self, session_id: int) -> SessionSummary | None:
        query = select(SessionSummary).where(SessionSummary.session_id == session_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 24-1. 이전 세션 요약 top-k (상담 턴 프롬프트의 이전 맥락용) -> [(세션, 요약), ...] 최근 순
    # - session_summaries에는 user_id가 없어서 chat_sessions와 join한다.
    # - 조건: 같은 환자, 요약 완료(summary_status=READY), 이번 세션 제외
    #   + 요약이 이번 세션 시작(started_at) 전에 만들어진 것만 -> 세션 안에서는 목록이 바뀌지 않는다. (프롬프트 캐시에도 유리)
    #   놓친 세션(MISSED)·요약 대기/실패 세션은 요약이 없어서 자연스럽게 빠진다.
    # - 정렬: 배치 시간(scheduled_at) 최근 순, limit
    async def find_recent_session_summaries(
        self, user_id: int, exclude_session_id: int, created_before: datetime, limit: int
    ) -> list[tuple[ChatSession, SessionSummary]]:
        if limit <= 0:
            return []

        query = (
            select(ChatSession, SessionSummary)
            .join(SessionSummary, SessionSummary.session_id == ChatSession.id)
            .where(
                ChatSession.user_id == user_id,
                ChatSession.id != exclude_session_id,
                ChatSession.summary_status == ChatSessionSummaryStatus.READY,
                SessionSummary.created_at <= created_before,
            )
            .order_by(ChatSession.scheduled_at.desc().nulls_last(), ChatSession.id.desc())
            .limit(limit)
        )
        result = await self.db.execute(query)
        return [(session, summary) for session, summary in result.all()]


    # 위험분석 / 입력 검사
    # 25. 세션의 위험 감지 기록 + 감지된 메시지의 seq (프롬프트의 <risk_analysis>용)
    # - risk_events는 위험이 감지됐을 때만 생긴다. 이번 발화와 이전 발화를 seq로 구분할 수 있게 함께 돌려준다.
    # - origin=chat(AI 상담에서 감지된 것)만 대상으로 한다.
    async def find_session_risk_events(self, session_id: int) -> list[tuple[RiskEvent, int]]:
        query = (
            select(RiskEvent, Message.seq)
            .join(Message, RiskEvent.message_id == Message.id)
            .where(
                Message.session_id == session_id,
                RiskEvent.origin == RiskEventOrigin.CHAT,
            )
            .order_by(Message.seq.asc(), RiskEvent.id.asc())
        )
        result = await self.db.execute(query)
        return [(event, seq) for event, seq in result.all()]


    # 26. 메시지에 입력 검사(gate a: 사용자 발화 검사) 기록이 있는지
    # - 위험 감지가 없을 때 "검사했지만 감지 없음"과 "검사하지 않음"을 구분하는 데 쓴다.
    async def exists_input_guard_check(self, message_id: int) -> bool:
        query = select(
            exists().where(
                GuardCheck.message_id == message_id,
                GuardCheck.gate == GuardCheckGate.A,
            )
        )
        result = await self.db.execute(query)
        return bool(result.scalar())


    # 감정분석
    # 27. 사용자 메시지 1건의 감정분석 결과 저장
    # - 사용자 메시지 1건당 1건만 만든다. (22번 find_messages_with_emotions가 1건 전제로 LEFT JOIN)
    # - fields: emotion_analyses 컬럼명 그대로 (model_version, anger ~ hurt, dominant)
    async def create_emotion_analysis(self, message_id: int, **fields: Any) -> EmotionAnalysis:
        analysis = EmotionAnalysis(message_id=message_id, **fields)
        self.db.add(analysis)
        await self.db.flush()
        return analysis


    # 위험분석 (F6)
    # 28. 위험분석 문맥: 같은 세션에서 before_seq 앞의 메시지 limit개 (seq 내림차순)
    # - 반환: (role 값, content, created_at). 6시간 끊기는 service(build_context)가 한다.
    async def find_context_messages(
        self, session_id: int, before_seq: int, limit: int = 3
    ) -> list[tuple[str, str, datetime]]:
        query = (
            select(Message.role, Message.content, Message.created_at)
            .where(Message.session_id == session_id, Message.seq < before_seq)
            .order_by(Message.seq.desc())
            .limit(limit)
        )
        result = await self.db.execute(query)
        return [(MessageRole(role).value, content, created_at) for role, content, created_at in result.all()]


    # 29. 이 사용자의 규칙 하한 직접 발동(근거가 session이 아닌 것) 최근 시각 (since 이후, 없으면 None)
    async def find_last_floor_event_at(self, user_id: int, since: datetime) -> datetime | None:
        floor_why = RiskEvent.matched_terms["floor"].astext
        query = select(func.max(RiskEvent.created_at)).where(
            RiskEvent.user_id == user_id,
            RiskEvent.origin == RiskEventOrigin.CHAT,
            RiskEvent.created_at >= since,
            floor_why.is_not(None),
            floor_why != "session",
        )
        return (await self.db.execute(query)).scalar()


    # 30. 이 사용자의 high 최근 시각 (since 이후, 없으면 None)
    async def find_last_high_event_at(self, user_id: int, since: datetime) -> datetime | None:
        query = select(func.max(RiskEvent.created_at)).where(
            RiskEvent.user_id == user_id,
            RiskEvent.origin == RiskEventOrigin.CHAT,
            RiskEvent.level == RiskEventLevel.HIGH,
            RiskEvent.created_at >= since,
        )
        return (await self.db.execute(query)).scalar()


    # 31. 같은 사용자·같은 등급 위험에 붙은 알림성 대응(notify_doctor, review)의 최근 시각 (60분 묶기용)
    async def find_recent_notify_action(
        self, user_id: int, level: RiskEventLevel, since: datetime
    ) -> datetime | None:
        query = (
            select(func.max(RiskEventAction.created_at))
            .join(RiskEvent, RiskEventAction.risk_event_id == RiskEvent.id)
            .where(
                RiskEvent.user_id == user_id,
                RiskEvent.level == level,
                RiskEventAction.action.in_([RiskEventActionAction.NOTIFY_DOCTOR, RiskEventActionAction.REVIEW]),
                RiskEventAction.created_at >= since,
            )
        )
        return (await self.db.execute(query)).scalar()


    # 32. since 이후 같은 category 위험 기록 수 (is_repeated용, 이번 건은 아직 저장 전)
    async def count_recent_category(self, user_id: int, category: str, since: datetime) -> int:
        query = select(func.count(RiskEvent.id)).where(
            RiskEvent.user_id == user_id,
            RiskEvent.category == category,
            RiskEvent.created_at >= since,
        )
        return (await self.db.execute(query)).scalar_one()


    # 33. 환자의 담당 의사 id (종료되지 않은 관계, doctor_repository.care_patient_ids와 같은 조건)
    async def find_care_doctor_ids(self, patient_id: int) -> list[int]:
        query = select(CareRelation.doctor_id).where(
            CareRelation.patient_id == patient_id,
            CareRelation.ended_at.is_(None),
        )
        return list((await self.db.execute(query)).scalars().all())


    # 33-1. 같은 환자의 위험 저장을 줄 세운다 (트랜잭션이 끝나면 자동으로 풀림)
    # - "60분 묶기 확인 -> 알림 저장" 사이에 같은 환자의 다른 발화 저장이 끼어들지 못하게 한다.
    # - care_request_repository.lock_patient와 같은 두 정수 키 버전(int4, int4). 스케줄러의 단일 키 잠금과 겹치지 않는다.
    async def lock_user_risk(self, user_id: int) -> None:
        await self.db.execute(select(func.pg_advisory_xact_lock(RISK_EVENT_LOCK_KEY, user_id % 2_147_483_647)))


    # 34. 저장 (flush까지만, commit은 service)
    async def create_guard_check(self, **fields: Any) -> GuardCheck:
        return await self._add(GuardCheck(**fields))


    async def create_risk_event(self, **fields: Any) -> RiskEvent:
        return await self._add(RiskEvent(**fields))


    async def create_risk_event_action(self, **fields: Any) -> RiskEventAction:
        return await self._add(RiskEventAction(**fields))


    async def create_notifications(self, rows: list[dict]) -> None:
        if rows:
            self.db.add_all([Notification(**row) for row in rows])
            await self.db.flush()


    async def create_assessment_result(self, **fields: Any) -> AssessmentResult:
        return await self._add(AssessmentResult(**fields))


    async def _add(self, row):
        self.db.add(row)
        await self.db.flush()
        return row



# 주입 팩토리 메서드
def get_llm_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return LlmRepository(db)
