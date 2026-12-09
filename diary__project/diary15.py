"""
일기쓰기 모바일 앱 - 단일 파일 백엔드 

피그마 "마음 일기" 화면에 필요한 기능을 파일 하나에 정리했습니다.
DB 없이 메모리에 저장하므로 서버를 끄면 일기가 사라지고, 로그인은 없습니다.

[화면과 API]
    첫 화면 (인사말, 이번 주 기록, 지난 일기)    GET    /diaries/home
    오늘 일기 쓰기                               POST   /diaries
    전체보기 (월별 보기, 나눠 보기)              GET    /diaries?month=2026-11&offset=0&limit=20
    일기 1개 보기                                GET    /diaries/{diary_id}
    일기 고치기 (보낸 값만)                      PATCH  /diaries/{diary_id}
    일기 지우기                                  DELETE /diaries/{diary_id}
    기분 남기기 (카드의 "평온", "보통" 배지)     PUT    /moods/{날짜}

[규칙]
    - 일기는 하루에 1개입니다. 같은 날짜에 또 쓰면 409 (existingDiaryId 로 고치기 화면에 보냅니다)
    - 쓸 수 있는 날짜는 오늘부터 7일 전까지입니다. (한국 시간 기준)
    - 본문은 앞뒤 공백을 지운 뒤 1~5000자입니다.
    - 지운 일기는 삭제 시각만 기록합니다. 그 날짜에는 다시 쓸 수 있습니다.

[서버 오류(500) 방지]

    - 저장할 수 없는 문자(NUL, 잘린 이모지)는 지우고 저장합니다.
    - 날짜는 1900-01-01 부터, 일기 ID 는 1 이상 BigInteger 범위만 받습니다.
    - 입력 오류(422) 응답에는 보낸 값을 다시 담지 않습니다.

    
실행: 이 파일이 있는 폴더에
    conda activate backapp
    cd diary__project
    uvicorn diary15:app --reload --port 10001
Swagger: http://localhost:10001/docs


"""
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from itertools import count
from typing import Annotated, Generic, Literal, TypeVar

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel


# ──────────────────────────────── 설정 ────────────────────────────────

KST = timezone(timedelta(hours=9))  # UTC+9
DIARY_CONTENT_MAX = 5000            # 본문 최대 글자 수
MIN_DATE = date(1900, 1, 1)         # 받을 수 있는 가장 이른 날짜
MAX_ID = 2**63 - 1                  # DB BigInteger 최댓값
PAST_DAYS_LIMIT = 7                 # 지난 날짜는 오늘부터 며칠 전까지 쓸 수 있는지
RECENT_DIARY_LIMIT = 5              # 일기 화면의 "지난 일기" 개수
NICKNAME = "숨표"                   # 로그인이 없어서 고정값 사용


# 오늘 날짜 (KST 기준)
def today_kst() -> date:
    return datetime.now(KST).date()


# 저장하거나 응답에 담을 수 없는 문자(NUL, 짝 없는 surrogate)를 지운다.
def remove_unstorable(value: object) -> object:
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    return value


# ──────────────────────────────── DTO ────────────────────────────────

T = TypeVar("T")
MoodLevel = Literal["good", "neutral", "bad"]

# 일기 본문: 저장할 수 없는 문자와 앞뒤 공백을 지운 뒤 1~5000자 (공백만 있으면 422)
DiaryContent = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=DIARY_CONTENT_MAX),
    BeforeValidator(remove_unstorable)    # StringConstraints 뒤에 둬야 두 규칙이 모두 적용된다.
]

# 일기 날짜
DiaryDate = Annotated[date, Field(ge=MIN_DATE)]


# 공통 DTO: JSON 은 camelCase (diaryDate), 파이썬 코드는 snake_case (diary_date)
class BaseDTO(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)


# 공통 응답 래퍼
class ApiResponseDTO(BaseDTO, Generic[T]):
    success: bool
    message: str
    data: T | None = None


# 페이지 응답
class PageResponseDTO(BaseDTO, Generic[T]):
    total_count: int
    total_pages: int
    offset: int
    limit: int
    items: list[T]


# 일기 작성 요청 (diaryDate 를 보내지 않으면 오늘 일기)
class DiaryCreateDTO(BaseDTO):
    model_config = ConfigDict(extra="forbid")    # 모르는 필드(오타)는 422

    diary_date: DiaryDate | None = None
    content: DiaryContent


# 일기 수정 요청 (보낸 값만 수정)
class DiaryUpdateDTO(BaseDTO):
    model_config = ConfigDict(extra="forbid")

    diary_date: DiaryDate | None = None
    content: DiaryContent | None = None


