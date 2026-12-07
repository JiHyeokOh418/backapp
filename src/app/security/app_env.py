import os
from dotenv import load_dotenv

load_dotenv()

# 실행 환경 (APP_ENV). 운영 전용 검사·헤더·문서 끄기가 모두 이 값 하나를 본다.
# - development(기본): 지금 동작 그대로 (Expo Go 로그인, /docs, COOKIE_SECURE=false 허용)
# - production: 운영 설정 검사(settings_check), API 문서 끄기, HSTS, 모바일 PKCE 필수
APP_ENV_DEVELOPMENT = "development"
APP_ENV_PRODUCTION = "production"
APP_ENVS = (APP_ENV_DEVELOPMENT, APP_ENV_PRODUCTION)


# 허용 값이 아니면 서버 시작을 멈춘다. (오타 때문에 운영 검사가 조용히 꺼지는 것을 막는다)
def parse_app_env(value: str | None) -> str:
    app_env = (value or APP_ENV_DEVELOPMENT).strip()
    if app_env not in APP_ENVS:
        raise RuntimeError(f"APP_ENV는 {' 또는 '.join(APP_ENVS)}이어야 합니다. (현재: {app_env!r})")
    return app_env


APP_ENV = parse_app_env(os.getenv("APP_ENV"))
IS_PRODUCTION = APP_ENV == APP_ENV_PRODUCTION
