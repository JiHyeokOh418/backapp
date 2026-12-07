import os
import math
import time
import logging
from typing import Literal
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, Request, status
from app.repository.redis_repository import RedisRepository, get_redis_repository
from app.dependencie.auth_dependency import get_current_user
from app.schema.user_schema import UserClaimDTO

load_dotenv()
logger = logging.getLogger(__name__)

# 레이트 리밋 (Redis 슬라이딩 구간 카운터, sliding window counter)
# - 키: rate_limit:{name}:{user_id 또는 ip}:{구간 번호}. 구간 번호 = 지금(초) // window_seconds
# - 요청 수 추정값 = 이전 구간 수 × (1 − 현재 구간 경과 비율) + 현재 구간 수. 추정값이 한도를 넘으면 초과
#   (고정 구간은 경계 앞뒤로 한도의 2배까지 통과한다. 예: 20회/60초에서 59초에 20회 + 61초에 20회)
# - 초과한 요청도 센다. (계속 두드리면 계속 막힌다)
# - 한도를 넘으면 429 + Retry-After(현재 구간이 끝날 때까지 남은 초, 대략적인 안내)
# - Redis 오류면 막지 않고 통과시킨다. (Redis가 잠깐 끊겼다고 서비스 전체가 멈추지 않게. 경고 로그만 남긴다)
# - 한도는 환경 변수 RATE_LIMIT_{NAME}="횟수/초"로 바꿀 수 있다. (예: RATE_LIMIT_CHAT_MESSAGE=20/60)
RATE_LIMIT_PREFIX = "rate_limit:"
RATE_LIMITED_DETAIL = "RATE_LIMITED 요청이 너무 많아요. 잠시 후 다시 시도해 주세요."

