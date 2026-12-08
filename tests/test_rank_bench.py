"""Ranking regression guard: the padded corpus must not silently re-break.

`tests/test_eval.py` saturates (8 docs, recall@3 = 1.0), so it cannot see an
ordering defect. This one uses scripts/bench_rank.py — long specific answers
buried among short generic facts — and pins the rank-1 floor above where the
old rank-position FTS boost landed (top-1 5/13 on hash).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import bench_rank


def test_rank_top1_floor_hash():
    m = bench_rank.build("hash")
    r = bench_rank.evaluate(m)
    print(f"hash top1={r['top1']}/{r['total']} at3={r['at3']} mrr={r['mrr']}")
    assert r["top1"] >= 9, [row for row in r["rows"] if row["where"] != 0]
    assert r["at3"] >= 11, [row for row in r["rows"] if row["where"] is None]


if __name__ == "__main__":
    test_rank_top1_floor_hash()
    print("OK rank bench floor")
