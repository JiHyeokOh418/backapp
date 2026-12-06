"""
알림 목록·읽음 처리 API 통합 테스트 (실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/notification_api_test.py

흐름: 서버 시작(lifespan) -> 테스트 데이터 넣기 -> HTTP로 API 호출 -> DB 행 확인 -> 테스트 데이터 정리.
알림은 사용자와 함께 CASCADE로 지워진다. 결과 출력·토큰·DB 조회 도우미는 doctor_api_test.py의 것을 같이 쓴다.
"""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from doctor_api_test import app, AsyncSessionLocal, KST, results, check, token_for, scalar  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402
from app.models.notification_model import Notification  # noqa: E402


# p1: 일반·일정·위기·연결 끊긴 일정·예약 알림 / p2: 알림 1건
async def seed_notifications(users: dict) -> tuple[dict[str, int], int]:
    p1, p2 = users["p1"], users["p2"]
    now = datetime.now(KST)
    schedule_id = await scalar("select schedule_id from schedules where user_id = :p and schedule_type = 'notice'", p=p1.id)

    rows = {
        "system": Notification(user_id=p1.id, notification_type="system", title="[TEST] 일반", created_at=now - timedelta(hours=4)),
        "schedule": Notification(user_id=p1.id, notification_type="schedule", title="[TEST] 일정", content="내일 일정",
                                 schedule_id=schedule_id, created_at=now - timedelta(hours=3)),
        "crisis": Notification(user_id=p1.id, notification_type="crisis", title="[TEST] 위기", created_at=now - timedelta(hours=2)),
        "broken": Notification(user_id=p1.id, notification_type="schedule", title="[TEST] 끊긴 일정", schedule_id=None,
                               created_at=now - timedelta(hours=1), read_at=now - timedelta(minutes=30)),
        "appointment": Notification(user_id=p1.id, notification_type="appointment", title="[TEST] 예약",
                                    created_at=now - timedelta(hours=1)),  # broken과 같은 시각 -> id 큰 것 먼저
        "other": Notification(user_id=p2.id, notification_type="system", title="[TEST] 다른 사람", created_at=now),
    }
    async with AsyncSessionLocal() as db:
        for row in rows.values():  # 순서대로 넣어 id 순서를 고정한다
            db.add(row)
            await db.flush()
        await db.commit()
        return {key: row.notification_id for key, row in rows.items()}, schedule_id


