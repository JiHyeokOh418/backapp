import math
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from fastapi import Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from app.repository.diary_repository import DiaryRepository, get_diary_repository
from app.service.care_task_service import CareTaskService, get_care_task_service
from app.enums.mission_enum import DIARY_MISSION_ID
from app.models.diary_model import Diary
from app.schema.common_schema import PageRequestDTO, PageResponseDTO
from app.schema.diary_schema import (
    DiaryCreateDTO,
    DiaryUpdateDTO,
    DiaryResponseDTO,
    DiaryCreateResponseDTO,
    DiaryStampDTO,
    DiaryItemResponseDTO,
    DiaryWeekDayDTO,
    DiaryWeekDTO,
    DiaryHomeResponseDTO,
)
from app.schema.calendar_schema import CalendarMoodDTO
from app.service.calendar_service import mood_level

KST = timezone(timedelta(hours=9)) # UTC+9

# 일기 화면의 "지난 일기"에 보여 줄 개수
RECENT_DIARY_LIMIT = 5

# DB가 받을 수 있는 offset 최댓값 (BigInteger)
MAX_OFFSET = 2**63 - 1


# 마음 일기 비즈니스 로직, 예외 처리, 트랜잭션 관리
class DiaryService:

    # care_task_service: 오늘 일기를 쓰면 '일기 쓰기' 일일목표 달성
    def __init__(self, repo: DiaryRepository, care_task_service: CareTaskService):
        self.repo = repo
        self.care_task_service = care_task_service


    # 날짜 -> 한국 시간 자정 (diary_date는 DateTime 컬럼이라 날짜를 자정으로 저장한다.)
    @staticmethod
    def _to_kst_start(day: date) -> datetime:
        return datetime(day.year, day.month, day.day, tzinfo=KST)


    # 날짜가 속한 주(월~일)의 월요일
    @staticmethod
    def _monday_of(day: date) -> date:
        return day - timedelta(days=day.weekday())


    # ORM -> 응답 DTO (날짜는 한국 시간 기준으로 변환)
    @staticmethod
    def _to_response(diary: Diary) -> DiaryResponseDTO:
        return DiaryResponseDTO(
            diary_id=diary.diary_id,
            diary_date=diary.diary_date.astimezone(KST).date(),
            content=diary.content,
            created_at=diary.created_at,
            updated_at=diary.updated_at
        )


    # 일기 목록 -> 카드 (그날 기분 기록을 한 번에 조회해서 붙인다)
    async def _to_items(self, user_id: int, diaries: list[Diary]) -> list[DiaryItemResponseDTO]:
        responses = [self._to_response(d) for d in diaries]
        records = await self.repo.find_emotion_records(user_id, [r.diary_date for r in responses])
        moods = {
            r.record_date: CalendarMoodDTO(score=r.mood_score, level=mood_level(r.mood_score), tag=r.mood_tag)
            for r in records
        }
        return [
            DiaryItemResponseDTO(**r.model_dump(), mood=moods.get(r.diary_date))
            for r in responses
        ]


    # 도장 정보 (일기 1개 = 도장 1개)
    # - 따로 저장하지 않고 삭제하지 않은 일기를 세므로, 일기를 지우면 도장도 사라진다.
    async def _get_stamp(self, user_id: int, day: date) -> DiaryStampDTO:
        monday = self._monday_of(day)
        week_count = await self.repo.count_diaries(
            user_id,
            self._to_kst_start(monday), self._to_kst_start(monday + timedelta(days=7))
        )
        return DiaryStampDTO(
            stamp_date=day,
            week_stamp_count=week_count,
            total_stamp_count=await self.repo.count_diaries(user_id)
        )


    # 일기 화면 (인사말, 이번 주 기록, 지난 일기)
    async def get_home(self, user_id: int) -> DiaryHomeResponseDTO:
        today = datetime.now(KST).date()
        monday = self._monday_of(today)

        # 하루 1개라서 한 주는 최대 7건
        week_diaries, _ = await self.repo.find_diaries(
            user_id, 0, 7,
            self._to_kst_start(monday), self._to_kst_start(monday + timedelta(days=7))
        )
        written = {d.diary_date.astimezone(KST).date(): d.diary_id for d in week_diaries}

        days = []
        for offset in range(7):
            day = monday + timedelta(days=offset)
            days.append(DiaryWeekDayDTO(
                date=day,
                is_today=day == today,
                has_diary=day in written,
                has_stamp=day in written,
                diary_id=written.get(day)
            ))

        recent, total = await self.repo.find_diaries(user_id, 0, RECENT_DIARY_LIMIT)

        return DiaryHomeResponseDTO(
            nickname=await self.repo.find_nickname(user_id),
            today=today,
            today_diary_id=written.get(today),
            week=DiaryWeekDTO(written_count=len(written), stamp_count=len(written), days=days),
            total_stamp_count=total,
            recent_diaries=await self._to_items(user_id, recent)
        )


    # 일기 작성 (작성하면 도장 1개)
    async def create_diary(self, user_id: int, dto: DiaryCreateDTO) -> DiaryCreateResponseDTO:
        today = datetime.now(KST).date()
        diary_date = dto.diary_date or today

        # 미래 날짜 일기는 쓸 수 없다.
        if diary_date > today:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="미래 날짜의 일기는 작성할 수 없습니다."
            )

        try:
            diary = await self.repo.create_diary(user_id, self._to_kst_start(diary_date), dto.content)
        except IntegrityError:
            raise self._duplicate()

        # 미션 달성 전에 응답을 먼저 만든다 (rollback 시 객체 만료 대비)
        response = self._to_response(diary)
        result = DiaryCreateResponseDTO(
            **response.model_dump(), stamp=await self._get_stamp(user_id, response.diary_date)
        )

        # 오늘 일기일 때만 '일기 쓰기' 달성 (지난 날짜 일기는 제외, 실패해도 일기 저장은 성공)
        if diary_date == today:
            await self.care_task_service.complete_mission_safely(user_id, DIARY_MISSION_ID)
        return result


    # 일기 목록 (month: "YYYY-MM"이면 해당 월만)
    async def get_diaries(
        self, user_id: int, page: PageRequestDTO, month: str | None = None
    ) -> PageResponseDTO[DiaryItemResponseDTO]:
        start = end = None
        if month:
            try:
                year, mon = (int(x) for x in month.split("-"))
                if not 1900 <= year <= 9998:    # 너무 크거나 작은 연도는 날짜 계산 오류(500)가 난다.
                    raise ValueError
                first = date(year, mon, 1)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="month는 YYYY-MM 형식이어야 합니다."
                )
            start = self._to_kst_start(first)
            end = self._to_kst_start(first + timedelta(days=monthrange(year, mon)[1]))

        offset = min(page.offset, MAX_OFFSET)    # 너무 큰 값은 빈 목록이 되게 줄인다.
        diaries, total = await self.repo.find_diaries(user_id, offset, page.limit, start, end)

        return PageResponseDTO(
            total_count=total,
            total_pages=math.ceil(total / page.limit),
            offset=page.offset,
            limit=page.limit,
            items=await self._to_items(user_id, diaries)
        )


    # 일기 상세
    async def get_diary(self, user_id: int, diary_id: int) -> DiaryResponseDTO:
        diary = await self.repo.find_diary(user_id, diary_id)
        if not diary:
            raise self._not_found()
        return self._to_response(diary)


    # 일기 수정 (보낸 값만 수정)
    async def update_diary(self, user_id: int, diary_id: int, dto: DiaryUpdateDTO) -> DiaryResponseDTO:
        update_data = dto.model_dump(exclude_unset=True, exclude_none=True)

        if "diary_date" in update_data:
            if update_data["diary_date"] > datetime.now(KST).date():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="미래 날짜의 일기는 작성할 수 없습니다."
                )
            update_data["diary_date"] = self._to_kst_start(update_data["diary_date"])

        try:
            diary = await self.repo.update_diary(user_id, diary_id, update_data)
        except IntegrityError:
            raise self._duplicate()
        if not diary:
            raise self._not_found()
        return self._to_response(diary)


    # 일기 삭제
    async def delete_diary(self, user_id: int, diary_id: int) -> None:
        if not await self.repo.delete_diary(user_id, diary_id, datetime.now(KST)):
            raise self._not_found()


    # 같은 날짜에 이미 일기가 있을 때 (하루 1개: DB의 부분 UNIQUE 인덱스 위반) - 409
    @staticmethod
    def _duplicate() -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="이미 이 날짜에 쓴 일기가 있습니다."
        )


    # 없거나 남의 일기이거나 삭제된 일기는 모두 404 (존재 여부를 노출하지 않는다.)
    @staticmethod
    def _not_found() -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="일기가 존재하지 않습니다."
        )



def get_diary_service(
    repo: DiaryRepository = Depends(get_diary_repository),
    care_task_service: CareTaskService = Depends(get_care_task_service)
) -> DiaryService:
    return DiaryService(repo, care_task_service)