# 현재 구간을 1 늘리고, 이전 구간과 합친 추정값이 한도를 넘었는지 (넘었으면 1, 아니면 0)
# - 한 스크립트라 원자적이다. 첫 증가 때만 만료를 건다. (만료 없는 키가 남지 않게)
# - 만료는 2 × 구간: 다음 구간에서 이 키를 "이전 구간"으로 읽어야 한다.
# - 경과 비율은 서버(Python)가 계산해 넘긴다. (테스트에서 시각을 고정할 수 있게)
# KEYS: 현재 구간 키, 이전 구간 키 / ARGV: 한도, 현재 구간 경과 비율(0~1), 만료(초)
SLIDING_WINDOW_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then redis.call('EXPIRE', KEYS[1], ARGV[3]) end
local previous = tonumber(redis.call('GET', KEYS[2]) or '0')
local estimate = previous * (1 - tonumber(ARGV[2])) + current
if estimate > tonumber(ARGV[1]) then return 1 end
return 0
"""

# Swagger 문서용 429 응답
RATE_LIMITED_RESPONSE = {
    "description": "요청이 너무 많음 (Retry-After 헤더: 다시 시도할 수 있을 때까지 남은 초)",
    "content": {"application/json": {"example": {"detail": RATE_LIMITED_DETAIL}}}
}


# 환경 변수 RATE_LIMIT_{NAME}="횟수/초"가 있으면 그 값, 없으면 기본값. 형식이 틀리면 서버 시작을 멈춘다.
def _read_limit(name: str, limit: int, window_seconds: int) -> tuple[int, int]:
    env_name = f"RATE_LIMIT_{name.upper()}"
    raw = os.getenv(env_name)
    if not raw:
        return limit, window_seconds
    try:
        limit, window_seconds = (int(part) for part in raw.split("/"))
    except ValueError:
        raise RuntimeError(f"{env_name}는 '횟수/초' 형식이어야 합니다. (예: 20/60)")
    if limit < 1 or window_seconds < 1:
        raise RuntimeError(f"{env_name}의 횟수와 초는 1 이상이어야 합니다.")
    return limit, window_seconds


# 한 번 세고 한도를 넘었는지 판정 (넘었으면 True)
# - 429 JSON(rate_limit)과 로그인 화면 리다이렉트(rate_limit_check)가 이 함수 하나를 같이 쓴다.
# - Redis 오류면 막지 않는다. (False + 경고 로그)
async def is_limited(redis_repo: RedisRepository, name: str, subject: str, limit: int, window_seconds: int) -> bool:
    now = _now()
    window_no = int(now // window_seconds)
    elapsed_ratio = (now % window_seconds) / window_seconds
    key = f"{RATE_LIMIT_PREFIX}{name}:{subject}"
    try:
        limited = await redis_repo.eval(
            SLIDING_WINDOW_SCRIPT,
            [f"{key}:{window_no}", f"{key}:{window_no - 1}"],
            [limit, elapsed_ratio, window_seconds * 2]
        )
    except Exception as e:
        logger.warning("레이트 리밋 확인 실패 -> 통과: name=%s %s", name, type(e).__name__)
        return False
    return limited == 1


# 지금 시각(초). 테스트가 바꿔치기해 시각을 고정한다.
def _now() -> float:
    return time.time()


# Retry-After: 현재 구간이 끝날 때까지 남은 초 (최소 1)
# - 슬라이딩 구간이라 정확히 이때 풀린다는 뜻은 아니다. 이전 구간 몫이 남아 있으면 조금 더 막힐 수 있는 대략적인 안내다.
def retry_after_seconds(window_seconds: int) -> int:
    return max(math.ceil(window_seconds - _now() % window_seconds), 1)


# 레이트 리밋 대상 (회원 id 또는 접속 IP)
# - key="user": 로그인 회원별. get_current_user는 같은 요청 안에서 FastAPI가 결과를 재사용하므로 토큰을 두 번 해석하지 않는다.
# - key="ip": 접속 IP별 (로그인 전 API). request.client.host만 쓴다.
#   X-Forwarded-For는 위조할 수 있어 쓰지 않는다. 프록시(로드밸런서·ngrok 등) 뒤에 두면 모두 프록시 IP 하나로 세어지므로,
#   그때는 uvicorn --proxy-headers --forwarded-allow-ips=<프록시 IP>로 신뢰할 프록시만 지정해 client.host를 실제 IP로 바꾼다.
async def _user_subject(current_user: UserClaimDTO = Depends(get_current_user)) -> str:
    return str(current_user.id)


async def _ip_subject(request: Request) -> str:
    return request.client.host if request.client else "unknown"


SUBJECTS = {"user": _user_subject, "ip": _ip_subject}


def _checker(name: str, limit: int, window_seconds: int, key: str):
    if key not in SUBJECTS:
        raise ValueError(f"rate_limit key는 user 또는 ip여야 합니다: {key}")

    async def check(
        subject: str = Depends(SUBJECTS[key]),
        redis_repo: RedisRepository = Depends(get_redis_repository)
    ) -> bool:
        return await is_limited(redis_repo, name, subject, limit, window_seconds)
    return check


# 레이트 리밋 의존성: 한도를 넘으면 429 JSON + Retry-After (앱·웹 코드가 직접 부르는 API)
# - 사용: @router.post(..., dependencies=[Depends(rate_limit("chat_message", 20, 60))])
# - name이 같으면 같은 카운터를 쓴다. (예: 세션 시작·종료가 한 한도를 나눠 쓴다)
def rate_limit(name: str, limit: int, window_seconds: int, key: Literal["user", "ip"] = "user"):
    limit, window_seconds = _read_limit(name, limit, window_seconds)
    check = _checker(name, limit, window_seconds, key)

    async def enforce(limited: bool = Depends(check)) -> None:
        if limited:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=RATE_LIMITED_DETAIL,
                headers={"Retry-After": str(retry_after_seconds(window_seconds))}
            )
    return enforce


# 레이트 리밋 판정만 하는 의존성: 넘었으면 True (예외를 던지지 않는다)
# - 브라우저로 여는 주소(소셜 로그인 시작·콜백)는 JSON 429 대신 로그인 화면·앱 딥링크로 돌려보내야 해서 라우터가 직접 처리한다.
# - 사용: rate_limited: bool = Depends(rate_limit_check("auth_start", 30, 60, key="ip"))
def rate_limit_check(name: str, limit: int, window_seconds: int, key: Literal["user", "ip"] = "user"):
    limit, window_seconds = _read_limit(name, limit, window_seconds)
    return _checker(name, limit, window_seconds, key)
