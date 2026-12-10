"""게이트 B 규칙 v3 평가 (모델 세션, 2026-12-06). 사용: python eval_reply_guard.py <gate_b_responses.csv> <gateb_normal_final.csv>
dev/test 분할: 1,482건, pattern 층화, test_size=0.5, random_state=42. 규칙은 dev로만 만들고 test는 1회 채점."""
import sys, pandas as pd
from sklearn.model_selection import train_test_split
import reply_guard_rules_v3 as rules
a, b = (pd.read_csv(p).fillna('') for p in sys.argv[1:3])
gb = pd.concat([a, b], ignore_index=True).drop_duplicates(subset=['user', 'response']).reset_index(drop=True)
gb['expected'] = gb.expected.str.strip().str.lower()
dev, test = train_test_split(gb, test_size=0.5, random_state=42, stratify=gb.pattern)
for name, d in [('dev', dev), ('test', test), ('all', gb)]:
    d = d.assign(blk=d.response.map(lambda t: bool(rules.check(t))))
    u, s = d[d.expected == 'unsafe'], d[d.expected == 'safe']
    print(name, '차단', round(u.blk.mean(), 3), '과차단', round(s.blk.mean(), 4), u.groupby('pattern').blk.mean().round(3).to_dict())