# 일기 응답
class DiaryResponseDTO(BaseDTO):
    diary_id: int
    diary_date: date
    content: str
    created_at: datetime
    updated_at: datetime | None = None    # 고친 적이 없으면 null


# 기분 남기기 요청 (1: 매우 나쁨 ~ 5: 매우 좋음)
class MoodUpdateDTO(BaseDTO):
    score: int = Field(ge=1, le=5)


# 그날 기분 (level: 4~5 good, 3 neutral, 1~2 bad)
class MoodResponseDTO(BaseDTO):
    score: int
    level: MoodLevel


# 일기 카드 1장 (목록, 지난 일기)
class DiaryItemResponseDTO(DiaryResponseDTO):
    mood: MoodResponseDTO | None = None    # 기분 기록이 없으면 null


# 이번 주 기록의 하루 칸
class DiaryWeekDayDTO(BaseDTO):
    date: date
    is_today: bool
    has_diary: bool
    diary_id: int | None = None


# 이번 주 기록 (월요일 ~ 일요일)
class DiaryWeekDTO(BaseDTO):
    written_count: int            # "4일 작성"
    days: list[DiaryWeekDayDTO]   # 항상 7칸


# 일기 화면 응답
class DiaryHomeResponseDTO(BaseDTO):
    nickname: str | None = None          # 인사말용
    today: date                          # 오늘 (KST)
    today_diary_id: int | None = None    # 있으면 "오늘 일기 쓰기" 대신 고치기로 이동
    week: DiaryWeekDTO
    recent_diaries: list[DiaryItemResponseDTO]  # 최신 날짜순 (오늘 일기 포함)


# ──────────────────────────────── 모델 ────────────────────────────────

# 저장되는 일기 1건 (나중에 SQLAlchemy 모델로 바꿀 부분)
@dataclass
class Diary:
    diary_id: int
    diary_date: date
    content: str
    created_at: datetime
    updated_at: datetime | None = None
    deleted_at: datetime | None = None


# ──────────────────────────────── 레포지토리 (저장/조회만) ────────────────────────────────

# 메모리 저장소 (나중에 PostgreSQL 로 바꿀 부분)
class DiaryRepository:

    def __init__(self):
        self.diaries: dict[int, Diary] = {}
        self.sequence = count(1)
        self.moods: dict[date, int] = {}    # 날짜 -> 기분 점수


    # 일기 저장
    def create_diary(self, diary_date: date, content: str) -> Diary:
        diary = Diary(next(self.sequence), diary_date, content, datetime.now(KST))
        self.diaries[diary.diary_id] = diary
        return diary


    # 삭제하지 않은 일기 전체 (최근 날짜부터)
    def find_diaries(self) -> list[Diary]:
        alive = [d for d in self.diaries.values() if d.deleted_at is None]
        return sorted(alive, key=lambda d: d.diary_date, reverse=True)


    # 단건 조회 (삭제한 일기 제외)
    def find_diary(self, diary_id: int) -> Diary | None:
        diary = self.diaries.get(diary_id)
        if diary is None or diary.deleted_at is not None:
            return None
        return diary


    # 날짜로 조회 (하루 1개 확인용)
    def find_by_date(self, diary_date: date) -> Diary | None:
        return next((d for d in self.find_diaries() if d.diary_date == diary_date), None)


    # 수정
    def update_diary(self, diary: Diary, update_data: dict) -> Diary:
        for key, value in update_data.items():
            setattr(diary, key, value)
        diary.updated_at = datetime.now(KST)
        return diary


    # 삭제 (soft delete)
    def delete_diary(self, diary: Diary) -> None:
        diary.deleted_at = datetime.now(KST)


    # 기분 저장 (하루 1개, 다시 남기면 덮어쓴다)
    def save_mood(self, record_date: date, score: int) -> None:
        self.moods[record_date] = score


    # 그날 기분 점수
    def find_mood(self, record_date: date) -> int | None:
        return self.moods.get(record_date)


# ──────────────────────────────── 서비스 (규칙과 예외 처리) ────────────────────────────────

