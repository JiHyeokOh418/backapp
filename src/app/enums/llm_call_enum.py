from enum import Enum

class LlmCallPurpose(str, Enum):
    REPLY = "reply"
    SUMMARY = "summary"
    OPENING = "opening"  # 세션 첫 인사. llm_calls.purpose가 기존 DB에서 VARCHAR(7)이라 7자 이내로 둔다.

class LlmCallParseStatus(str, Enum):
    OK = "ok"
    RETRIED_OK = "retried_ok"
    FAILED = "failed"
