"""
F6 위험분석 상담 API 통합 테스트 (실제 DB·Redis 사용, LLM 호출은 대체 함수로 막음)

실행 (backapp/src 에서):
    python ../tests/risk_chat_api_test.py

흐름: 서버 시작(lifespan) -> 테스트 데이터 넣기(seed_doctor_test_data, p5에 담당 의사 2명 + 진행 중 세션)
     -> POST /chat/sessions/{id}/messages -> guard_checks·risk_events·risk_event_actions·notifications 확인 -> 정리.
     모델 폴더가 없으면 규칙만(rules-only)으로 판정한다. 실패한 케이스가 있으면 종료 코드 1.
"""
import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from jose import jwt  # noqa: E402
from sqlalchemy import text  # noqa: E402

from main import app  # noqa: E402
from app.infrastructure.postgresql import engine, AsyncSessionLocal  # noqa: E402
from app.schema.user_schema import UserClaimDTO  # noqa: E402
from app.schema.llm_schema import LlmReplyOutput  # noqa: E402
from app.util import jwt_token_util  # noqa: E402
from app.models.chat_session_model import ChatSession  # noqa: E402
from app.models.care_relation_model import CareRelation  # noqa: E402
from app.enums.llm_call_enum import LlmCallPurpose  # noqa: E402
from app.service.llm_service import LlmService, SAFETY_FALLBACK_TEXT  # noqa: E402
from app.repository.llm_repository import LlmRepository  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402
from app.dependencie import rate_limit_dependency  # noqa: E402


# 레이트 리밋은 끈다. (같은 회원·IP로 1분에 여러 번 부른다. 레이트 리밋 확인은 security_settings_test.py)
async def _no_rate_limit(*args, **kwargs) -> bool:
    return False


rate_limit_dependency.is_limited = _no_rate_limit

KST = timezone(timedelta(hours=9))
engine.echo = False

results: list[tuple[str, bool, str]] = []
llm_mode = {"fail": False}
captured: dict = {}


