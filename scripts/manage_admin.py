"""
관리자 지정 / 해제 / 목록 (DB 툴에서 손으로 고치지 않기 위한 스크립트)

실행 (backapp/src 에서, 서버와 같은 .env 설정으로 연결된다):
    python ../scripts/manage_admin.py list
    python ../scripts/manage_admin.py add <이메일 또는 회원 id>
    python ../scripts/manage_admin.py remove <이메일 또는 회원 id>

- 관리자 여부는 admins 테이블로만 정한다. users.role은 바꾸지 않는다. (role에 admin 값은 없다)
- 없는 회원·탈퇴 회원·이미 관리자(add)·관리자 아님(remove)이면 바꾸지 않고 안내만 한다.
- 같은 이메일의 회원이 여럿이면(제공처가 다름) 목록을 보여 주고 회원 id로 다시 실행하게 한다.
- 해제하면 그 회원의 웹 세션을 끊는다. (앱 세션은 그대로)
- 처리 기록은 member_action_logs에 남기지 않는다. (처리자 회원이 없고, 대상·처리 종류에 관리자 지정이 없다) -> 로그와 화면 출력만
"""
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

import app.models  # noqa: E402,F401  (모든 모델 등록)
from app.infrastructure.postgresql import engine, AsyncSessionLocal  # noqa: E402
from app.infrastructure.redis import redis_client  # noqa: E402
from app.models.user_model import User  # noqa: E402
from app.models.admin_model import Admin  # noqa: E402
from app.repository.redis_repository import RedisRepository  # noqa: E402
from app.service.auth_service import AuthService, OAUTH_CLIENT_WEB  # noqa: E402

logger = logging.getLogger("manage_admin")
USAGE = "사용법: python ../scripts/manage_admin.py list | add <이메일|회원 id> | remove <이메일|회원 id>"


def _describe(user: User) -> str:
    return f"id={user.id} email={user.email} 제공처={user.social_provider.value} role={user.role.value}"


# 이메일 또는 회원 id -> 탈퇴하지 않은 회원 1명 (못 정하면 안내를 출력하고 None)
async def find_target(db, key: str) -> User | None:
    query = select(User).where(User.id == int(key)) if key.isdigit() else select(User).where(User.email == key)
    users = (await db.execute(query)).scalars().all()

    if not users:
        print(f"회원이 없습니다: {key}")
        return None

    active = [u for u in users if u.deleted_at is None]
    if not active:
        print(f"탈퇴한 회원입니다: {key}")
        return None

    if len(active) > 1:
        print(f"이메일이 같은 회원이 {len(active)}명입니다. 회원 id로 다시 실행하세요.")
        for u in active:
            print(f"  {_describe(u)}")
        return None

    return active[0]


async def list_admins(db) -> int:
    rows = (await db.execute(select(Admin, User).join(User, User.id == Admin.user_id).order_by(Admin.id))).all()
    print(f"관리자 {len(rows)}명")
    for admin, user in rows:
        withdrawn = " (탈퇴)" if user.deleted_at else ""
        print(f"  admin_id={admin.id} {_describe(user)} 지정={admin.created_at:%Y-%m-%d %H:%M}{withdrawn}")
    return 0


async def add_admin(db, key: str) -> int:
    user = await find_target(db, key)
    if user is None:
        return 1

    if await db.scalar(select(Admin.id).where(Admin.user_id == user.id)) is not None:
        print(f"이미 관리자입니다: {_describe(user)}")
        return 0

    db.add(Admin(user_id=user.id))
    await db.commit()
    logger.info("관리자 지정: user_id=%s", user.id)
    print(f"관리자로 지정했습니다: {_describe(user)}")
    print("  앱으로 가입한 회원도 이제 웹(관리자 화면)에 로그인할 수 있습니다.")
    return 0


async def remove_admin(db, key: str, auth_service: AuthService) -> int:
    user = await find_target(db, key)
    if user is None:
        return 1

    admin = await db.scalar(select(Admin).where(Admin.user_id == user.id))
    if admin is None:
        print(f"관리자가 아닙니다: {_describe(user)}")
        return 0

    try:
        await db.delete(admin)
        await db.commit()
    except IntegrityError:
        # suspensions.created_by가 RESTRICT라 정지 처리를 한 관리자는 지울 수 없다.
        await db.rollback()
        print(f"정지 기록을 만든 관리자라 해제할 수 없습니다: {_describe(user)}")
        return 1

    await auth_service.revoke_all_sessions(user.id, client=OAUTH_CLIENT_WEB)
    logger.info("관리자 해제: user_id=%s (웹 세션 삭제)", user.id)
    print(f"관리자에서 해제하고 웹 세션을 끊었습니다: {_describe(user)}")
    return 0


async def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "add", "remove") or (argv[0] != "list" and len(argv) != 2):
        print(USAGE)
        return 2

    # 세션 삭제만 쓰므로 user_service는 필요 없다.
    auth_service = AuthService(RedisRepository(redis_client), user_service=None)
    try:
        async with AsyncSessionLocal() as db:
            if argv[0] == "list":
                return await list_admins(db)
            if argv[0] == "add":
                return await add_admin(db, argv[1].strip())
            return await remove_admin(db, argv[1].strip(), auth_service)
    finally:
        await engine.dispose()
        await redis_client.aclose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    sys.exit(asyncio.run(main(sys.argv[1:])))
