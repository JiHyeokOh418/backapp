from datetime import date, datetime
from fastapi import Depends
from sqlalchemy import select, func, literal_column
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.infrastructure.postgresql import get_postgresql_db

# 모델, ORM
from app.models.user_model import User
from app.models.character_model import Character
from app.models.character_position_model import CharacterPosition
from app.models.myroom_entity_model import MyroomEntity
from app.models.item_model import Item
from app.models.user_item_model import UserItem
from app.models.flower_model import Flower
from app.models.user_flower_model import UserFlower
from app.models.expression_model import Expression
from app.models.user_expression_model import UserExpression
from app.models.care_action_log_model import CareActionLog
from app.enums.item_enum import ItemCategory
from app.enums.common_enum import Season
from app.enums.expression_enum import ExpressionCategory
from app.enums.care_action_log_enum import CareActionLogActionType


# 마이룸(캐릭터·가구 배치·아이템 가방·상점·도감) DB 접근 - 조회/저장만 담당, 비즈니스 규칙은 service에서 처리
# - 함수 안에서 commit하지 않는다. (flush까지만)
# - 포인트 차감 + 아이템 지급, 경험치 + 꽃 도감처럼 여러 테이블을 한 번에 저장해야 해서 commit 시점은 service가 commit()으로 정한다.
class MyroomRepository:

    # 생성자 주입
    def __init__(self, db: AsyncSession):
        self.db = db

    async def commit(self) -> None:
        await self.db.commit()

    async def rollback(self) -> None:
        await self.db.rollback()


    # ===== 회원 =====

    # 1. 회원 조회 (계정 레벨·경험치 확인/변경용) - 탈퇴한 회원 제외
    # - 경험치를 바꿀 때는 캐릭터를 먼저 잠그므로(회원당 캐릭터 1개) 회원을 따로 잠그지 않는다.
    async def find_user(self, user_id: int) -> User | None:
        query = select(User).where(User.id == user_id, User.deleted_at.is_(None))
        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # ===== 캐릭터 =====

    # 2. 내 캐릭터 조회 (위치·꽃·기분 표정 같이 로드, 잠금 없음)
    # - 회원당 1개지만 user_id 유니크 제약이 없어서 가장 먼저 만든 캐릭터를 쓴다.
    async def find_character(self, user_id: int) -> Character | None:
        query = (
            select(Character)
            .where(Character.user_id == user_id)
            .options(
                selectinload(Character.position),
                selectinload(Character.current_flower),
                selectinload(Character.mood_expression),
            )
            .order_by(Character.character_id)
            .limit(1)
        )
        result = await self.db.execute(query)
        return result.scalars().first()

    # 3. 내 캐릭터 조회 + 잠금 (상호작용·배치 변경 동안 같은 회원의 다른 요청은 기다린다)
    # - 경험치·배고픔·꼬질함 동시 변경, 놀아주기 횟수 초과, 가구 겹침 검사 통과 후 겹침을 막는다.
    # - 응답에 바로 쓰도록 위치·꽃·기분 표정도 같이 로드한다.
    async def lock_character(self, user_id: int) -> Character | None:
        query = (
            select(Character)
            .where(Character.user_id == user_id)
            .options(
                selectinload(Character.position),
                selectinload(Character.current_flower),
                selectinload(Character.mood_expression),
            )
            .order_by(Character.character_id)
            .limit(1)
            .with_for_update(of=Character)
        )
        result = await self.db.execute(query)
        return result.scalars().first()

    # 4. 캐릭터 위치 저장 (없으면 추가, 있으면 좌표만 변경)
    async def upsert_character_position(self, character_id: int, x: float, y: float) -> None:
        query = insert(CharacterPosition).values(character_id=character_id, x=x, y=y)
        query = query.on_conflict_do_update(
            index_elements=[CharacterPosition.character_id],
            set_={"x": x, "y": y, "updated_at": func.now()}
        )
        await self.db.execute(query)


    # ===== 가구 배치 =====

    # 5. 마이룸에 배치한 가구 전부 (아이템 정보·바닥 크기 같이 로드)
    async def find_entities(self, user_id: int) -> list[MyroomEntity]:
        query = (
            select(MyroomEntity)
            .where(MyroomEntity.user_id == user_id)
            .options(selectinload(MyroomEntity.item))
            .order_by(MyroomEntity.created_at)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 6. 배치한 가구 1개
    async def find_entity(self, user_id: int, item_id: int) -> MyroomEntity | None:
        query = select(MyroomEntity).where(
            MyroomEntity.user_id == user_id,
            MyroomEntity.holding_item_id == item_id
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    # 7. 가구 배치 저장 (없으면 추가, 있으면 좌표만 변경)
    async def upsert_entity(self, user_id: int, item_id: int, x: float, y: float) -> None:
        query = insert(MyroomEntity).values(user_id=user_id, holding_item_id=item_id, x=x, y=y)
        query = query.on_conflict_do_update(
            index_elements=[MyroomEntity.user_id, MyroomEntity.holding_item_id],
            set_={"x": x, "y": y, "updated_at": func.now()}
        )
        await self.db.execute(query)

    # 7-1. 배치한 가구 회수 (마이룸에서 빼기, 아이템은 가방에 그대로 남는다). 회수했으면 True
    async def delete_entity(self, user_id: int, item_id: int) -> bool:
        query = MyroomEntity.__table__.delete().where(
            MyroomEntity.user_id == user_id,
            MyroomEntity.holding_item_id == item_id
        )
        result = await self.db.execute(query)
        return result.rowcount == 1


    # ===== 아이템 (기준 데이터) =====

    # 8. 아이템 1개
    async def find_item(self, item_id: int) -> Item | None:
        query = select(Item).where(Item.item_id == item_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    # 9. 상점 판매 목록 - 판매 중(is_active)이고, 계절 아이템이면 seasons 안의 계절만 (season NULL = 항상 판매)
    # - 무제한 기본 아이템은 살 필요가 없으므로 뺀다.
    # - 레벨 잠김·보유 여부 표시는 service에서 붙인다.
    async def find_shop_items(self, seasons: list[Season]) -> list[Item]:
        query = (
            select(Item)
            .where(
                Item.is_active.is_(True),
                Item.is_unlimited.is_(False),
                Item.season.is_(None) | Item.season.in_(seasons)
            )
            .order_by(Item.category, Item.price, Item.item_id)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 10. 도감에 보여줄 한 분류의 아이템 (아이템 ID 순)
    # - 판매 중인 아이템 + 판매 중단됐어도 이 사용자가 한 번이라도 얻은 아이템
    # - 얻은 적 있는 아이템이 판매 중단 때문에 도감에서 사라지지 않게 한다.
    # - 무제한 기본 아이템은 모으는 대상이 아니라 뺀다.
    async def find_collection_items(self, user_id: int, category: ItemCategory) -> list[Item]:
        acquired = select(UserItem.item_id).where(UserItem.user_id == user_id)
        query = (
            select(Item)
            .where(
                Item.category == category,
                Item.is_unlimited.is_(False),
                Item.is_active.is_(True) | Item.item_id.in_(acquired)
            )
            .order_by(Item.item_id)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 10-1. 무제한 기본 아이템 (사용 중인 것만, 아이템 ID 순) - 가방에 항상 보여준다
    async def find_unlimited_items(self) -> list[Item]:
        query = (
            select(Item)
            .where(Item.is_unlimited.is_(True), Item.is_active.is_(True))
            .order_by(Item.item_id)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())


    # ===== 아이템 가방 (user_items: 가방 + 간식 도감 겸용, 줄은 지우지 않는다) =====

    # 11. 내 아이템 목록 (아이템 정보 같이 로드)
    # - owned_only=True: 가방 (quantity > 0), False: 한 번이라도 얻은 것 전부 (간식 도감)
    # - category를 주면 그 분류만
    async def find_user_items(
        self, user_id: int, owned_only: bool = True, category: ItemCategory | None = None
    ) -> list[UserItem]:
        query = (
            select(UserItem)
            .join(Item, Item.item_id == UserItem.item_id)
            .where(UserItem.user_id == user_id)
            .options(selectinload(UserItem.item))
        )
        if owned_only:
            query = query.where(UserItem.quantity > 0)
        if category is not None:
            query = query.where(Item.category == category)
        query = query.order_by(Item.category, UserItem.acquired_at, UserItem.item_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 12. 내 아이템 1줄 (보유 확인용, 잠금 없음)
    async def find_user_item(self, user_id: int, item_id: int) -> UserItem | None:
        query = select(UserItem).where(UserItem.user_id == user_id, UserItem.item_id == item_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    # 13. 아이템 지급 (구매) - 처음이면 1줄 추가, 이미 있으면 개수·모은 개수만 늘린다. 지급 후 줄을 돌려준다.
    # - UNIQUE 아이템 중복 구매 거절은 service에서 먼저 확인한다.
    async def add_user_item(self, user_id: int, item_id: int, amount: int) -> UserItem:
        query = insert(UserItem).values(
            user_id=user_id, item_id=item_id, quantity=amount, total_acquired=amount
        )
        query = query.on_conflict_do_update(
            constraint="uq_user_items_user_id_item_id",
            set_={
                "quantity": UserItem.quantity + amount,
                "total_acquired": UserItem.total_acquired + amount,
                "updated_at": func.now()
            }
        ).returning(UserItem)
        result = await self.db.execute(query.execution_options(populate_existing=True))
        return result.scalar_one()

    # 14. 아이템 1개 사용 - 남은 개수가 있을 때만 1 줄인다. 줄였으면 True
    # - 조건부 UPDATE라 동시에 두 번 써도 개수가 음수가 되지 않는다. 줄은 0개여도 남긴다(간식 도감).
    async def use_user_item(self, user_id: int, item_id: int) -> bool:
        query = (
            UserItem.__table__.update()
            .where(
                UserItem.user_id == user_id,
                UserItem.item_id == item_id,
                UserItem.quantity > 0
            )
            .values(quantity=UserItem.quantity - 1, updated_at=func.now())
        )
        result = await self.db.execute(query)
        return result.rowcount == 1


    # ===== 꽃 도감 =====

    # 15. 꽃 전체 (도감 번호 순)
    async def find_flowers(self) -> list[Flower]:
        query = select(Flower).order_by(Flower.flower_no, Flower.flower_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 16. 내가 피운 꽃 전부
    async def find_user_flowers(self, user_id: int) -> list[UserFlower]:
        query = select(UserFlower).where(UserFlower.user_id == user_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 17. 그 계절 꽃 중 아직 도감에 없는 꽃 (다음 꽃 후보)
    async def find_uncollected_flowers(self, user_id: int, season: Season) -> list[Flower]:
        collected = select(UserFlower.flower_id).where(UserFlower.user_id == user_id)
        query = (
            select(Flower)
            .where(Flower.season == season, Flower.flower_id.not_in(collected))
            .order_by(Flower.flower_no)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 18. 그 계절 꽃 전부 (계절 꽃을 다 모았을 때 COMMON 꽃 후보)
    async def find_flowers_by_season(self, season: Season) -> list[Flower]:
        query = select(Flower).where(Flower.season == season).order_by(Flower.flower_no)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 19. 꽃 도감 등록 (만개 시점) - 처음이면 추가, 이미 있으면 만개한 날만 갱신. 처음 등록이면 True
    async def upsert_user_flower(self, user_id: int, flower_id: int, bloomed_at: datetime) -> bool:
        query = insert(UserFlower).values(user_id=user_id, flower_id=flower_id, bloomed_at=bloomed_at)
        query = query.on_conflict_do_update(
            constraint="uq_user_flowers_user_id_flower_id",
            set_={"bloomed_at": bloomed_at}
        ).returning(literal_column("xmax = 0"))   # PostgreSQL: 새로 넣은 줄이면 xmax = 0
        result = await self.db.execute(query)
        return bool(result.scalar_one())


    # ===== 표정 도감 =====

    # 20. 표정 전체 (분류 → id 순)
    async def find_expressions(self) -> list[Expression]:
        query = select(Expression).order_by(Expression.category, Expression.expression_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 21. 그 분류의 표정 전부 (오늘의 기분 후보 = mood)
    async def find_expressions_by_category(self, category: ExpressionCategory) -> list[Expression]:
        query = select(Expression).where(Expression.category == category).order_by(Expression.expression_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 22. 내가 본 표정 전부
    async def find_user_expressions(self, user_id: int) -> list[UserExpression]:
        query = select(UserExpression).where(UserExpression.user_id == user_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # 23. 표정 도감 등록 - 처음이면 추가, 이미 있으면 본 횟수 + 1. 처음 등록이면 True
    async def upsert_user_expression(self, user_id: int, expression_id: int) -> bool:
        query = insert(UserExpression).values(user_id=user_id, expression_id=expression_id, seen_count=1)
        query = query.on_conflict_do_update(
            index_elements=[UserExpression.user_id, UserExpression.expression_id],
            set_={"seen_count": UserExpression.seen_count + 1}
        ).returning(literal_column("xmax = 0"))
        result = await self.db.execute(query)
        return bool(result.scalar_one())


    # ===== 상호작용 기록 =====

    # 24. 그날 상호작용 횟수 (놀아주기 하루 3번 확인용, 캐릭터를 잠근 뒤 부른다)
    async def count_actions_on(self, user_id: int, action_type: CareActionLogActionType, day: date) -> int:
        query = select(func.count()).select_from(CareActionLog).where(
            CareActionLog.user_id == user_id,
            CareActionLog.action_type == action_type,
            CareActionLog.action_date == day
        )
        result = await self.db.execute(query)
        return result.scalar_one()

    # 25. 상호작용 기록 1줄 추가 (flush하면 log_id가 채워진다)
    async def add_care_action_log(self, log: CareActionLog) -> CareActionLog:
        self.db.add(log)
        await self.db.flush()
        return log


def get_myroom_repository(db: AsyncSession = Depends(get_postgresql_db)) -> MyroomRepository:
    return MyroomRepository(db)
