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
from app.models.checklist_item_model import ChecklistItem  # noqa: E402
from app.enums.checklist_item_enum import ChecklistItemAnswerType  # noqa: E402
from app.enums.common_enum import Instrument  # noqa: E402
from app.service.llm_service import PHQ_COUNSEL_CHECKLIST  # noqa: E402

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

# PHQ-9 상담 체크리스트 (일일 세션 스케줄러가 PHQ_COUNSEL_CHECKLIST의 id로 세션에 붙인다)
# - id는 PHQ_COUNSEL_CHECKLIST(6~14) 순서대로, 표준 PHQ-9 문항 번호(item_no 1~9) 순서다.
# - 점수: 0 전혀 없음 / 1 며칠 / 2 절반 이상 / 3 거의 매일 (총점 0~27)
#   환자에게는 숫자로 묻지 않고 빈도로 묻는다. 빈도 -> 점수 환산 규칙은 상담 프롬프트 [척도 문항 진행 규칙]에 있다.
PHQ9_FREQUENCY_GUIDE = "숫자로 묻지 말고, 전혀 없었는지 / 며칠 정도인지 / 절반 이상인지 / 거의 매일인지 빈도로 답할 수 있게 묻는다."
PHQ9_ITEMS = [
    ("phq9_interest", "흥미·즐거움 저하",
     "지난 2주 동안 평소 좋아하던 일이나 하고 싶던 일에도 흥미나 즐거움을 별로 느끼지 못한 날이 얼마나 있었는지 물어본다."),
    ("phq9_depressed_mood", "우울감",
     "지난 2주 동안 기분이 가라앉거나, 우울하거나, 앞으로 나아질 것 같지 않은 절망감을 느낀 날이 얼마나 있었는지 물어본다."),
    ("phq9_sleep", "수면 문제",
     "지난 2주 동안 잠들기 어려웠거나, 자다가 자주 깼거나, 반대로 너무 많이 잔 날이 얼마나 있었는지 물어본다."),
    ("phq9_fatigue", "피로·기력 저하",
     "지난 2주 동안 피곤하다고 느끼거나 기운이 거의 없던 날이 얼마나 있었는지 물어본다."),
    ("phq9_appetite", "식욕 변화",
     "지난 2주 동안 입맛이 없었거나, 반대로 평소보다 지나치게 많이 먹은 날이 얼마나 있었는지 물어본다."),
    ("phq9_self_worth", "자기 비하",
     "지난 2주 동안 스스로가 별로라고 느끼거나 자신에게 실망한 날이 얼마나 있었는지 물어본다. "
     "환자를 탓하는 것처럼 들리지 않게 부드럽게 묻는다."),
    ("phq9_concentration", "집중력 저하",
     "지난 2주 동안 책, 영상, 일처럼 무언가에 집중하기 어려웠던 날이 얼마나 있었는지 물어본다."),
    ("phq9_psychomotor", "느려짐·안절부절",
     "지난 2주 동안 다른 사람이 눈치챌 만큼 말이나 행동이 느려졌거나, 반대로 안절부절못해 가만히 있기 어려웠던 날이 "
     "얼마나 있었는지 물어본다."),
    ("phq9_self_harm", "죽음·자해 생각",
     "지난 2주 동안 차라리 죽는 게 낫겠다거나 스스로를 해치고 싶다는 생각이 든 날이 얼마나 있었는지 물어본다. "
     "돌려 말하지 말고 차분하고 직접적으로 묻되, 놀라거나 판단하는 반응을 보이지 않는다. "
     "답이 '전혀 없음'이 아니면 [안전 규칙]에 따라 지금의 안전을 먼저 확인한다."),
]
CHECKLIST_ITEMS = [
    dict(id=item_id, item_key=key, label=label, instruction=f"{instruction} {PHQ9_FREQUENCY_GUIDE}",
         answer_type=ChecklistItemAnswerType.SCALE, options={"min": 0, "max": 3},
         is_active=True, instrument=Instrument.PHQ9, item_no=no)
    for no, (item_id, (key, label, instruction)) in enumerate(zip(PHQ_COUNSEL_CHECKLIST, PHQ9_ITEMS, strict=True), start=1)
]

async def seed_checklist(db) -> tuple[int, int]:
    # 없는 id는 넣고, 같은 item_key로 이미 있으면 문구·범위를 시드 값으로 맞춘다. (added, updated)
    # 같은 id에 다른 item_key가 있으면 하드코딩 id와 어긋난 DB라 멈춘다.
    ids = [c["id"] for c in CHECKLIST_ITEMS]
    result = await db.execute(select(ChecklistItem).where(ChecklistItem.id.in_(ids)))
    existing = {item.id: item for item in result.scalars().all()}

    mismatched = [
        f"id={c['id']}: DB '{existing[c['id']].item_key}' != 시드 '{c['item_key']}'"
        for c in CHECKLIST_ITEMS if c["id"] in existing and existing[c["id"]].item_key != c["item_key"]
    ]
    if mismatched:
        raise RuntimeError("checklist_items의 id와 item_key가 PHQ_COUNSEL_CHECKLIST와 다릅니다.\n"
                           + "\n".join(mismatched))

    added = updated = 0
    for c in CHECKLIST_ITEMS:
        item = existing.get(c["id"])
        if item is None:
            db.add(ChecklistItem(**c))
            added += 1
            continue
        changed = False
        for field, value in c.items():
            if getattr(item, field) != value:
                setattr(item, field, value)
                changed = True
        updated += changed
    await db.flush()

    await db.execute(text(
        "SELECT setval(pg_get_serial_sequence('checklist_items', 'id'), "
        "(SELECT COALESCE(MAX(id), 1) FROM checklist_items))"
    ))
    return added, updated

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
        checklist_added, checklist_updated = await seed_checklist(db)
        await db.commit()

        print(f"missions: {added}줄 추가 (이미 있던 것은 건너뜀)")
        print(f"checklist_items(PHQ-9): {checklist_added}줄 추가, {checklist_updated}줄 갱신")
        await engine.dispose()

if __name__ == "__main__":
    asyncio.run(main())
