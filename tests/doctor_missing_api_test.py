"""
의사 웹 빈 API 통합 테스트 (실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/doctor_missing_api_test.py

흐름: 서버 시작(lifespan) -> 테스트 데이터 넣기(seed_doctor_test_data) + 이 테스트용 행 추가 -> HTTP로 API 호출
     -> 테스트 데이터 정리. 실패한 케이스가 있으면 종료 코드 1.
"""
import asyncio
import sys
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
from app.util import jwt_token_util  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402
from app.dependencie import rate_limit_dependency  # noqa: E402


# 레이트 리밋은 끈다.
async def _no_rate_limit(*args, **kwargs) -> bool:
    return False


rate_limit_dependency.is_limited = _no_rate_limit

KST = timezone(timedelta(hours=9))
engine.echo = False

results: list[tuple[str, bool, str]] = []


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


async def execute(sql: str, **params) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(text(sql), params)
        await db.commit()


async def run(c: httpx.AsyncClient, users: dict) -> None:
    A = {"access_token": token_for(users["doctor_a"])}
    today = datetime.now(KST).date()

    async def get(path, cookies=A, **params):
        r = await c.get(path, cookies=cookies, params=params)
        return r.status_code, r.json().get("data") if r.headers.get("content-type", "").startswith("application/json") else None

    # ===== 1. A: 환자 요약에 성별·생년월일 =====
    s, d = await get("/doctor/appointments", date=today.isoformat())
    p1 = next((a["patient"] for a in d or [] if a["patient"]["id"] == users["p1"].id), None)
    check("1 A 예약 patient에 gender·birthDate", s == 200 and p1 and p1["gender"] == "male" and p1["birthDate"] == "1998-05-14", (s, p1))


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
