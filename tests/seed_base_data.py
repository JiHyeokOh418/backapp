# 기준 데이터 수동 시드 (missions, checklist_items, items, expressions, flowers)
# - 데이터와 시드 함수는 src/app/seed/base_data.py에 있다. (서버 시작 때도 같은 데이터로 없는 id만 넣는다)
# - 이 스크립트는 있는 행도 시드 값으로 맞춘다. (밸런스·문구 조정 반영, 미션은 건너뜀)
#   같은 id에 다른 이름(키)이 있으면 멈춘다.
#
# 실행 (backapp 기준)
#   python tests/seed_base_data.py
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import app.models  # noqa: E402, F401 (모든 모델 등록)
from app.infrastructure.postgresql import engine, Base, AsyncSessionLocal  # noqa: E402
from app.seed.base_data import seed_base_data  # noqa: E402


async def main() -> None:
    # 서버 시작 때와 같이 테이블이 없으면 만든다.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        results = await seed_base_data(db, update_existing=True, strict=True)
        await db.commit()

    for table, (added, updated) in results.items():
        print(f"{table}: {added}줄 추가, {updated}줄 갱신")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