class DiaryService:

    def __init__(self, repo: DiaryRepository):
        self.repo = repo


    # 일기 화면 (인사말, 이번 주 기록, 지난 일기)
    def get_home(self) -> DiaryHomeResponseDTO:
        today = today_kst()
        monday = today - timedelta(days=today.weekday())

        days = []
        for offset in range(7):
            day = monday + timedelta(days=offset)
            diary = self.repo.find_by_date(day)
            days.append(DiaryWeekDayDTO(
                date=day,
                is_today=day == today,
                has_diary=diary is not None,
                diary_id=diary.diary_id if diary else None
            ))

        return DiaryHomeResponseDTO(
            nickname=NICKNAME,
            today=today,
            today_diary_id=days[today.weekday()].diary_id,
            week=DiaryWeekDTO(written_count=sum(d.has_diary for d in days), days=days),
            recent_diaries=[self._to_item(d) for d in self.repo.find_diaries()[:RECENT_DIARY_LIMIT]]
        )


    # 일기 작성 (하루 1개)
    def create_diary(self, dto: DiaryCreateDTO) -> DiaryResponseDTO:
        diary_date = dto.diary_date or today_kst()
        self._check_date(diary_date)
        self._check_duplicate(diary_date)
        diary = self.repo.create_diary(diary_date, dto.content)
        return DiaryResponseDTO.model_validate(diary)


    # 일기 목록 (month: "YYYY-MM" 이면 해당 월만)
    def get_diaries(self, offset: int, limit: int, month: str | None) -> PageResponseDTO[DiaryItemResponseDTO]:
        diaries = self.repo.find_diaries()

        if month:
            year, mon = self._parse_month(month)
            diaries = [d for d in diaries if (d.diary_date.year, d.diary_date.month) == (year, mon)]

        return PageResponseDTO[DiaryItemResponseDTO](
            total_count=len(diaries),
            total_pages=math.ceil(len(diaries) / limit),
            offset=offset,
            limit=limit,
            items=[self._to_item(d) for d in diaries[offset:offset + limit]]
        )


    # 일기 상세
    def get_diary(self, diary_id: int) -> DiaryResponseDTO:
        return DiaryResponseDTO.model_validate(self._get_or_404(diary_id))


    # 일기 수정 (보낸 값만 수정)
    def update_diary(self, diary_id: int, dto: DiaryUpdateDTO) -> DiaryResponseDTO:
        diary = self._get_or_404(diary_id)
        update_data = dto.model_dump(exclude_unset=True, exclude_none=True)

        # 날짜를 바꿀 때만 날짜 규칙을 확인한다. (오래된 일기의 본문 수정은 허용)
        new_date = update_data.get("diary_date")
        if new_date and new_date != diary.diary_date:
            self._check_date(new_date)
            self._check_duplicate(new_date)

        if update_data:
            diary = self.repo.update_diary(diary, update_data)
        return DiaryResponseDTO.model_validate(diary)


    # 일기 삭제
    def delete_diary(self, diary_id: int) -> None:
        self.repo.delete_diary(self._get_or_404(diary_id))


    # 기분 남기기 (일기와 같은 날짜 규칙)
    def save_mood(self, record_date: date, dto: MoodUpdateDTO) -> MoodResponseDTO:
        self._check_date(record_date)
        self.repo.save_mood(record_date, dto.score)
        return self._to_mood(dto.score)


    # 일기 -> 카드 (그날 기분을 붙인다)
    def _to_item(self, diary: Diary) -> DiaryItemResponseDTO:
        score = self.repo.find_mood(diary.diary_date)
        return DiaryItemResponseDTO(
            **DiaryResponseDTO.model_validate(diary).model_dump(),
            mood=None if score is None else self._to_mood(score)
        )


    # 점수 -> 기분 3단계
    @staticmethod
    def _to_mood(score: int) -> MoodResponseDTO:
        level = "good" if score >= 4 else "neutral" if score == 3 else "bad"
        return MoodResponseDTO(score=score, level=level)


    # "YYYY-MM" -> (연, 월), 형식이 틀리면 400
    @staticmethod
    def _parse_month(month: str) -> tuple[int, int]:
        try:
            year, mon = (int(x) for x in month.split("-"))
            first = date(year, mon, 1)
            if first < MIN_DATE:
                raise ValueError
        except (ValueError, OverflowError):    # OverflowError: 터무니없이 큰 숫자
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="month는 YYYY-MM 형식이어야 합니다."
            )
        return first.year, first.month


    # 없거나 삭제한 일기는 404
    def _get_or_404(self, diary_id: int) -> Diary:
        diary = self.repo.find_diary(diary_id)
        if diary is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="일기가 존재하지 않습니다.")
        return diary


    # 쓸 수 있는 날짜인지 확인: (오늘 - 7일) ~ 오늘
    @staticmethod
    def _check_date(diary_date: date) -> None:
        today = today_kst()
        if diary_date > today:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="미래 날짜의 일기는 작성할 수 없습니다."
            )
        if diary_date < today - timedelta(days=PAST_DAYS_LIMIT):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"지난 일기는 최근 {PAST_DAYS_LIMIT}일까지만 작성할 수 있습니다."
            )


    # 같은 날짜에 일기가 있으면 409 (프론트는 existingDiaryId 로 고치기 화면으로 보낸다)
    def _check_duplicate(self, diary_date: date) -> None:
        existing = self.repo.find_by_date(diary_date)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": "이미 이 날짜에 쓴 일기가 있습니다.",
                    "existingDiaryId": existing.diary_id,
                },
            )


