import logging
from app.security import app_env, cors
from app.service import auth_service
from app.api import auth_api
from app.util import jwt_token_util

logger = logging.getLogger(__name__)

SECRET_KEY_MIN_LENGTH = 32
DEV_REDIRECT_SCHEMES = ("exp://", "exps://")  # Expo Go 개발용 딥링크


# 운영(APP_ENV=production)에서 개발용 설정이 남아 있으면 서버 시작을 거부한다. (main.py에서 앱을 만들기 전에 한 번 부른다)
# - 위반 항목을 모두 모아 한 번에 알려 준다. 메시지에는 설정 이름만 쓰고 값은 쓰지 않는다. (SECRET_KEY 노출 방지)
# - 값은 각 모듈이 이미 읽어 둔 상수를 그대로 본다. (같은 .env를 두 번 해석하지 않는다)
# - 개발 환경에서는 아무것도 검사하지 않는다.
def check_production_settings() -> None:
    if not app_env.IS_PRODUCTION:
        return

    errors = []
    if any(prefix.startswith(DEV_REDIRECT_SCHEMES) for prefix in auth_service.MOBILE_REDIRECT_URI_PREFIXES):
        errors.append("MOBILE_REDIRECT_URI_PREFIXES: 운영에서는 exp:// · exps://(Expo Go 개발용)를 허용하지 않습니다.")
    if not auth_api.COOKIE_SECURE:
        errors.append("COOKIE_SECURE: 운영에서는 true여야 합니다.")
    if len(jwt_token_util.SECRET_KEY or "") < SECRET_KEY_MIN_LENGTH:
        errors.append(f"SECRET_KEY: 없거나 {SECRET_KEY_MIN_LENGTH}자 미만입니다.")

    if errors:
        raise RuntimeError("운영 설정 검사 실패 (APP_ENV=production)\n- " + "\n- ".join(errors))

    if any("localhost" in origin for origin in cors.CORS_ORIGINS):
        logger.warning("운영 설정 확인: CORS_ORIGINS에 localhost가 있습니다. 운영 웹 주소만 남기는 것을 권장합니다.")
