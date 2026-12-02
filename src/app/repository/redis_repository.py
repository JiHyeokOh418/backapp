from app.infrastructure.redis import get_redis_db
from redis.asyncio import Redis
from fastapi import Depends
from sqlalchemy import insert, select, update, delete, func, exists

class RedisRepository:

    # 생성자 주입
    def __init__(self, redis_client: Redis):
        self.redis_client = redis_client

    async def set(self, key: str, value: str, ex: int = 3600) -> None:
        await self.redis_client.set(key, value, ex)

    async def get(self, key: str) -> str | None:
        return await self.redis_client.get(key)

    async def exists(self, key: str) -> bool:
        result = await self.redis_client.exists(key)
        return result > 0

    async def delete(self, key: str) -> None:
        await self.redis_client.delete(key)

    # 1회용 키: 값을 꺼내면서 바로 삭제 (MULTI 트랜잭션이라 동시에 두 번 꺼내도 한 번만 값이 나온다)
    async def pop(self, key: str) -> str | None:
        async with self.redis_client.pipeline(transaction=True) as pipe:
            pipe.get(key)
            pipe.delete(key)
            value, _ = await pipe.execute()
        return value


# 주입 팩토리 메서드
def get_redis_repository(redis_client: Redis = Depends(get_redis_db)):
    return RedisRepository(redis_client)