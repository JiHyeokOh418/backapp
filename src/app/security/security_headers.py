from starlette.middleware.base import BaseHTTPMiddleware
from fastapi import FastAPI
from app.security import app_env

# 이 서버는 JSON(과 소셜 로그인 리다이렉트)만 응답한다 -> 아무 리소스도 불러오지 않고, 다른 페이지에 끼워 넣을 수도 없게 한다.
API_CSP = "default-src 'none'; frame-ancestors 'none'"
# Swagger 화면은 CDN 스크립트·인라인 스크립트를 쓴다. 엄격하게 하면 개발 중 화면이 깨지므로 예전 값을 둔다.
# (운영에서는 main.py가 이 경로들을 끈다)
DOCS_CSP = "default-src 'self' 'unsafe-inline' https:;"
DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")  # /docs/oauth2-redirect 포함
# HTTPS만 쓰도록 브라우저에 1년 기억시킨다. (운영만. includeSubDomains는 도메인이 정해지면 따로 결정)
HSTS = "max-age=31536000"


def _is_docs_path(path: str) -> bool:
    return any(path == p or path.startswith(f"{p}/") for p in DOCS_PATHS)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)

        # 클릭 재킹 방지
        response.headers["X-Frame-Options"] = "DENY"
        # MIME 스니핑 방지
        response.headers["X-Content-Type-Options"] = "nosniff"
        # XSS 방지(CSP)
        response.headers["Content-Security-Policy"] = DOCS_CSP if _is_docs_path(request.url.path) else API_CSP
        # 다른 사이트로 이동할 때 주소(쿼리의 code·state 등)를 Referer로 넘기지 않는다
        response.headers["Referrer-Policy"] = "no-referrer"
        if app_env.IS_PRODUCTION:
            response.headers["Strict-Transport-Security"] = HSTS
        return response

# 보안 미들웨어
def set_up_security(app: FastAPI):
    app.add_middleware(SecurityHeadersMiddleware)
