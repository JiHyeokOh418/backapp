from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.infrastructure.postgresql import get_postgresql_db
from fastapi import Depends

# 모델, ORM
from app.models.notification_model import Notification
from app.enums.notification_enum import NotificationType
from sqlalchemy import select, update, func

KST = timezone(timedelta(hours=9)) # UTC+9


# 내 알림 중 목록에 보이는 것 (위기 알림 제외, 알림-01 규칙)
def visible(user_id: int):
    return (
        Notification.user_id == user_id,
        Notification.notification_type != NotificationType.CRISIS
    )


class NotificationRepository:

    # 생성자 주입
    def __init__(self, db: AsyncSession):
        self.db = db


    # 1. 알림 목록 (최신순, 같은 시각이면 id 큰 것 먼저, 일정 함께 로드)
    async def find_notifications(self, user_id: int, offset: int, limit: int) -> list[Notification]:
        query = (
            select(Notification)
            .where(*visible(user_id))
            .options(selectinload(Notification.schedule))
            .order_by(Notification.created_at.desc(), Notification.notification_id.desc())
            .offset(offset)
            .limit(limit)
        )

        result = await self.db.execute(query)
        return list(result.scalars().all())


    # 2. 알림 개수 (unread_only면 안 읽은 것만)
    async def count_notifications(self, user_id: int, unread_only: bool = False) -> int:
        query = select(func.count()).select_from(Notification).where(*visible(user_id))
        if unread_only:
            query = query.where(Notification.read_at.is_(None))

        result = await self.db.execute(query)
        return result.scalar_one()


    # 3. 내 알림 1건 (위기 알림 제외, 일정 함께 로드)
    # - populate_existing: 읽음 처리 직후 다시 조회할 때 DB 값으로 덮어쓴다.
    async def find_notification(self, user_id: int, notification_id: int) -> Notification | None:
        query = (
            select(Notification)
            .where(Notification.notification_id == notification_id, *visible(user_id))
            .options(selectinload(Notification.schedule))
            .execution_options(populate_existing=True)
        )

        result = await self.db.execute(query)
        return result.scalar_one_or_none()


    # 4. 읽음 처리 (안 읽은 경우에만 기록 -> 처음 읽은 시각 보존)
    async def mark_read(self, user_id: int, notification_id: int) -> None:
        await self.db.execute(
            update(Notification)
            .where(
                Notification.notification_id == notification_id,
                Notification.read_at.is_(None),
                *visible(user_id)
            )
            .values(read_at=datetime.now(KST))
        )
        await self.db.commit()

    # 5. 모두 읽음 (안 읽은 것만, 위기 알림 제외) -> 바꾼 개수
    async def mark_all_read(self, user_id: int) -> int:
        result = await self.db.execute(
            update(Notification)
            .where(Notification.read_at.is_(None), *visible(user_id))
            .values(read_at=datetime.now(KST))
        )
        await self.db.commit()
        return result.rowcount


# 주입 팩토리 메서드
def get_notification_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return NotificationRepository(db)
