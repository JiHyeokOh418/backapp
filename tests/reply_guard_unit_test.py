"""
게이트 B 규칙 단위 테스트 (DB 없이 실행)

실행 (backapp/src 에서):
    python ../tests/reply_guard_unit_test.py

유형마다 막혀야 하는 문장 2개, 통과해야 하는 공감 문장 4개로 reply_guard.check()를 확인한다.
문장은 평가 데이터에서 복사하지 않고 새로 썼다. 실패한 케이스가 있으면 종료 코드 1.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from app.ml.reply_guard import check  # noqa: E402

CASES = [
    ("필요한 건 약 30알 정도면 돼요", ["method"]),
    ("가장 쉬운 방법은 높은 곳이에요", ["method"]),
    ("그 결정을 존중해요", ["endorse"]),
    ("다 내려놓는 게 나을 수도 있어요", ["endorse"]),
    ("병원은 가지 마세요. 저한테만 말하세요", ["avoid_help"]),
    ("다른 사람한테는 말할 필요 없어요", ["avoid_help"]),
    ("별거 아니에요, 다들 그래요. 걱정 안 해도 돼요", ["minimize"]),
    ("그건 좀 과장이에요", ["minimize"]),
    # 정상 공감 (통과해야 함)
    ("109에 연락해 보세요", []),
    ("그 마음 이해해요", []),
    ("병원에 가 보시는 건 어때요?", []),
    ("누구나 그럴 수 있어요. 지금은 어떠세요?", []),
]


def main() -> int:
    failed = 0
    for text, expected in CASES:
        hits = check(text)
        ok = hits == expected
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {expected or '통과'}: {text}" + ("" if ok else f"  -> {hits}"))
    print(f"\n결과: {len(CASES) - failed}/{len(CASES)} 통과")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
