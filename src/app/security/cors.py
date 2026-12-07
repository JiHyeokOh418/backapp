import os
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

load_dotenv()

# 허용 출처 (쉼표 구분). 쿠키 인증(allow_credentials)을 쓰므로 "*"를 쓰지 않고 출처를 직접 적는다.
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")
    if origin.strip()
]

# 라우터가 쓰는 메서드 (OPTIONS는 브라우저 사전 요청)
CORS_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
# 클라이언트가 보내는 헤더: 웹은 Content-Type(JSON), 모바일은 Authorization(Bearer)도 보낸다
CORS_HEADERS = ["Content-Type", "Authorization"]


def setup_cors(app: FastAPI):
    """
        CORS 미들웨어 설정
    """
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=CORS_METHODS,
        allow_headers=CORS_HEADERS,
        allow_credentials=True # 쿠키 허용
    )
