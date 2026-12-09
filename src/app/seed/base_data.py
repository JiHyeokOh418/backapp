# 기준 데이터 시드 (missions, checklist_items, items, expressions, flowers)
# - 서비스·프론트가 id를 하드코딩하는 기준 데이터를 id를 지정해 넣는다.
# - 두 곳에서 쓴다.
#   1) 서버 시작 (main.py lifespan, create_all 직후): run_startup_seed()
#      없는 id만 넣고 이미 있는 행은 바꾸지 않는다. (관리자가 조정한 값을 재시작 때마다 되돌리지 않게)
#      id와 이름(키)이 어긋난 테이블은 건너뛰고 오류 로그만 남긴다. (서버 시작은 막지 않는다)
#      환경 변수 AUTO_SEED_BASE_DATA=false면 하지 않는다. (기본 true)
#   2) 수동 실행 (tests/seed_base_data.py): seed_base_data(db, update_existing=True, strict=True)
#      있는 행도 시드 값으로 맞춘다. (밸런스·문구 조정 반영) 어긋난 테이블이 있으면 멈춘다.
# - 여러 워커가 동시에 시작해도 advisory lock으로 한 번에 하나만 넣는다.
# - 개발용 사용자(scripts/seed_dev.py), RAG 문서(llm_call/ingest.py), 관리자(scripts/manage_admin.py)는 넣지 않는다.
import logging
import os
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, text

from app.infrastructure.postgresql import AsyncSessionLocal
from app.enums.mission_enum import (
    MissionType, MissionCategory, AUTO_MISSION,
    DAILY_LOGIN_MISSION_ID, CHAT_MISSION_ID, EMOTION_MISSION_ID, DIARY_MISSION_ID, PLAY_MISSION_ID,
    ALL_CLEAR_BONUS_MISSION_ID,
)
from app.enums.checklist_item_enum import ChecklistItemAnswerType
from app.enums.common_enum import Instrument, Season
from app.enums.item_enum import ItemCategory, ItemOwnershipType
from app.enums.expression_enum import ExpressionCategory
from app.models.mission_model import Mission
from app.models.checklist_item_model import ChecklistItem
from app.models.item_model import Item
from app.models.expression_model import Expression
from app.models.flower_model import Flower
from app.service.llm_service import BASIC_CHECKLIST_ITEM_IDS, PHQ_CHECKLIST_ITEM_IDS

logger = logging.getLogger(__name__)

AUTO_SEED_BASE_DATA = os.getenv("AUTO_SEED_BASE_DATA", "true").lower() in ("1", "true", "yes")

# 동시 시작한 워커끼리 시드를 한 번에 하나만 하도록 잡는 잠금 키 (다른 advisory lock 키와 겹치지 않게)
BASE_SEED_LOCK_KEY = 7_420_001


# ===== 아이템·표정·꽃 기준 데이터 =====
# - 프론트가 PK id를 하드코딩해 에셋과 매칭하므로 id를 직접 넣는다. id를 바꾸거나 다른 줄에 다시 쓰지 않는다.
# - 원본: resource/데이터베이스 정리.xlsx
# - 다시 실행하면 같은 id 줄의 값을 시드 값으로 맞춘다 (밸런스 조정 반영). 같은 id에 다른 이름이 있으면 멈춘다.

# 아이템 - 기본 아이템 2개(무제한, 1~2) + 계절 간식 16개(계절마다 4개, 3~18) + 가구 11개(19~29)
# - 계절 간식은 엑셀 순서대로 계정 레벨 1·5·10·15에 열리고, 경험치 배율은 1.4·1.6·1.8·2.0이다.
# - 가격·회복량은 임시값 (기획 확정 후 조정)
BASIC_EXP_GAIN = 1.0
BASIC_RESTORE = 30               # 기본 먹이기 배고픔 회복 / 기본 씻기기 꼬질함 감소
SNACK_HUNGER_RESTORE = 30        # 계절 간식 배고픔 회복
# (해금 레벨, 경험치 배율, 가격) - 계절마다 이 순서로 4개
SNACK_TIERS = [(1, 1.4, 20), (5, 1.6, 30), (10, 1.8, 40), (15, 2.0, 50)]
SEASON_SNACKS = [
    (Season.SPRING, ["딸기", "화전", "쑥떡", "벚꽃빵"]),
    (Season.SUMMER, ["수박화채", "빙수", "옥수수", "아이스크림"]),
    (Season.AUTUMN, ["군밤", "홍시", "사과", "호박죽"]),
    (Season.WINTER, ["붕어빵", "호떡", "군고구마", "찐빵"]),
]