async def run(c: httpx.AsyncClient, users: dict) -> None:
    ids, schedule_id = await seed_notifications(users)
    P1 = {"access_token": token_for(users["p1"])}

    async def call(method, path, cookies=P1, **params):
        r = await c.request(method, path, cookies=cookies, params=params)
        return r.status_code, r.json().get("data")

    # ===== 권한 =====
    r = await c.get("/notifications")
    check("권한: 쿠키 없음 -> 401", r.status_code == 401, r.status_code)

    # ===== 목록 =====
    s, d = await call("GET", "/notifications")
    items = d["items"]
    order = [x["notificationId"] for x in items]
    check("목록: 위기 알림·다른 사람 알림 없음, 4건", s == 200 and d["totalCount"] == 4
          and ids["crisis"] not in order and ids["other"] not in order, d)
    check("목록: createdAt 내림차순, 같은 시각이면 id 큰 것 먼저",
          order == [ids["appointment"], ids["broken"], ids["schedule"], ids["system"]], order)
    by_id = {x["notificationId"]: x for x in items}
    sched = by_id[ids["schedule"]]["schedule"]
    check("목록: 일정 알림에 일정 정보", sched and sched["scheduleId"] == schedule_id
          and sched["title"] == "병원 휴진 안내" and sched["startAt"].endswith("+09:00"), sched)
    check("목록: 연결 끊긴 일정 알림·일반 알림은 schedule null",
          by_id[ids["broken"]]["schedule"] is None and by_id[ids["system"]]["schedule"] is None, by_id[ids["broken"]])
    check("목록: unreadCount = 위기 뺀 안 읽은 수 3", d["unreadCount"] == 3, d["unreadCount"])
    check("목록: 조회만으로는 읽음 처리 안 됨", by_id[ids["system"]]["readAt"] is None, by_id[ids["system"]])

    s, d = await call("GET", "/notifications", offset=1, limit=2)
    check("페이지: offset 1, limit 2 -> 2건, totalCount 4, totalPages 2, unreadCount 3",
          s == 200 and [x["notificationId"] for x in d["items"]] == [ids["broken"], ids["schedule"]]
          and (d["totalCount"], d["totalPages"], d["unreadCount"]) == (4, 2, 3), d)
    s, _ = await call("GET", "/notifications", limit=101)
    check("페이지: limit 101 -> 422", s == 422, s)

    # ===== 읽음 처리 =====
    s, d = await call("POST", f"/notifications/{ids['schedule']}/read")
    first_read = d and d["readAt"]
    check("읽음: readAt 채워짐, 일정 정보 그대로", s == 200 and first_read and d["schedule"]["scheduleId"] == schedule_id, d)
    s, d = await call("GET", "/notifications")
    check("읽음 후: unreadCount 3 -> 2", d["unreadCount"] == 2, d["unreadCount"])

    await asyncio.sleep(0.01)
    s, d = await call("POST", f"/notifications/{ids['schedule']}/read")
    check("두 번 읽음: readAt 처음 값 그대로", s == 200 and d["readAt"] == first_read, (first_read, d and d["readAt"]))
    s, d = await call("POST", f"/notifications/{ids['broken']}/read")
    check("이미 읽은 알림: 시드의 readAt 보존 (30분 전)", s == 200 and d["readAt"] < first_read, d)

    for name, nid in {"다른 사용자 알림": ids["other"], "위기 알림": ids["crisis"], "없는 id": 999999999}.items():
        s, _ = await call("POST", f"/notifications/{nid}/read")
        check(f"읽음: {name} -> 404", s == 404, s)
    n = await scalar("select count(*) from notifications where notification_id in (:a, :b) and read_at is null",
                     a=ids["other"], b=ids["crisis"])
    check("DB: 거절된 알림은 안 읽음 그대로", n == 2, n)

    # ===== 모두 읽음 (2-6) =====
    s, d = await call("GET", "/notifications")
    before_unread = d["unreadCount"]
    s, d = await call("POST", "/notifications/read-all")
    check("모두 읽음: updatedCount = 처리 전 안 읽은 수, unreadCount 0",
          s == 200 and d == {"updatedCount": before_unread, "unreadCount": 0} and before_unread > 0, (before_unread, d))
    n = await scalar("select count(*) from notifications where notification_id in (:a, :b) and read_at is null",
                     a=ids["other"], b=ids["crisis"])
    check("모두 읽음: 위기 알림·다른 사람 알림은 안 읽음 그대로", n == 2, n)
    s, d = await call("POST", f"/notifications/{ids['schedule']}/read")
    check("모두 읽음: 이미 읽은 알림은 처음 readAt 보존", d and d["readAt"] == first_read, d)
    s, d = await call("POST", "/notifications/read-all")
    check("모두 읽음: 두 번째는 updatedCount 0", s == 200 and d == {"updatedCount": 0, "unreadCount": 0}, d)
    s, d = await call("GET", "/notifications")
    check("목록(2-3): requestId·appointmentId 필드 있음 (연결 없으면 null)",
          all("requestId" in x and "appointmentId" in x for x in d["items"])
          and by_id[ids["system"]]["requestId"] is None, d["items"][:1])


async def main() -> int:
    async with app.router.lifespan_context(app):
        async with AsyncSessionLocal() as db:
            await seed_module.reset(db)
            users = await seed_module.seed(db)
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                await run(client, users)
        except Exception as e:  # 테스트 코드 자체가 깨져도 정리는 한다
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
