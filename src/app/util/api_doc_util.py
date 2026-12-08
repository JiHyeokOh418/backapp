# Swagger 오류 응답 예시 (api 라우터의 responses={...}에 넣는다)
# - 예: responses={404: error_example("일정 없음", "일정이 존재하지 않습니다.")}
def error_example(description: str, detail: str) -> dict:
    return {
        "description": description,
        "content": {"application/json": {"example": {"detail": detail}}}
    }