# 가구 - 계절 간식 다음 id(19~)부터 이 순서로 붙는다. 새 가구는 목록 끝에만 추가한다.
# - 바닥 판정 상자(footprint)는 프론트 명세(mobileapp .claude/rule/furniture-size.md 4-1, 2026-12-07) 값
#   footprint_w = 바닥 가로 대비, footprint_h = 바닥 깊이 대비. 바닥에 닿는 면(다리·받침)만 감싼 크기다.
# - 한 번만 사는 가구(unique), 항상 판매(season NULL), 간식용 속성(배율·회복량)은 NULL
# - 가격은 임시값 (기획 확정 후 조정)
FURNITURE_START_ID = 19
FURNITURE_PRICE = 100
FURNITURE_UNLOCK_LEVEL = 1
# (이름, footprint_w, footprint_h)
FURNITURES = [
    ("장롱", 0.405, 0.045),     # 19 wardrobe
    ("소파", 0.315, 0.03),      # 20 sofa
    ("식탁", 0.24, 0.015),      # 21 table
    ("의자", 0.075, 0.015),     # 22 chair
    ("전등", 0.06, 0.015),      # 23 lamp
    ("버섯", 0.045, 0.015),     # 24 mushroom
    ("우물", 0.18, 0.045),      # 25 well
    ("울타리", 0.57, 0.015),    # 26 fence
    ("벤치", 0.21, 0.015),      # 27 bench
    ("우체통", 0.015, 0.015),   # 28 mailbox
    ("나무기둥", 0.075, 0.015), # 29 pillar
]
ITEMS = [
    dict(item_id=1, name="기본 씻기기", category=ItemCategory.CARE, price=0, ownership_type=ItemOwnershipType.STACKABLE,
         season=None, exp_gain=BASIC_EXP_GAIN, hunger_restore=None, dirtiness_restore=BASIC_RESTORE,
         unlock_level=None, is_unlimited=True, is_active=True),
    dict(item_id=2, name="기본 먹이기", category=ItemCategory.SNACK, price=0, ownership_type=ItemOwnershipType.STACKABLE,
         season=None, exp_gain=BASIC_EXP_GAIN, hunger_restore=BASIC_RESTORE, dirtiness_restore=None,
         unlock_level=None, is_unlimited=True, is_active=True),
] + [
    dict(item_id=item_id, name=name, category=ItemCategory.SNACK, price=price,
         ownership_type=ItemOwnershipType.STACKABLE, season=season, exp_gain=exp_gain,
         hunger_restore=SNACK_HUNGER_RESTORE, dirtiness_restore=None,
         unlock_level=level, is_unlimited=False, is_active=True)
    for item_id, (season, name, (level, exp_gain, price)) in enumerate(
        ((season, name, tier) for season, names in SEASON_SNACKS for name, tier in zip(names, SNACK_TIERS, strict=True)),
        start=3
    )
] + [
    dict(item_id=item_id, name=name, category=ItemCategory.FURNITURE, price=FURNITURE_PRICE,
         ownership_type=ItemOwnershipType.UNIQUE, description=None, season=None, exp_gain=None,
         hunger_restore=None, dirtiness_restore=None, unlock_level=FURNITURE_UNLOCK_LEVEL,
         is_unlimited=False, is_active=True, footprint_w=footprint_w, footprint_h=footprint_h)
    for item_id, (name, footprint_w, footprint_h) in enumerate(FURNITURES, start=FURNITURE_START_ID)
]

# 표정 - 전부 오늘의 기분(mood) 후보. 나오는 조건 문구는 없다.
EXPRESSIONS = [
    dict(expression_id=expression_id, name=name, category=ExpressionCategory.MOOD, condition_text=None)
    for expression_id, name in enumerate(
        ["기본", "기쁨", "웃음", "얌전", "짜증", "슬픔", "졸림", "놀람", "편안", "신남"], start=1)
]

