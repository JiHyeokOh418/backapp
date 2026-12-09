"""
테스트 환자 계정의 동의 상태 보기 / 바꾸기 (모바일 앱 동의 팝업·약관 화면 확인용)

실행 (backapp/src 에서, 서버와 같은 .env 설정으로 연결된다):
    python ../scripts/manage_test_consents.py show <이메일 또는 회원 id>
    python ../scripts/manage_test_consents.py withdraw <이메일 또는 회원 id> [항목 ...]
    python ../scripts/manage_test_consents.py agree <이메일 또는 회원 id> [항목 ...]
    python ../scripts/manage_test_consents.py reset <이메일 또는 회원 id>

- 테스트 계정: 앱에서 소셜 로그인으로 한 번 가입한 환자 계정을 쓴다. (웹 가입 계정·의사·운영 환경은 바꾸지 않는다)
- withdraw / agree: 선택 동의를 철회·동의한다. 항목을 빼면 선택 동의 전체.
  앱의 동의 저장(POST /consents/me)과 같은 서비스를 거치므로 규칙·후처리가 같다.
  (국외 이전 철회 -> AI 분석도 철회, 의료진 제공 철회 -> 담당 관계 종료, 근처 병원 제공 철회 -> 진행 중인 진료 요청 취소)
- reset: 필수 동의까지 모두 철회 행을 남긴다. 앱이 다음 요청에서 약관 동의 화면으로 보낸다. (서비스는 필수 철회를 막으므로 저장소로 직접 기록)
- 항목 이름: terms_of_service, privacy_collection, health_info, medical_staff_sharing, ai_analysis,
  age_14_over, location, nearby_hospital_sharing, overseas_transfer
"""
import asyncio
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fastapi import HTTPException  # noqa: E402

import app.models  # noqa: E402,F401  (모든 모델 등록)
from app.enums.consent_enum import ConsentType  # noqa: E402
from app.enums.user_enum import UserRole, UserSignupChannel  # noqa: E402
from app.infrastructure.postgresql import engine, AsyncSessionLocal  # noqa: E402
from app.repository.consent_repository import ConsentRepository  # noqa: E402
from app.repository.user_repository import UserRepository  # noqa: E402
from app.schema.consent_schema import ConsentItemRequestDTO, ConsentUpdateRequestDTO  # noqa: E402
from app.security.app_env import IS_PRODUCTION  # noqa: E402
from app.service.consent_service import (  # noqa: E402
    ConsentService, CONSENT_POLICIES, SIGNUP_TYPES, KST, required_types_for
)
from manage_admin import find_target, _describe  # noqa: E402  (같은 폴더의 관리자 스크립트)

COMMANDS = ("show", "withdraw", "agree", "reset")
USAGE = (
    "사용법: python ../scripts/manage_test_consents.py "
    "show <이메일|회원 id> | withdraw <이메일|회원 id> [항목 ...] | agree <이메일|회원 id> [항목 ...] | reset <이메일|회원 id>"
)
OPTIONAL_TYPES = [t for t in SIGNUP_TYPES if t not in required_types_for(UserRole.PATIENT)]


async def show(service: ConsentService, user_id: int) -> int:
    consents = await service.get_my_consents(user_id)
    print(f"필수 동의 완료: {'예' if consents.required_completed else '아니오 (앱이 약관 화면으로 보낸다)'}")
    for item in consents.items:
        kind = "필수" if item.is_required else "선택"
        print(f"  [{'O' if item.agreed else ' '}] {kind} {item.consent_type.value:<24} {item.title}")
    return 0


async def change(service: ConsentService, user_id: int, names: list[str], agreed: bool) -> int:
    try:
        types = [ConsentType(name) for name in names] if names else OPTIONAL_TYPES
    except ValueError as error:
        print(f"없는 항목입니다: {error}")
        return 1

    request = ConsentUpdateRequestDTO(items=[ConsentItemRequestDTO(consent_type=t, agreed=agreed) for t in types])
    try:
        await service.update_my_consents(user_id, request)
    except HTTPException as error:
        print(f"바꾸지 못했습니다: {error.detail}")
        return 1

    print(f"{'동의' if agreed else '철회'}했습니다: {', '.join(t.value for t in types)}")
    return await show(service, user_id)


async def reset(repo: ConsentRepository, service: ConsentService, user_id: int) -> int:
    now = datetime.now(KST)
    rows = [
        {"consent_type": t, "version": CONSENT_POLICIES[t]["version"], "agreed": False}
        for t in SIGNUP_TYPES
    ]
    await repo.create_consents(user_id, rows, now)
    print("필수 동의까지 모두 철회했습니다. 앱을 다시 열면 약관 동의 화면부터 시작합니다.")
    return await show(service, user_id)


async def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in COMMANDS or (argv[0] in ("show", "reset") and len(argv) != 2):
        print(USAGE)
        return 2
    if IS_PRODUCTION:
        print("운영 환경(APP_ENV=production)에서는 실행하지 않습니다.")
        return 1

    try:
        async with AsyncSessionLocal() as db:
            user = await find_target(db, argv[1].strip())
            if user is None:
                return 1
            # 앱으로 가입한 환자만 (웹으로 가입한 의사 신청자도 role이 patient일 수 있다)
            if user.role != UserRole.PATIENT or user.signup_channel != UserSignupChannel.APP:
                print(f"앱으로 가입한 환자 계정만 바꿀 수 있습니다: {_describe(user)}")
                return 1
            print(_describe(user))

            repo = ConsentRepository(db)
            service = ConsentService(repo, UserRepository(db))
            if argv[0] == "show":
                return await show(service, user.id)
            if argv[0] == "reset":
                return await reset(repo, service, user.id)
            return await change(service, user.id, argv[2:], agreed=argv[0] == "agree")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
