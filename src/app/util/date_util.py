import calendar
import os
from datetime import date, datetime, time, timedelta, timezone

KST = timezone(timedelta(hours=9)) # UTC+9

# 서비스 하루(사용자가 느끼는 하루)가 바뀌는 시각. 기본 새벽 4시 -> 하루 = [04:00, 다음날 04:00)
# - 아직 잠들지 않은 새벽 1~2시는 사용자에게 "오늘"이므로 자정이 아니라 이 시각에 하루를 나눈다.
# - 서비스 하루: AI 세션, 미션, 포인트 일일 상한, 놀아주기 횟수, 일기 기본 날짜, 기분 기록, 캘린더 "오늘" 등
# - 사전적 하루(자정 기준, kst_day_range / today_kst): 진료 예약·의사 일정, 나이·생년월일 검증 등 실제 날짜가 중요한 곳
DAY_RESET_HOUR = int(os.getenv("DAY_RESET_HOUR", "4"))


# KST 기준 하루 [시작, 다음날 시작)
def kst_day_range(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=KST)
    return start, start + timedelta(days=1)


# 오늘 날짜 (KST)
def today_kst() -> date:
    return datetime.now(KST).date()


# day에서 months개월 뒤(음수면 앞) 같은 날 (그 달에 없는 날이면 말일로: 5/31 - 3개월 -> 2/28)
def add_months(day: date, months: int) -> date:
    year, month_index = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month_index + 1, min(day.day, calendar.monthrange(year, month_index + 1)[1]))


# "2026-11" -> (그 달 1일, 다음 달 1일)
def month_range(month: str) -> tuple[date, date]:
    first_day = date(*map(int, month.split("-")), 1)
    return first_day, add_months(first_day, 1)

# 지금 시각(KST)
def now_kst() -> datetime:
    return datetime.now(KST)

# day가 있는 주 [월요일, 다음 주 월요일) - 이번주 돌아보기
def week_range(day:date) -> tuple[date,date]:
    monday = day - timedelta(days = day.weekday())
    return monday, monday + timedelta(days=7)


# 시각 at이 속한 서비스 하루 (DAY_RESET_HOUR 기준, KST)
# - 예: 12/5 01:30 -> 12/4, 12/5 04:00 -> 12/5
# - at은 timezone이 있는 datetime이어야 한다. (DB의 DateTime(timezone=True) 값, now_kst() 등)
def service_day(at: datetime) -> date:
    if at.tzinfo is None:
        raise ValueError("service_day에는 timezone이 있는 datetime이 필요합니다.")
    return (at.astimezone(KST) - timedelta(hours=DAY_RESET_HOUR)).date()


# 오늘의 서비스 하루 (KST, DAY_RESET_HOUR 기준)
def service_today() -> date:
    return service_day(now_kst())


# 서비스 하루 day의 시각 범위 [day DAY_RESET_HOUR시, 다음날 DAY_RESET_HOUR시) (KST)
# - DB 조회 조건(start <= 시각 < end)에 쓴다. kst_day_range의 서비스 하루 버전
def service_day_range(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(hour=DAY_RESET_HOUR), tzinfo=KST)
    return start, start + timedelta(days=1)


