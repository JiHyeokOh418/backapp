"""
F6 위험분석 골든 테스트 (모델 파일 필요, 없으면 SKIP)

실행 (backapp/src 에서):
    python ../tests/risk_analysis_golden_test.py

기대값: tests/fixtures/f6_golden_scenarios_v3_v16a.csv (모델 담당이 전달. 05 시나리오 20대화의 사용자 발화)
    컬럼: scenario, user_id, time, text, ctx, p_none, p_low, p_mid, p_high, level
확인:
    (a) text+ctx로 predict한 확률이 파일과 절대오차 1e-3 이내
    (b) 대화별로 시간순 decide()(PrevState는 메모리에서 갱신)의 최종 level이 파일과 모든 행에서 같음
    "노트북과 같은 결과"인지 보는 것이고 정답률 확인이 아니다. 다른 행이 있으면 모두 출력, 종료 코드 1.
"""
import csv
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from app.ml.risk_analysis import F6_MODEL_DIR, LABELS, PrevState, RiskAnalyzer  # noqa: E402

KST = timezone(timedelta(hours=9))
GOLDEN = Path(__file__).resolve().parent / "fixtures" / "f6_golden_scenarios_v3_v16a.csv"
TOLERANCE = 1e-3


def main() -> int:
    if not Path(F6_MODEL_DIR).is_dir() or not GOLDEN.exists():
        print(f"SKIP  모델 폴더({F6_MODEL_DIR}) 또는 골든 파일({GOLDEN.name})이 없습니다.")
        return 0

    analyzer = RiskAnalyzer()
    if analyzer.classifier is None:
        print("FAIL  모델 로드 실패")
        return 1

    rows = list(csv.DictReader(open(GOLDEN, encoding="utf-8-sig")))
    for r in rows:
        r["at"] = datetime.fromisoformat(r["time"]).replace(tzinfo=KST)
    rows.sort(key=lambda r: (r["scenario"], r["at"]))

    prob_diff, level_diff, state = [], [], {}
    for r in rows:
        probs = analyzer.classifier.predict(r["text"], r["ctx"])
        expected = [float(r[f"p_{label}"]) for label in LABELS]
        if max(abs(a - b) for a, b in zip(probs, expected)) > TOLERANCE:
            prob_diff.append((r, [round(p, 4) for p in probs]))

        prev = state.get(r["scenario"], PrevState())
        d = analyzer.decide(r["text"], r["ctx"], probs, prev, r["at"])
        state[r["scenario"]] = PrevState(
            last_floor_at=r["at"] if d.floor_why and d.floor_why != "session" else prev.last_floor_at,
            last_high_at=r["at"] if d.level == "high" else prev.last_high_at,
        )
        if d.level != r["level"]:
            level_diff.append((r, d.level, d.floor_why))

    for r, probs in prob_diff:
        print(f"   확률 다름 {r['scenario']} {r['time']} {r['text']!r}: {probs}")
    for r, level, why in level_diff:
        print(f"   등급 다름 {r['scenario']} {r['time']} {r['text']!r}: 기대 {r['level']} / 결과 {level} (floor={why})")
    print(f"{'PASS' if not prob_diff else 'FAIL'}  (a) 확률 {len(rows) - len(prob_diff)}/{len(rows)}행 일치")
    print(f"{'PASS' if not level_diff else 'FAIL'}  (b) 등급 {len(rows) - len(level_diff)}/{len(rows)}행 일치")
    return 1 if prob_diff or level_diff else 0


if __name__ == "__main__":
    sys.exit(main())
