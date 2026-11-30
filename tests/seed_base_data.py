import asyncio
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parent.parent/"src"))

from sqlalchemy import select, text   #noqa: E402

import app.models   #noqa: E402, F401 (모든 모델 등록)
from app.infrastructure.postgresql import engine, Base, AsyncSessionLocal    #noqa: E402
from app.enums.mission_enum import (  #noqa: E402
    MissionType, MissionCategory, AUTO_MISSION,
    DAILY_LOGIN_MISSION_ID, CHAT_MISSION_ID, EMOTION_MISSION_ID, DIARY_MISSION_ID, PLAY_MISSION_ID,
    ALL_CLEAR_BONUS_MISSION_ID,
)
from app.models.mission_model import Mission  # noqa: E402

# 1단계: 일일목표 5개(합계 45p) + 모두 완료 보너스 10p
# - 시스템이 검증할 수 있는 미션만 둔다 (기능 서비스가 complete_mission을 호출). 수동 체크 미션은 없앴다.
# - 서비스가 미션 id를 하드코딩(app/enums/mission_enum.py)하므로 mission_id를 직접 넣는다.
#daily_limit(1)  is_active(True) target_count(1)  created_at은 모델 기본값을 쓴다.
MISSIONS = [
    dict(mission_id=DAILY_LOGIN_MISSION_ID, name=AUTO_MISSION["login"], description = "오늘도 마음이를 만나러 와 주었어요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.HABIT, reward_point=5, sort_order = 1),
    dict(mission_id=CHAT_MISSION_ID, name=AUTO_MISSION["chat"], description = "마음이에게 오늘 이야기를 들려주세요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.MIND, reward_point=15, sort_order = 2),
    dict(mission_id=EMOTION_MISSION_ID, name=AUTO_MISSION["emotion"], description = "오늘 마음 날씨를 남겨요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.MIND, reward_point=10, sort_order = 3),
    dict(mission_id=DIARY_MISSION_ID, name=AUTO_MISSION["diary"], description = "한 줄만 써도 충분해요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.MIND, reward_point=10, sort_order = 4),
    dict(mission_id=PLAY_MISSION_ID, name=AUTO_MISSION["play"], description = "마이룸에서 마음이와 놀아 주세요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.HABIT, reward_point=5, sort_order = 5),
    dict(mission_id=ALL_CLEAR_BONUS_MISSION_ID, name="모두 완료 보너스", description = "대단해요! 오늘 목표를 모두 해냈어요",
         mission_type = MissionType.ALL_CLEAR_BONUS, category = None, reward_point=10, sort_order = 99),
]

async def seed_mission(db) -> int:
    # 이미 있는 id는 건너뛴다. 같은 id에 다른 이름이 있으면 하드코딩 id와 어긋난 DB라 멈춘다.
    ids = [m["mission_id"] for m in MISSIONS]
    result = await db.execute(select(Mission.mission_id, Mission.name).where(Mission.mission_id.in_(ids)))
    existing = dict(result.all())

    mismatched = [
        f"id={m['mission_id']}: DB '{existing[m['mission_id']]}' != 시드 '{m['name']}'"
        for m in MISSIONS if m["mission_id"] in existing and existing[m["mission_id"]] != m["name"]
    ]
    if mismatched:
        raise RuntimeError("missions의 id와 이름이 하드코딩 값과 다릅니다. 기존 미션을 정리한 뒤 다시 실행하세요.\n"
                           + "\n".join(mismatched))

    new_rows = [Mission(**m) for m in MISSIONS if m["mission_id"] not in existing]
    db.add_all(new_rows)
    await db.flush()

    # id를 직접 넣었으므로 다음 자동 번호가 겹치지 않게 시퀀스를 맞춘다
    await db.execute(text(
        "SELECT setval(pg_get_serial_sequence('missions', 'mission_id'), "
        "(SELECT COALESCE(MAX(mission_id), 1) FROM missions))"
    ))
    return len(new_rows)

async def main() -> None:
    #서버 시작 때와 같이 테이블이 없으면 만든다.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        added = await seed_mission(db)
        await db.commit()

        print(f"missions: {added}줄 추가 (이미 있던 것은 건너뜀)")
        await engine.dispose()

if __name__ == "__main__":
    asyncio.run(main())
