from fastapi import Depends, HTTPException, status
from app.repository.notification_repository import NotificationRepository, get_notification_repository
from app.models.notification_model import Notification
from app.schema.notification_schema import (
    NotificationScheduleDTO,
    NotificationResponseDTO,
    NotificationPageResponseDTO,
    NotificationReadAllResponseDTO,
)


# 환자 알림 목록·읽음 처리 (알림-01)
class NotificationService:

    def __init__(self, repo: NotificationRepository):
        self.repo = repo


    # ORM -> DTO (일정이 지워져 schedule_id가 NULL이면 schedule은 null)
    @staticmethod
    def _to_response(notification: Notification) -> NotificationResponseDTO:
        schedule = notification.schedule
        return NotificationResponseDTO(
            notification_id=notification.notification_id,
            notification_type=notification.notification_type,
            title=notification.title,
            content=notification.content,
            created_at=notification.created_at,
            read_at=notification.read_at,
            request_id=notification.request_id,
            appointment_id=notification.appointment_id,
            schedule=NotificationScheduleDTO(
                schedule_id=schedule.schedule_id,
                title=schedule.title,
                start_at=schedule.start_at
            ) if schedule else None
        )


    # 1. 알림 목록 (최신순, 위기 알림 제외)
    async def get_notifications(self, user_id: int, offset: int, limit: int) -> NotificationPageResponseDTO:
        notifications = await self.repo.find_notifications(user_id, offset, limit)
        total_count = await self.repo.count_notifications(user_id)
        unread_count = await self.repo.count_notifications(user_id, unread_only=True)

        return NotificationPageResponseDTO(
            total_count=total_count,
            total_pages=(total_count + limit - 1) // limit,
            offset=offset,
            limit=limit,
            items=[self._to_response(n) for n in notifications],
            unread_count=unread_count
        )


    # 2. 읽음 처리 - 없거나, 남의 알림이거나, 위기 알림이면 404 (존재 여부를 숨긴다)
    async def read_notification(self, user_id: int, notification_id: int) -> NotificationResponseDTO:
        if not await self.repo.find_notification(user_id, notification_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="알림이 존재하지 않습니다."
            )

        await self.repo.mark_read(user_id, notification_id)
        return self._to_response(await self.repo.find_notification(user_id, notification_id))

    # 3. 모두 읽음 (위기 알림은 목록과 같이 대상에서 뺀다)
    async def read_all(self, user_id: int) -> NotificationReadAllResponseDTO:
        updated_count = await self.repo.mark_all_read(user_id)
        unread_count = await self.repo.count_notifications(user_id, unread_only=True)
        return NotificationReadAllResponseDTO(updated_count=updated_count, unread_count=unread_count)


# 레포지토리 주입 팩토리 함수
def get_notification_service(repo: NotificationRepository = Depends(get_notification_repository)):
    return NotificationService(repo)
