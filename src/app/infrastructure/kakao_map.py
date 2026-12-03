import os
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from contextlib import asynccontextmanager

load_dotenv()

# 카카오 로컬 API (지도 데이터: 주소 검색·좌표 변환·장소 검색)
# - 인증: 헤더 "Authorization: KakaoAK {REST API 키}"
# - REST API 키는 카카오 디벨로퍼스 > 내 애플리케이션 > 앱 키 > REST API 키
# - 카카오 로그인의 client_id도 같은 REST API 키라서, KAKAO_REST_API_KEY가 없으면 KAKAO_CLIENT_ID를 쓴다.
# - 카카오 디벨로퍼스 > 제품 설정 > 카카오맵 사용 설정을 켜야 한다. (꺼져 있으면 403)
KAKAO_REST_API_KEY = os.getenv("KAKAO_REST_API_KEY") or os.getenv("KAKAO_CLIENT_ID")
KAKAO_LOCAL_BASE_URL = os.getenv("KAKAO_LOCAL_BASE_URL", "https://dapi.kakao.com")

# 카카오 응답이 늦을 때 요청이 오래 묶이지 않도록 짧게 둔다. (초)
KAKAO_TIMEOUT_SECONDS = 5.0


# 서버가 켜질 때 httpx 클라이언트를 하나 만들어 재사용한다. (요청마다 연결을 새로 맺지 않는다)
@asynccontextmanager
async def start_kakao_map_client(app: FastAPI):
    headers = {"Authorization": f"KakaoAK {KAKAO_REST_API_KEY}"} if KAKAO_REST_API_KEY else {}

    async with httpx.AsyncClient(
        base_url=KAKAO_LOCAL_BASE_URL,
        headers=headers,
        timeout=KAKAO_TIMEOUT_SECONDS,
    ) as client:
        app.state.kakao_map = client

        try:
            yield

        finally:
            pass


# 의존성 주입 팩토리 함수
def get_kakao_map_client(request: Request) -> httpx.AsyncClient:
    return request.app.state.kakao_map
