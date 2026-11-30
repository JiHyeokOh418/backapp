from enum import Enum

class MissionType(str, Enum):
    DAILY_GOAL = "daily_goal"
    ALL_CLEAR_BONUS = "all_clear_bonus"
    ETC = "etc"

class MissionCategory(str, Enum):
    BODY = "body"
    HABIT = "habit"
    MIND = "mind"

# 일일목표 미션 id (하드코딩). tests/seed_base_data.py가 이 id로 넣으므로 바꾸면 시드도 같이 바꾼다.
# - 각 기능 서비스가 자기 작업을 commit한 뒤 CareTaskService.complete_mission_safely(user_id, id)로 달성한다.
DAILY_LOGIN_MISSION_ID = 1      # 일일 접속 - GET /users/me (그날 첫 호출)
CHAT_MISSION_ID = 2             # AI 상담 - 그 세션의 첫 사용자 메시지 저장
EMOTION_MISSION_ID = 3          # 감정 기록 - 오늘 날짜 마음 기록 작성
DIARY_MISSION_ID = 4            # 일기 쓰기 - 오늘 날짜 일기 작성
PLAY_MISSION_ID = 5             # 놀아주기 - 마이룸 놀아주기
ALL_CLEAR_BONUS_MISSION_ID = 6  # 모두 완료 보너스 (complete_mission이 mission_type으로 찾는다)

# 자동 완료 목표 이름 (tests/seed_base_data.py 의 이름과 같아야 한다)
AUTO_MISSION = {"login": "일일 접속", "chat": "마음이와 대화하기", "emotion": "마음 기록",
                "diary": "한 줄 일기 쓰기", "play": "마음이와 놀아주기"}
AUTO_MISSION_NAMES = set(AUTO_MISSION.values())