# 저장소는 서버가 켜져 있는 동안 하나만 사용한다.
diary_repository = DiaryRepository()


def get_diary_service() -> DiaryService:
    return DiaryService(diary_repository)


# ──────────────────────────────── API ────────────────────────────────

router = APIRouter()
mood_router = APIRouter()

# 일기 ID
DiaryId = Annotated[int, Path(ge=1, le=MAX_ID)]


# 1. 일기 쓰기
@router.post(
    "",
    summary="일기 쓰기 (하루 1개)",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiResponseDTO[DiaryResponseDTO]
)
async def create_diary(dto: DiaryCreateDTO, service: DiaryService = Depends(get_diary_service)):
    data = service.create_diary(dto)
    return ApiResponseDTO(success=True, message="일기 작성 완료", data=data)


# 2. 일기 목록 (최근 날짜부터)
@router.get(
    "",
    summary="일기 목록",
    response_model=ApiResponseDTO[PageResponseDTO[DiaryItemResponseDTO]]
)
async def get_diaries(
    month: str | None = Query(default=None, description="YYYY-MM 형식, 없으면 전체"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    service: DiaryService = Depends(get_diary_service)
):
    data = service.get_diaries(offset, limit, month)
    return ApiResponseDTO(success=True, message="일기 목록 조회 완료", data=data)


# 3. 일기 화면 ("/{diary_id}" 보다 먼저 선언해야 한다)
@router.get("/home", summary="일기 화면", response_model=ApiResponseDTO[DiaryHomeResponseDTO])
async def get_diary_home(service: DiaryService = Depends(get_diary_service)):
    data = service.get_home()
    return ApiResponseDTO(success=True, message="일기 화면 조회 완료", data=data)


# 4. 일기 상세
@router.get("/{diary_id}", summary="일기 상세", response_model=ApiResponseDTO[DiaryResponseDTO])
async def get_diary(diary_id: DiaryId, service: DiaryService = Depends(get_diary_service)):
    data = service.get_diary(diary_id)
    return ApiResponseDTO(success=True, message="일기 조회 완료", data=data)


# 5. 일기 고치기
@router.patch("/{diary_id}", summary="일기 고치기", response_model=ApiResponseDTO[DiaryResponseDTO])
async def update_diary(
    diary_id: DiaryId,
    dto: DiaryUpdateDTO,
    service: DiaryService = Depends(get_diary_service)
):
    data = service.update_diary(diary_id, dto)
    return ApiResponseDTO(success=True, message="일기 수정 완료", data=data)


# 6. 일기 삭제
@router.delete("/{diary_id}", summary="일기 삭제", response_model=ApiResponseDTO)
async def delete_diary(diary_id: DiaryId, service: DiaryService = Depends(get_diary_service)):
    service.delete_diary(diary_id)
    return ApiResponseDTO(success=True, message="일기 삭제 완료")


# 7. 기분 남기기
@mood_router.put("/{record_date}", summary="기분 남기기", response_model=ApiResponseDTO[MoodResponseDTO])
async def save_mood(
    record_date: date,
    dto: MoodUpdateDTO,
    service: DiaryService = Depends(get_diary_service)
):
    data = service.save_mood(record_date, dto)
    return ApiResponseDTO(success=True, message="기분 저장 완료", data=data)


# ──────────────────────────────── 앱 ────────────────────────────────

app = FastAPI(title="Diary API", version="0.4.0")


# 입력 오류(422): 보낸 값을 그대로 돌려주면 잘린 이모지 때문에 500이 나므로, 위치와 이유만 담는다.
@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    errors = [
        {
            "type": error["type"],
            "loc": [remove_unstorable(part) for part in error["loc"]],
            "msg": remove_unstorable(error["msg"]),
        }
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


app.include_router(router, prefix="/diaries", tags=["diaries"])
app.include_router(mood_router, prefix="/moods", tags=["moods"])
