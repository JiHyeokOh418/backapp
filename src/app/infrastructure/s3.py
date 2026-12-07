import os
import logging
from dotenv import load_dotenv
from botocore.config import Config
import aioboto3
from fastapi import FastAPI, Request
from contextlib import asynccontextmanager

load_dotenv()

AWS_ACCESS_KEY_ID=os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY=os.getenv("AWS_SECRET_ACCESS_KEY")
AWS_REGION=os.getenv("AWS_REGION")
S3_BUCKET_NAME=os.getenv("S3_BUCKET_NAME")  # 의사 승인 서류 버킷 (비공개). 없으면 업로드 502, 보기 주소 null

logger = logging.getLogger(__name__)

session = aioboto3.Session()

s3_config = Config(
    signature_version="s3v4",
    s3={"addressing_style": "virtual"}
)

@asynccontextmanager
async def start_s3_client(app: FastAPI):
    async with session.client(
        "s3",
        aws_access_key_id=AWS_ACCESS_KEY_ID,
        aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
        region_name=AWS_REGION,
        config=s3_config
    ) as client:
        app.state.s3 = client

        if not S3_BUCKET_NAME:
            logger.warning("S3_BUCKET_NAME이 없어 서류 업로드를 쓸 수 없습니다. (업로드 502, 보기 주소 null)")

        try:
            yield

        finally:
            pass


# 의존성 주입 팩토리 함수
def get_s3_client(request: Request):
    return request.app.state.s3
