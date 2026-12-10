"""
마이룸 캐릭터 이름 변경 API 통합 테스트 (실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/myroom_api_test.py

흐름: 서버 시작(lifespan) -> 테스트 데이터 넣기 -> HTTP로 API 호출 -> DB 행 확인 -> 테스트 데이터 정리.
결과 출력·토큰·DB 조회 도우미는 doctor_api_test.py의 것을 같이 쓴다.
테스트 사용자를 지우면 캐릭터는 FK의 ON DELETE CASCADE로 같이 지워진다.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from sqlalchemy import text  # noqa: E402
from doctor_api_test import app, AsyncSessionLocal, results, check, token_for, scalar  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402


# 테스트 환자에게 기본 이름(마음이) 캐릭터를 만든다 (시드 데이터에는 캐릭터가 없다)
async def add_character(user_id: int) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(text(
            "insert into characters (user_id, name, dirtiness, hunger, level, exp, "
            "created_at, dirtiness_updated_at, hunger_updated_at) "
            "values (:u, '마음이', 0, 0, 1, 0, now(), now(), now())"
        ), {"u": user_id})
        await db.commit()


async def run(c: httpx.AsyncClient, users: dict) -> None:
    p1, p2 = users["p1"], users["p2"]
    P1 = {"access_token": token_for(p1)}
    P2 = {"access_token": token_for(p2)}
    await add_character(p1.id)

    async def call(method, path, body=None, cookies=P1):
        r = await c.request(method, path, cookies=cookies, json=body)
        return r.status_code, r.json().get("data")

    # ===== 권한 =====
    r = await c.put("/myroom/character/name", json={"name": "콩이"})
    check("권한: 쿠키 없음 -> 401", r.status_code == 401, r.status_code)

    # ===== 변경 =====
    s, d = await call("PUT", "/myroom/character/name", {"name": "  콩이  "})
    check("변경: 200, 앞뒤 공백을 지운 이름 응답", s == 200 and d["name"] == "콩이", d)
    name = await scalar("select name from characters where user_id = :u", u=p1.id)
    check("DB: 캐릭터 이름 저장", name == "콩이", name)

    s, d = await call("GET", "/myroom/character")
    check("조회: 바뀐 이름", s == 200 and d["name"] == "콩이", d)

    s, _ = await call("PUT", "/myroom/character/name", {"name": "가나다라마바사아"})
    check("변경: 8자 -> 200", s == 200, s)

    # ===== 검증 =====
    s, _ = await call("PUT", "/myroom/character/name", {"name": "가나다라마바사아자"})
    check("검증: 9자 -> 422", s == 422, s)
    s, _ = await call("PUT", "/myroom/character/name", {"name": "   "})
    check("검증: 공백만 -> 422", s == 422, s)
    name = await scalar("select name from characters where user_id = :u", u=p1.id)
    check("DB: 실패한 요청은 이름을 바꾸지 않음", name == "가나다라마바사아", name)

    # ===== 캐릭터 없음 =====
    s, _ = await call("PUT", "/myroom/character/name", {"name": "콩이"}, cookies=P2)
    check("캐릭터 없는 회원 -> 404", s == 404, s)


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