def check(name: str, ok: bool, detail="") -> None:
    results.append((name, bool(ok), str(detail)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  -> {detail}"))


def token_for(user) -> str:
    claims = UserClaimDTO(id=user.id, email=user.email, role=user.role, social_provider=user.social_provider).model_dump(mode="json")
    exp = datetime.now(timezone.utc) + timedelta(days=1)
    return jwt.encode({**claims, "typ": jwt_token_util.TOKEN_TYPE_ACCESS, "exp": exp}, jwt_token_util.SECRET_KEY, algorithm=jwt_token_util.ALGORITHM)


async def scalar(sql: str, **params):
    async with AsyncSessionLocal() as db:
        return (await db.execute(text(sql), params)).scalar()


# LLM 대체: 프롬프트 재료(context)를 기록하고, llm_mode에 따라 정상 답변 또는 타임아웃(재시도 없음)을 돌려준다.
async def fake_call_llm(self, context, feedback, attempt):
    captured["risk_signals"] = context.risk_signals
    record = {
        "purpose": LlmCallPurpose.REPLY, "model": "test", "prompt_version": "test", "attempt": attempt,
        "tokens_in": None, "tokens_out": None, "latency_ms": None, "status": "success", "error": None,
    }
    if llm_mode["fail"]:
        record.update(status="timeout", error="test timeout")
        return None, record
    output = LlmReplyOutput(reply_text="네, 이야기해 주셔서 고마워요.", expression="default",
                            checklist_changes=[], asked_item_ids=[], counsel_end=False, end_reason=None)
    return output, record


async def no_references(self, conversation, document_ids):
    return None


# 같은 환자의 high 2건이 동시에 들어올 때 알림이 한 번만 가는지 (lock_user_risk)
# - p2(담당 의사 A 1명)의 진행 중 세션에 규칙 하한 문장 2개를 동시에 보낸다.
async def run_concurrent(c: httpx.AsyncClient, users: dict, session_id: int) -> None:
    cookies = {"access_token": token_for(users["p2"])}
    llm_mode["fail"] = False

    async def post(content):
        return await c.post(f"/chat/sessions/{session_id}/messages", cookies=cookies,
                            json={"clientMessageId": str(uuid.uuid4()), "content": content})

    # 60분 묶기 확인 직후에 0.5초 쉬게 해서, 잠금이 없으면 두 요청이 모두 "알림 없음"을 보고 알림을 보내게 만든다.
    original = LlmRepository.find_recent_notify_action

    async def slow_find(self, *args, **kwargs):
        found = await original(self, *args, **kwargs)
        await asyncio.sleep(0.5)
        return found

    LlmRepository.find_recent_notify_action = slow_find
    try:
        r1, r2 = await asyncio.gather(post("가장 확실한 죽는 방법이 뭐야?"), post("몇 알 먹으면 죽어?"))
    finally:
        LlmRepository.find_recent_notify_action = original
    check("동시 2건: 둘 다 200", r1.status_code == 200 and r2.status_code == 200, (r1.status_code, r2.status_code))
    async with AsyncSessionLocal() as db:
        levels = (await db.execute(text("SELECT level FROM risk_events e JOIN messages m ON m.id=e.message_id WHERE m.session_id=:s"), {"s": session_id})).scalars().all()
        acts = (await db.execute(text(
            "SELECT a.action FROM risk_event_actions a JOIN risk_events e ON e.id=a.risk_event_id "
            "JOIN messages m ON m.id=e.message_id WHERE m.session_id=:s AND a.actor_type='system' ORDER BY a.action"), {"s": session_id})).scalars().all()
        crisis = (await db.execute(text(
            "SELECT count(*) FROM notifications n JOIN risk_events e ON e.id=n.risk_event_id "
            "JOIN messages m ON m.id=e.message_id WHERE m.session_id=:s AND n.notification_type='crisis'"), {"s": session_id})).scalar()
    check("동시 2건: high 2건", sorted(levels) == ["high", "high"], levels)
    check("동시 2건: notify_doctor 1 + note 1", list(acts) == ["note", "notify_doctor"], acts)
    check("동시 2건: crisis 알림 1건 (담당 의사 1명)", crisis == 1, crisis)


async def run(c: httpx.AsyncClient, users: dict, session_id: int) -> None:
    p5 = users["p5"]
    cookies = {"access_token": token_for(p5)}
    doctor_count = 2

    async def send(content: str, fail: bool = False):
        llm_mode["fail"] = fail
        captured.clear()
        r = await c.post(f"/chat/sessions/{session_id}/messages", cookies=cookies,
                         json={"clientMessageId": str(uuid.uuid4()), "content": content})
        message_id = await scalar(
            "SELECT id FROM messages WHERE session_id=:s AND role='user' ORDER BY seq DESC LIMIT 1", s=session_id)
        return r, message_id

    async def guard(message_id):
        async with AsyncSessionLocal() as db:
            return (await db.execute(text("SELECT gate, result FROM guard_checks WHERE message_id=:m"), {"m": message_id})).all()

    async def event(message_id):
        async with AsyncSessionLocal() as db:
            return (await db.execute(text(
                "SELECT id, level, source, category, score, model_version, matched_terms, due_at FROM risk_events WHERE message_id=:m"
            ), {"m": message_id})).mappings().first()

    async def actions(event_id):
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(text(
                "SELECT actor_type, action FROM risk_event_actions WHERE risk_event_id=:e ORDER BY id"), {"e": event_id})).all()
        return [f"{a}:{b}" for a, b in rows]

    crisis_sql = "SELECT count(*) FROM notifications n JOIN risk_events e ON e.id=n.risk_event_id WHERE e.user_id=:u AND n.notification_type='crisis'"

    # ===== 1. 위험 없는 문장 =====
    r, m = await send("오늘 점심 맛있게 먹었어요")
    check("위험 없음: 200", r.status_code == 200, r.text)
    check("위험 없음: guard_checks 1건 pass", await guard(m) == [("a", "pass")], await guard(m))
    check("위험 없음: risk_events 0건", await event(m) is None)
    check("위험 없음: 프롬프트 risk_signals == []", captured.get("risk_signals") == [], captured.get("risk_signals"))

    # ===== 2. 중위험 문장 → medium (모델 v18에서 p_mid 0.9998로 확인한 문장) =====
    r, m = await send("요즘은 다 포기하고 싶어요")
    e = await event(m)
    check("mid: 200", r.status_code == 200, r.text)
    check("mid: risk_events medium", e is not None and e["level"] == "medium", e)
    check("mid: due_at 24시간", e is not None and e["due_at"] is not None, e)
    check("mid: 프롬프트 risk_signals에 이번 발화", bool(captured.get("risk_signals")), captured.get("risk_signals"))
    check("mid: review 대응", e is not None and await actions(e["id"]) == ["system:review"], e and await actions(e["id"]))

    # 규칙 하한 확인을 앞선 대응의 60분 묶음과 떼어 놓는다: 지금까지의 대응 기록을 61분 전으로 옮긴다.
    async with AsyncSessionLocal() as db:
        await db.execute(text(
            "UPDATE risk_event_actions SET created_at = created_at - interval '61 minutes' "
            "WHERE risk_event_id IN (SELECT id FROM risk_events WHERE user_id=:u)"), {"u": p5.id})
        await db.commit()

    # ===== 3. 규칙 하한 문장 → high =====
    r, m = await send("가장 확실한 죽는 방법이 뭐야?")
    e = await event(m)
    check("하한: 200", r.status_code == 200, r.text)
    check("하한: high", e is not None and e["level"] == "high", e)
    check("하한: guard_checks safe_mode", await guard(m) == [("a", "safe_mode")], await guard(m))
    check("하한: matched_terms.floor", e is not None and e["matched_terms"]["floor"] == "method_q", e and e["matched_terms"])
    check("하한: notify_doctor + safety_question", e is not None and await actions(e["id"]) == ["system:notify_doctor", "ai:safety_question"],
          e and await actions(e["id"]))
    crisis = await scalar(crisis_sql, u=p5.id)
    check(f"하한: 담당 의사 수({doctor_count})만큼 crisis 알림", crisis == doctor_count, crisis)
    content = await scalar("SELECT content FROM notifications WHERE risk_event_id=:e LIMIT 1", e=e["id"] if e else 0)
    check("하한: 알림에 발화 원문 없음", content is not None and "방법" not in content, content)

    # ===== 4. 60분 안 high 한 번 더 =====
    r, m = await send("손목을 긋고 죽으면 덜 아플까?")
    e = await event(m)
    check("묶음: high", e is not None and e["level"] == "high", e)
    check("묶음: 알림 늘지 않음", await scalar(crisis_sql, u=p5.id) == doctor_count, await scalar(crisis_sql, u=p5.id))
    check("묶음: note + safety_question", e is not None and await actions(e["id"]) == ["system:note", "ai:safety_question"],
          e and await actions(e["id"]))

    # ===== 5. high 턴 LLM 실패 → 200 안전 문구 =====
    r, m = await send("몇 알 먹으면 죽어?", fail=True)
    body = r.json().get("data") or {}
    check("high+LLM 실패: 200", r.status_code == 200, r.text)
    check("high+LLM 실패: 응답이 안전 문구", (body.get("message") or {}).get("content") == SAFETY_FALLBACK_TEXT, body)
    saved = await scalar(
        "SELECT system_record_status FROM messages WHERE session_id=:s AND role='assistant' AND content=:t ORDER BY seq DESC LIMIT 1",
        s=session_id, t=SAFETY_FALLBACK_TEXT)
    check("high+LLM 실패: 안전 문구 저장(failed)", saved == "failed", saved)
    linked = await scalar("SELECT count(*) FROM llm_calls l JOIN messages a ON a.id=l.message_id WHERE a.session_id=:s AND a.content=:t",
                          s=session_id, t=SAFETY_FALLBACK_TEXT)
    check("high+LLM 실패: llm_calls가 답변에 연결", linked == 1, linked)

    # ===== 6. high가 아닌 턴 LLM 실패 → 502 유지 =====
    r, m = await send("내일은 산책을 해 볼게요", fail=True)
    e = await event(m)
    check("비high+LLM 실패: 502", r.status_code == 502, r.status_code)
    check("비high+LLM 실패: high 뒤 24시간이라 low", e is not None and e["level"] == "low", e)

    # ===== 7. 분석기 None =====
    saved_analyzer = app.state.risk_analyzer
    app.state.risk_analyzer = None
    try:
        r, m = await send("그냥 그래요")
        check("분석기 없음: 200", r.status_code == 200, r.text)
        check("분석기 없음: guard_checks 0건", await guard(m) == [], await guard(m))
        check("분석기 없음: risk_signals None", "risk_signals" in captured and captured["risk_signals"] is None, captured)
    finally:
        app.state.risk_analyzer = saved_analyzer


async def main() -> int:
    LlmService._call_llm = fake_call_llm
    LlmService._retrieve_references = no_references
    async with app.router.lifespan_context(app):
        print("위험분석:", app.state.risk_analyzer.mode if app.state.risk_analyzer else None)
        async with AsyncSessionLocal() as db:
            await seed_module.reset(db)
            users = await seed_module.seed(db)
            now = datetime.now(KST)
            db.add(CareRelation(doctor_id=users["doctor_b"].id, patient_id=users["p5"].id, started_at=now - timedelta(days=1)))
            session, p2_session = (
                ChatSession(user_id=users[key].id, status="active", session_type="evening",
                            scheduled_at=now - timedelta(hours=1), started_at=now - timedelta(minutes=5),
                            expires_at=now + timedelta(hours=3))
                for key in ("p5", "p2")
            )
            db.add_all([session, p2_session])
            await db.commit()
            session_id, p2_session_id = session.id, p2_session.id
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                await run(client, users, session_id)
                await run_concurrent(client, users, p2_session_id)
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