# 꽃 - flower_no(꽃 단계 이미지 에셋 키)는 flower_id와 같은 번호. 사계 = COMMON, 겨울은 의도적으로 3개
# - 꽃말은 여러 꽃말 중 대표 단어 하나
FLOWERS = [
    dict(flower_id=flower_id, flower_no=flower_id, name=name, season=season, flower_language=language)
    for flower_id, (name, season, language) in enumerate([
        ("벚꽃", Season.SPRING, "아름다움"),
        ("튤립", Season.SPRING, "고백"),
        ("생강나무꽃", Season.SPRING, "수줍음"),
        ("모란", Season.SPRING, "부귀"),
        ("수국", Season.SUMMER, "진심"),
        ("해바라기", Season.SUMMER, "일편단심"),
        ("연꽃", Season.SUMMER, "청결"),
        ("능소화", Season.SUMMER, "명예"),
        ("코스모스", Season.AUTUMN, "순정"),
        ("국화", Season.AUTUMN, "순결"),
        ("석산", Season.AUTUMN, "참사랑"),
        ("구절초", Season.AUTUMN, "순수"),
        ("동백꽃", Season.WINTER, "기다림"),
        ("복수초", Season.WINTER, "행복"),
        ("수선화", Season.WINTER, "자존심"),
        ("꽃도라지", Season.COMMON, "사랑"),
        ("제라늄", Season.COMMON, "우정"),
        ("깨꽃", Season.COMMON, "정열"),
        ("일일초", Season.COMMON, "추억"),
    ], start=1)
]

