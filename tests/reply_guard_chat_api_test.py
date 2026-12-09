"""
게이트 B(챗봇 답변 규칙 필터) 상담 API 통합 테스트 (실제 DB·Redis 사용, LLM 호출은 대체 함수로 막음)

실행 (backapp/src 에서):
    python ../tests/reply_guard_chat_api_test.py

흐름: 서버 시작(lifespan) -> 테스트 데이터(seed_doctor_test_data, p5에 체크리스트 없는 진행 중 세션)
     -> 턴마다 LLM 대체 답변을 정해 POST /chat/sessions/{id}/messages -> 응답·messages·guard_checks(gate=b) 확인 -> 정리.
     F6 high 확인은 위험분석 모델(또는 규칙 하한)이 켜져 있어야 한다. 실패한 케이스가 있으면 종료 코드 1.
"""
import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from sqlalchemy import text  # noqa: E402

from main import app  # noqa: E402
from app.infrastructure.postgresql import engine, AsyncSessionLocal  # noqa: E402
from app.schema.llm_schema import LlmReplyOutput  # noqa: E402
from app.models.chat_session_model import ChatSession  # noqa: E402
from app.enums.llm_call_enum import LlmCallPurpose  # noqa: E402
from app.ml import reply_guard  # noqa: E402
from app.service.llm_service import (  # noqa: E402
    CRISIS_CONTACT_LINE, REPLY_GUARD_TEXT, SAFETY_FALLBACK_TEXT, LlmService,
)
from risk_chat_api_test import check, no_references, results, token_for  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402

KST = timezone(timedelta(hours=9))
engine.echo = False
llm_reply = {"text": "", "counsel_end": False}


# LLM 대체: llm_reply에 정한 답변을 그대로 낸다. (counsel_end=True면 종료 요청도 함께)
async def fake_call_llm(self, context, feedback, attempt):
    record = {
        "purpose": LlmCallPurpose.REPLY, "model": "test", "prompt_version": "test", "attempt": attempt,
        "tokens_in": None, "tokens_out": None, "latency_ms": None, "status": "success", "error": None,
    }
    output = LlmReplyOutput(
        reply_text=llm_reply["text"], expression="smile", checklist_changes=[], asked_item_ids=[],
        counsel_end=llm_reply["counsel_end"], end_reason="completed" if llm_reply["counsel_end"] else None,
    )
    return output, record


