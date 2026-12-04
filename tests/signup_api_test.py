"""
소셜 회원가입 통합 테스트 - 이름 저장 규칙 (실제 DB·Redis 사용)

실행 (backapp/src 에서):
    python ../tests/signup_api_test.py

흐름: 소셜 콜백이 제공자 응답을 받은 뒤 부르는 AuthService.social_login_or_join을 직접 호출한다.
     (구글·카카오·네이버 서버를 부를 수 없으므로 콜백 대신 그 다음 단계부터 확인)
- 이름 규칙: 제공자가 준 이름(앞뒤 공백 제거, 50자까지) -> 없거나 비어 있으면 '익명유저{회원 id}'
- 가입 회원의 role은 patient
- 이미 가입한 소셜 계정은 다시 가입하지 않고, 이름도 바꾸지 않는다.
- 정리: seed_doctor_test_data.reset(이메일 도메인 기준) + 이 테스트가 만든 refresh_token 키 삭제
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy import text  # noqa: E402
from doctor_api_test import AsyncSessionLocal, results, check, scalar  # noqa: E402
from app.infrastructure.redis import redis_client  # noqa: E402
from app.repository.redis_repository import RedisRepository  # noqa: E402
from app.repository.user_repository import UserRepository, ANONYMOUS_NAME_PREFIX  # noqa: E402
from app.service.user_service import UserService  # noqa: E402
from app.service.myroom_service import MyroomService  # noqa: E402
from app.service.point_service import PointService  # noqa: E402
from app.repository.myroom_repository import MyroomRepository  # noqa: E402
from app.repository.point_repository import PointRepository  # noqa: E402
from app.service.auth_service import AuthService, clean_social_name  # noqa: E402
from app.schema.auth_schema import SocialLoginRequestDTO  # noqa: E402
from app.enums.user_enum import UserSocialProvider  # noqa: E402
import seed_doctor_test_data as seed_module  # noqa: E402

EMAIL_DOMAIN = seed_module.EMAIL_DOMAIN


# 소셜 로그인 1번 (새 DB 세션) -> 회원 id
async def login(key: str, provider: UserSocialProvider, name: str | None) -> int:
    async with AsyncSessionLocal() as db:
        # 가입에는 care_notice_service를 쓰지 않는다. myroom_service는 캐릭터의 첫 꽃을 고를 때 쓴다.
        myroom_service = MyroomService(MyroomRepository(db), PointService(PointRepository(db)))
        auth_service = AuthService(RedisRepository(redis_client), UserService(UserRepository(db), None, myroom_service))
        tokens = await auth_service.social_login_or_join(SocialLoginRequestDTO(
            email=f"{key}{EMAIL_DOMAIN}", social_provider=provider, social_id=f"signup-{key}", name=name
        ))
    check(f"[{key}] 토큰 발급", bool(tokens.access_token and tokens.refresh_token))
    return await scalar("SELECT id FROM users WHERE social_id = :sid", sid=f"signup-{key}")


async def user_row(user_id: int) -> tuple:
    async with AsyncSessionLocal() as db:
        return (await db.execute(
            text("SELECT name, role FROM users WHERE id = :id"), {"id": user_id}
        )).first()


async def run(created_ids: list[int]) -> None:
    # [정리 함수] 제공자 이름 정리
    check("[정리] 앞뒤 공백 제거", clean_social_name("  홍길동  ") == "홍길동")
    check("[정리] 공백만 있으면 None", clean_social_name("   ") is None)
    check("[정리] None은 None", clean_social_name(None) is None)
    check("[정리] 문자열이 아니면 None", clean_social_name(123) is None)
    check("[정리] 50자까지만", clean_social_name("가" * 60) == "가" * 50)

    # [이름 있음] 구글 이름 그대로 (공백 제거)
    uid = await login("named", UserSocialProvider.GOOGLE, "  홍길동  ")
    created_ids.append(uid)
    name, role = await user_row(uid)
    check("[이름 있음] name = 홍길동", name == "홍길동", repr(name))
    check("[이름 있음] role = patient", role == "patient", repr(role))

    # [이름 없음] 카카오가 이름·닉네임을 안 준 경우 -> 익명유저{id}
    uid = await login("noname", UserSocialProvider.KAKAO, None)
    created_ids.append(uid)
    name, role = await user_row(uid)
    check("[이름 없음] name = 익명유저{id}", name == f"{ANONYMOUS_NAME_PREFIX}{uid}", repr(name))
    check("[이름 없음] role = patient", role == "patient", repr(role))

    # [빈 이름] 공백만 온 경우도 익명
    uid = await login("blank", UserSocialProvider.NAVER, "   ")
    created_ids.append(uid)
    name, _ = await user_row(uid)
    check("[빈 이름] name = 익명유저{id}", name == f"{ANONYMOUS_NAME_PREFIX}{uid}", repr(name))

    # [긴 이름] 50자 넘으면 잘라서 저장 (String(50) 초과로 실패하지 않음)
    uid = await login("long", UserSocialProvider.GOOGLE, "나" * 60)
    created_ids.append(uid)
    name, _ = await user_row(uid)
    check("[긴 이름] 50자로 저장", name == "나" * 50, repr(name))

    # [재로그인] 같은 소셜 계정 -> 같은 회원, 이름 유지
    first_id = created_ids[0]
    before = await scalar("SELECT count(*) FROM users WHERE email LIKE :d", d=f"%{EMAIL_DOMAIN}")
    uid = await login("named", UserSocialProvider.GOOGLE, "다른이름")
    after = await scalar("SELECT count(*) FROM users WHERE email LIKE :d", d=f"%{EMAIL_DOMAIN}")
    name, _ = await user_row(uid)
    check("[재로그인] 같은 회원 id", uid == first_id, f"{uid} != {first_id}")
    check("[재로그인] 회원 수 그대로", before == after, f"{before} -> {after}")
    check("[재로그인] 이름은 바꾸지 않음", name == "홍길동", repr(name))


async def main() -> int:
    created_ids: list[int] = []
    async with AsyncSessionLocal() as db:
        await seed_module.reset(db)  # 이전 실행에서 남은 테스트 회원
    try:
        await run(created_ids)
    except Exception as e:  # 테스트 코드 자체가 깨져도 정리는 한다
        import traceback
        traceback.print_exc()
        check("테스트 실행 중 예외", False, repr(e))
    finally:
        async with AsyncSessionLocal() as db:
            await seed_module.reset(db)
        if created_ids:
            sessions = AuthService(RedisRepository(redis_client), None)
            for i in created_ids:
                await sessions.revoke_all_sessions(i)
        left = await scalar("SELECT count(*) FROM users WHERE social_id LIKE 'signup-%'")
        print(f"\n정리: 테스트 회원·세션 키 삭제, 남은 테스트 회원 {left}명")
        await redis_client.aclose()

    failed = [r for r in results if not r[1]]
    print(f"\n결과: {len(results) - len(failed)}/{len(results)} 통과, 실패 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