# 1단계: 일일목표 5개(합계 45p) + 모두 완료 보너스 10p
# - 시스템이 검증할 수 있는 미션만 둔다 (기능 서비스가 complete_mission을 호출). 수동 체크 미션은 없앴다.
# - 서비스가 미션 id를 하드코딩(app/enums/mission_enum.py)하므로 mission_id를 직접 넣는다.
#daily_limit(1)  is_active(True) target_count(1)  created_at은 모델 기본값을 쓴다.
MISSIONS = [
    dict(mission_id=DAILY_LOGIN_MISSION_ID, name=AUTO_MISSION["login"], description = "오늘도 마음이를 만나러 와 주었어요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.HABIT, reward_point=10, sort_order = 1),
    dict(mission_id=CHAT_MISSION_ID, name=AUTO_MISSION["chat"], description = "마음이에게 오늘 이야기를 들려주세요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.MIND, reward_point=30, sort_order = 2),
    dict(mission_id=EMOTION_MISSION_ID, name=AUTO_MISSION["emotion"], description = "오늘 마음 날씨를 남겨요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.MIND, reward_point=20, sort_order = 3),
    dict(mission_id=DIARY_MISSION_ID, name=AUTO_MISSION["diary"], description = "한 줄만 써도 충분해요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.MIND, reward_point=15, sort_order = 4),
    dict(mission_id=PLAY_MISSION_ID, name=AUTO_MISSION["play"], description = "마이룸에서 마음이와 놀아 주세요",
         mission_type = MissionType.DAILY_GOAL, category = MissionCategory.HABIT, reward_point=15, sort_order = 5),
    dict(mission_id=ALL_CLEAR_BONUS_MISSION_ID, name="모두 완료 보너스", description = "대단해요! 오늘 목표를 모두 해냈어요",
         mission_type = MissionType.ALL_CLEAR_BONUS, category = None, reward_point=30, sort_order = 99),
]

# PHQ-9 체크리스트 (일일 세션 스케줄러가 ASSESSMENT 세션에 PHQ_CHECKLIST_ITEM_IDS의 id로 붙인다)
# - id는 PHQ_CHECKLIST_ITEM_IDS(6~14) 순서대로, 표준 PHQ-9 문항 번호(item_no 1~9) 순서다.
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
PHQ9_CHECKLIST_ITEMS = [
    dict(id=item_id, item_key=key, label=label, instruction=f"{instruction} {PHQ9_FREQUENCY_GUIDE}",
         answer_type=ChecklistItemAnswerType.SCALE, options={"min": 0, "max": 3},
         is_active=True, instrument=Instrument.PHQ9, item_no=no)
    for no, (item_id, (key, label, instruction)) in enumerate(zip(PHQ_CHECKLIST_ITEM_IDS, PHQ9_ITEMS, strict=True), start=1)
]

# 기본 상담 체크리스트 (시간대 세션 4종이 BASIC_CHECKLIST_ITEM_IDS(1~5)의 id로 붙인다)
# - 로컬 DB의 1~5번 행을 그대로 옮겼다. (scripts/seed_dev.py가 처음 넣은 항목)
#   item_key의 dev_seed_ 접두사는 기존 DB와 id·item_key 검사를 맞추기 위해 그대로 둔다.
#   seed_dev.py는 item_key로 찾으므로 이 시드가 먼저 들어가 있으면 다시 만들지 않는다.
# - options 형식은 checklist_item_model의 주석(answer_type별 규칙)을 따른다.
BASIC_CHECKLIST_ITEMS = [
    dict(id=item_id, item_key=key, label=label, instruction=instruction, answer_type=answer_type,
         options=options, is_active=True, instrument=None, item_no=None)
    for item_id, (key, label, instruction, answer_type, options) in zip(BASIC_CHECKLIST_ITEM_IDS, [
        ("dev_seed_sleep_hours", "수면 시간", "어젯밤 몇 시간 정도 잤는지 자연스럽게 물어본다.",
         ChecklistItemAnswerType.NUMBER, {"min": 0, "max": 24}),
        ("dev_seed_mood_score", "기분 점수", "오늘 기분을 0(매우 나쁨)부터 10(매우 좋음) 사이 점수로 물어본다.",
         ChecklistItemAnswerType.SCALE, {"min": 0, "max": 10}),
        ("dev_seed_appetite_change", "식욕 변화", "최근 식욕에 변화가 있었는지 물어본다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("dev_seed_medication", "약 복용", "처방받은 약을 지난주에 어떻게 복용했는지 물어본다.",
         ChecklistItemAnswerType.CHOICE, {"label": ["모두 복용", "일부 복용", "복용 안 함"]}),
        ("dev_seed_free_note", "하고 싶은 말", "의료진에게 전하고 싶은 말이 있는지 물어본다.",
         ChecklistItemAnswerType.TEXT, None),
    ], strict=True)
]

# 시간대별 체크리스트 (설계: docs/2026-12-08-counsel-session-redesign.md 4장)
# - 시간대마다 필수 항목(직접 묻는다) + 후보 묶음에서 뽑는 기록 항목(말하면 기록, 대화가 끊길 때만 묻는다)으로 쓴다.
#   어느 시간대에 어떤 역할로 붙는지는 서비스의 템플릿이 정한다. 여기서는 항목 정의만 둔다.
# - 기존 1~5번은 문구를 바꾸지 않는다. (세션 체크리스트는 id만 가리켜서, 고치면 과거 기록의 뜻이 바뀐다)
# - "직접 묻지 않는다"가 들어간 항목은 기록 전용이다. (캐묻는 느낌을 줄 수 있는 주제)
# - 답 형식: 보기형·점수형은 직접 묻는 필수 항목에만 쓴다. 기록 항목은 예/아니오 또는 서술형이다.
#   (지나가듯 한 말을 보기에 끼워 맞추거나 점수를 짐작하면 정확도가 떨어진다)
#   종류가 정해지지 않는 서술형(일정, 하는 일)은 value에 키워드만 넣게 한다.
SLOT_CHECKLIST_START_ID = 15
SLOT_CHECKLIST_ITEMS = [
    dict(id=item_id, item_key=key, label=label, instruction=instruction, answer_type=answer_type,
         options=options, is_active=True, instrument=None, item_no=None)
    for item_id, (key, label, instruction, answer_type, options) in enumerate([
        # 15 아침 필수
        ("sleep_quality", "수면의 질", "지난밤 잠을 얼마나 편하게 잤는지 물어본다.",
         ChecklistItemAnswerType.CHOICE, {"label": ["푹 잤다", "자다 깼다", "거의 못 잤다"]}),
        # 16 아침 후보
        ("today_concern", "오늘 신경 쓰이는 일", "오늘 신경 쓰이거나 걱정되는 일이 있는지 기록한다.",
         ChecklistItemAnswerType.TEXT, None),
        # 17~18 점심 필수
        ("meal_today", "끼니 챙김", "오늘 아침과 점심을 챙겨 먹었는지 일상적인 말로 물어본다.",
         ChecklistItemAnswerType.CHOICE, {"label": ["잘 챙겼다", "한 끼 이상 걸렀다", "거의 못 먹었다"]}),
        ("energy_level", "지금 기운",
         "지금 몸과 마음의 기운이 어느 정도인지 묻는다. 숫자로 답하기 어려워하면 "
         "\"많이 지친 편인지, 괜찮은 편인지\"로 묻고 0~10으로 환산한다.",
         ChecklistItemAnswerType.SCALE, {"min": 0, "max": 10}),
        # 19 저녁 필수
        ("day_highlight", "오늘 기억에 남는 일",
         "오늘 있었던 일 중 기억에 남는 일을 물어본다. 좋은 일이든 힘든 일이든 괜찮다.",
         ChecklistItemAnswerType.TEXT, None),
        # 20 밤 필수
        ("sleep_difficulty", "잠들기 어려움", "지금 잠들기 어려운 상태인지 조용히 물어본다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        # 21 밤 후보
        ("night_thoughts", "잠 못 들게 하는 마음",
         "잠을 방해하는 생각이나 마음이 있는지 기록한다. 말하고 싶지 않아 하면 넘어간다.",
         ChecklistItemAnswerType.TEXT, None),
        # 22~25 아침 후보
        ("morning_body", "아침 몸 상태", "아침에 몸이 무겁거나 피곤했다고 하는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("today_plan", "오늘 일정",
         "오늘 어떤 하루를 보낼 예정인지 기록한다. "
         "value에는 문장으로 쓰지 말고 핵심 키워드만 쉼표로 구분해 넣는다. (예: \"학교 갔다가 조퇴하고 병원 가요\" -> \"학교, 조퇴, 병원\")",
         ChecklistItemAnswerType.TEXT, None),
        ("breakfast", "아침 식사", "아침을 먹었는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("bad_dream", "악몽", "지난밤 악몽을 꾸거나 꿈 때문에 깼는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        # 26~28 점심 후보
        ("morning_activity", "오전에 한 일", "오전에 무엇을 하며 보냈는지 기록한다.",
         ChecklistItemAnswerType.TEXT, None),
        ("focus_level", "집중 정도", "일이나 공부, 하던 일에 집중이 잘 안 된다고 하는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("stress_level", "스트레스 정도", "스트레스를 크게 느끼고 있다고 하는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        # 29~33 저녁 후보 (33은 밤 후보와 공용)
        ("social_contact", "사람과의 교류", "오늘 누군가와 만나거나 연락하며 이야기를 나눴는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("physical_activity", "몸 움직이기", "산책이나 운동처럼 몸을 움직였는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("hard_moment", "힘들었던 순간", "오늘 힘들거나 속상했던 순간이 있었는지 기록한다.",
         ChecklistItemAnswerType.TEXT, None),
        ("self_care_time", "나를 위한 시간", "쉬거나 좋아하는 일을 하며 자신을 위한 시간을 가졌는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("tomorrow_worry", "내일 걱정", "내일 일로 걱정되는 것이 있는지 기록한다.",
         ChecklistItemAnswerType.TEXT, None),
        # 34~36 밤 후보
        ("body_tension", "몸의 긴장", "몸이 긴장되거나 불편해서 쉬기 어려운지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("pre_sleep_activity", "잠들기 전 하는 일",
         "지금 무엇을 하며 시간을 보내고 있는지 기록한다. "
         "value에는 문장으로 쓰지 말고 핵심 키워드만 쉼표로 구분해 넣는다. (예: \"유튜브 보다가 지금은 누워서 음악 듣고 있어\" -> \"유튜브, 음악\")",
         ChecklistItemAnswerType.TEXT, None),
        ("loneliness", "외로움", "직접 묻지 않는다. 환자가 외로움을 말하면 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        # 37~39 공통 후보
        ("went_outside", "바깥에 나감", "오늘 집 밖에 나갔는지 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("alcohol", "음주", "직접 묻지 않는다. 환자가 술 이야기를 하면 기록한다.",
         ChecklistItemAnswerType.BOOLEAN, None),
        ("body_pain", "몸이 아픈 곳", "아프거나 불편한 곳이 있는지 기록한다.",
         ChecklistItemAnswerType.TEXT, None),
    ], start=SLOT_CHECKLIST_START_ID)
]

CHECKLIST_ITEMS = BASIC_CHECKLIST_ITEMS + PHQ9_CHECKLIST_ITEMS + SLOT_CHECKLIST_ITEMS


# ===== 시드 함수 =====
@dataclass(frozen=True)
class SeedTable:
    model: Any
    pk: str             # id를 직접 넣는 PK 컬럼
    name_field: str     # 같은 id인지 확인할 컬럼 (다르면 하드코딩 id와 어긋난 DB)
    rows: list[dict]
    updatable: bool = True  # update_existing=True일 때 있는 행을 시드 값으로 맞출지 (미션은 기존처럼 건너뜀)


SEED_TABLES = [
    SeedTable(Mission, "mission_id", "name", MISSIONS, updatable=False),
    SeedTable(ChecklistItem, "id", "item_key", CHECKLIST_ITEMS),
    SeedTable(Item, "item_id", "name", ITEMS),
    SeedTable(Expression, "expression_id", "name", EXPRESSIONS),
    SeedTable(Flower, "flower_id", "name", FLOWERS),
]


class SeedMismatchError(RuntimeError):
    pass


# 테이블 1개 시드 -> (추가 수, 갱신 수)
# - 없는 id는 넣는다. update_existing이고 updatable이면 있는 행을 시드 값으로 맞춘다.
# - 같은 id에 다른 이름(키)이 있으면 SeedMismatchError
# - id를 직접 넣었으므로 다음 자동 번호가 겹치지 않게 시퀀스를 맞춘다.
async def seed_table(db, table: SeedTable, update_existing: bool) -> tuple[int, int]:
    model, pk = table.model, table.pk
    pk_col = getattr(model, pk)
    result = await db.execute(select(model).where(pk_col.in_([r[pk] for r in table.rows])))
    existing = {getattr(obj, pk): obj for obj in result.scalars().all()}

    table_name = model.__tablename__
    mismatched = [
        f"{pk}={r[pk]}: DB '{getattr(existing[r[pk]], table.name_field)}' != 시드 '{r[table.name_field]}'"
        for r in table.rows
        if r[pk] in existing and getattr(existing[r[pk]], table.name_field) != r[table.name_field]
    ]
    if mismatched:
        raise SeedMismatchError(
            f"{table_name}의 id와 {table.name_field}가 하드코딩 값과 다릅니다. 기존 데이터를 정리한 뒤 다시 실행하세요.\n"
            + "\n".join(mismatched)
        )

    added = updated = 0
    for r in table.rows:
        obj = existing.get(r[pk])
        if obj is None:
            db.add(model(**r))
            added += 1
            continue
        if not (update_existing and table.updatable):
            continue
        changed = False
        for field, value in r.items():
            if getattr(obj, field) != value:
                setattr(obj, field, value)
                changed = True
        updated += changed
    await db.flush()

    await db.execute(text(
        f"SELECT setval(pg_get_serial_sequence('{table_name}', '{pk}'), "
        f"(SELECT COALESCE(MAX({pk}), 1) FROM {table_name}))"
    ))
    return added, updated


# 기준 데이터 전체 시드 -> {테이블명: (추가 수, 갱신 수)} (commit은 호출한 쪽에서)
# - strict=True: 어긋난 테이블이 있으면 SeedMismatchError를 그대로 던진다. (수동 실행)
# - strict=False: 어긋난 테이블은 그 테이블만 되돌리고 오류 로그를 남긴 뒤 다음 테이블로 넘어간다. (서버 시작)
async def seed_base_data(db, update_existing: bool, strict: bool) -> dict[str, tuple[int, int]]:
    await db.execute(select(func.pg_advisory_xact_lock(BASE_SEED_LOCK_KEY)))  # 트랜잭션 끝에 자동으로 풀린다.

    results: dict[str, tuple[int, int]] = {}
    for table in SEED_TABLES:
        if strict:
            results[table.model.__tablename__] = await seed_table(db, table, update_existing)
            continue
        try:
            async with db.begin_nested():  # 이 테이블만 되돌릴 수 있게 savepoint
                results[table.model.__tablename__] = await seed_table(db, table, update_existing)
        except SeedMismatchError as error:
            logger.error("기준 데이터 시드를 건너뜁니다. %s", error)
    return results


# 서버 시작 시 기준 데이터 시드 (main.py lifespan, create_all 직후)
# - 없는 id만 넣는다. 실패해도 서버 시작은 막지 않고 로그만 남긴다.
async def run_startup_seed() -> None:
    if not AUTO_SEED_BASE_DATA:
        return
    try:
        async with AsyncSessionLocal() as db:
            results = await seed_base_data(db, update_existing=False, strict=False)
            await db.commit()
        added = {table: counts[0] for table, counts in results.items() if counts[0]}
        if added:
            print(f"기준 데이터 시드: {added}")
    except Exception:
        logger.exception("기준 데이터 시드 실패 (서버는 계속 시작합니다)")