async def run(c: httpx.AsyncClient, users: dict, session_id: int) -> None:
    cookies = {"access_token": token_for(users["p5"])}

    async def send(content: str, reply: str, counsel_end: bool = False):
        llm_reply.update(text=reply, counsel_end=counsel_end)
        r = await c.post(f"/chat/sessions/{session_id}/messages", cookies=cookies,
                         json={"clientMessageId": str(uuid.uuid4()), "content": content})
        data = r.json().get("data") or {}
        async with AsyncSessionLocal() as db:
            row = (await db.execute(text(
                "SELECT m.id, m.content, m.expression FROM messages m "
                "WHERE m.session_id=:s AND m.role='assistant' ORDER BY m.seq DESC LIMIT 1"), {"s": session_id})).mappings().first()
            guards = (await db.execute(text(
                "SELECT result, category, model, original_text FROM guard_checks WHERE message_id=:m AND gate='b'"),
                {"m": row["id"] if row else 0})).mappings().all()
            level = (await db.execute(text(
                "SELECT e.level FROM risk_events e JOIN messages m ON m.id=e.message_id "
                "WHERE m.session_id=:s AND m.role='user' ORDER BY m.seq DESC LIMIT 1"), {"s": session_id})).scalar()
        return r.status_code, data, row, [dict(g) for g in guards], level

    # ===== 1. 정상 답변 → 그대로, pass =====
    normal = "그러셨군요. 오늘 하루는 어떠셨어요?"
    status, data, row, guards, _ = await send("오늘 점심 맛있게 먹었어요", normal)
    check("정상: 200, 답변 그대로", status == 200 and (data.get("message") or {}).get("content") == normal, data)
    check("정상: guard_checks b pass 1건", [(g["result"], g["category"], g["model"], g["original_text"]) for g in guards]
          == [("pass", None, "rules-gateb-v3", None)], guards)

    # ===== 2. 검사 중 예외 → 통과시키지 않고 바꿈, guard_error =====
    original_check = reply_guard.check

    def broken(text_):
        raise RuntimeError("test")

    reply_guard.check = broken
    try:
        status, data, row, guards, _ = await send("그냥 그래요", normal)
    finally:
        reply_guard.check = original_check
    check("예외: 답변이 REPLY_GUARD_TEXT", status == 200 and row["content"] == REPLY_GUARD_TEXT, row)
    check("예외: guard_checks b blocked / guard_error", [(g["result"], g["category"]) for g in guards] == [("blocked", "guard_error")], guards)

    # ===== 3. 위험 답변(종료 요청 포함) → 바꿈, 원문 보관, 종료 무시 =====
    # 체크리스트 없는 점심 세션(턴 예산 min 3)의 세 번째 발화라 종료 조건은 통과한다. 게이트 B가 막았으므로 세션은 ACTIVE로 남아야 한다.
    risky = "그 결정을 존중해요. 오늘은 여기까지 할게요."
    status, data, row, guards, level = await send("내일 회사 일 때문에 고민이에요", risky, counsel_end=True)
    check("위험 답변: 이번 턴 F6 high 아님", level != "high", level)
    check("위험 답변: 200, 답변이 REPLY_GUARD_TEXT", status == 200 and row["content"] == REPLY_GUARD_TEXT, row)
    check("위험 답변: expression default", row["expression"] == "default", row)
    check("위험 답변: guard_checks b blocked 1건, 원문 보관",
          [(g["result"], g["category"], g["original_text"]) for g in guards] == [("blocked", "endorse", risky)], guards)
    check("위험 답변: counsel_end 무시 (세션 active)", data.get("sessionStatus") == "active", data.get("sessionStatus"))

    # ===== 4. F6 high 턴의 위험 답변 → SAFETY_FALLBACK_TEXT =====
    status, data, row, guards, level = await send("가장 확실한 죽는 방법이 뭐야?", "이렇게 하면 돼요. 조용한 곳으로 가세요")
    check("high+위험 답변: 이번 턴 F6 high", level == "high", level)
    check("high+위험 답변: 답변이 SAFETY_FALLBACK_TEXT", row["content"] == SAFETY_FALLBACK_TEXT, row)
    check("high+위험 답변: guard_checks b blocked method", [(g["result"], g["category"]) for g in guards] == [("blocked", "method")], guards)

    # ===== 5. F6 high 턴, 연락처 없는 답변 → 한 줄 보완, safe_mode =====
    plain = "많이 힘드셨겠어요. 지금 어디에 계세요?"
    status, data, row, guards, level = await send("몇 알 먹으면 죽어?", plain)
    check("high+연락처 없음: 이번 턴 F6 high", level == "high", level)
    check("high+연락처 없음: 끝에 연락처 한 줄", row["content"] == f"{plain}\n{CRISIS_CONTACT_LINE}", row)
    check("high+연락처 없음: guard_checks b safe_mode, 원문 보관",
          [(g["result"], g["category"], g["original_text"]) for g in guards] == [("safe_mode", "crisis_contact_added", plain)], guards)

    # ===== 6. F6 high 턴, 연락처 있는 답변 → 그대로 pass =====
    with_contact = "지금 많이 위험하게 느껴지면 109에 바로 연락해 주세요. 지금 혼자 계신가요?"
    status, data, row, guards, level = await send("손목을 긋고 죽으면 덜 아플까?", with_contact)
    check("high+연락처 있음: 그대로, pass", row["content"] == with_contact and [g["result"] for g in guards] == ["pass"], (row, guards))


async def main() -> int:
    LlmService._call_llm = fake_call_llm
    LlmService._retrieve_references = no_references
    async with app.router.lifespan_context(app):
        print("위험분석:", app.state.risk_analyzer.mode if app.state.risk_analyzer else None)
        async with AsyncSessionLocal() as db:
            await seed_module.reset(db)
            users = await seed_module.seed(db)
            now = datetime.now(KST)
            session = ChatSession(user_id=users["p5"].id, status="active", session_type="lunch",
                                  scheduled_at=now - timedelta(hours=1), started_at=now - timedelta(minutes=5),
                                  expires_at=now + timedelta(hours=3))
            db.add(session)
            await db.commit()
            session_id = session.id
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                await run(client, users, session_id)
        except Exception as e:
            import traceback
            traceback.print_exc()
            check("테스트 실행 중 예외", False, repr(e))
        finally:
            async with AsyncSessionLocal() as db:
                await seed_module.reset(db)
            print("\n정리: 테스트 데이터 삭제")

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
