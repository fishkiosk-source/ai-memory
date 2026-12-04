#!/usr/bin/env python3
"""Measure cross-key supersession against a small hand-labeled challenge set.

Run with `AI_MEMORY_EMBED=st uv run python scripts/conflict_eval.py`. All writes
go to a temporary database; this script never touches the configured memory DB.
It reports the current policy's decisions and does not assert that they are right.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path

from ai_memory import store as S
from ai_memory.embeddings import cosine
from ai_memory.sdk import Memory

BASELINE_SIMILARITY_THRESHOLD = 0.88  # T4.4 pre-change write policy
BASELINE_CONFIDENCE_WINDOW = 0.10
REVIEW_CANDIDATE_THRESHOLD = 0.85  # `doctor facts` default

FIXTURE = (
    Path(__file__).resolve().parents[1] / "tests/fixtures/cross_key_supersede.json"
)


def _score(cases: list[dict], provider: str) -> dict:
    results = []
    gates = {}
    with tempfile.TemporaryDirectory(prefix="ai-memory-conflict-eval-") as tmp:
        memory = Memory(
            db_path=str(Path(tmp) / "eval.db"),
            embed_provider=provider,
            namespace="eval",
        )
        if not memory.vec_enabled:
            raise RuntimeError(
                f"{provider} embedder/vector index unavailable; "
                "refusing an invalid eval"
            )
        dimension = memory.dim
        for case in cases:
            old, new = case["old"], case["new"]
            # Isolate each pair from every other pair while retaining the
            # within-case namespace relation the production policy uses.
            old_ns = old.get("namespace", "default")
            new_ns = new.get("namespace", "default")
            if old_ns == new_ns:
                old_ns = new_ns = f"eval-{case['id']}"

            old_text = f"{old['entity']} {old['key']} {old['value']}"
            new_text = f"{new['entity']} {new['key']} {new['value']}"
            old_vec = memory._vec(old_text)
            new_vec = memory._vec(new_text)
            similarity = (
                cosine(old_vec, new_vec)
                if old_vec is not None and new_vec is not None
                else None
            )
            same_scope = old["entity"] == new["entity"] and old_ns == new_ns
            same_key = old["key"] == new["key"]
            confidence_pass = new.get("confidence", 0.8) >= (
                old.get("confidence", 0.8) - BASELINE_CONFIDENCE_WINDOW
            )
            baseline_auto = (
                same_scope
                and not same_key
                and similarity is not None
                and similarity >= BASELINE_SIMILARITY_THRESHOLD
                and confidence_pass
            )
            review_candidate = (
                same_scope
                and not same_key
                and similarity is not None
                and similarity >= REVIEW_CANDIDATE_THRESHOLD
            )

            old_id = S.store_fact(
                memory.con,
                old["entity"],
                old["key"],
                old["value"],
                confidence=old.get("confidence", 0.8),
                namespace=old_ns,
                vec=old_vec,
            )
            S.store_fact(
                memory.con,
                new["entity"],
                new["key"],
                new["value"],
                confidence=new.get("confidence", 0.8),
                namespace=new_ns,
                vec=new_vec,
            )
            old_row = memory.con.execute(
                "SELECT status FROM facts WHERE id=?", (old_id,)
            ).fetchone()
            actual = "supersede" if old_row["status"] == "superseded" else "coexist"
            results.append(
                {
                    "id": case["id"],
                    "category": case["category"],
                    "rationale": case["rationale"],
                    "expected": case["expected"],
                    "current_write_outcome": actual,
                    "similarity": round(similarity, 4)
                    if similarity is not None
                    else None,
                    "candidate_threshold_pass": bool(
                        similarity is not None
                        and similarity >= BASELINE_SIMILARITY_THRESHOLD
                    ),
                    "baseline_auto_supersede": baseline_auto,
                    "review_candidate": review_candidate,
                    "confidence_gate_pass": confidence_pass,
                    "scope_gate_pass": same_scope,
                    "different_key": not same_key,
                    "current_auto_supersede": actual == "supersede" and not same_key,
                }
            )
            gates[case["id"]] = {
                "scope": same_scope,
                "different_key": not same_key,
                "confidence": confidence_pass,
                "similarity": similarity,
                "baseline_auto": baseline_auto,
                "review_candidate": review_candidate,
            }
        memory.con.close()

    scored = [r for r in results if not r["category"].startswith("control-")]

    def metrics_for(decisions: dict[str, str]) -> dict:
        tp = sum(
            r["expected"] == "supersede" and decisions[r["id"]] == "supersede"
            for r in scored
        )
        fp = sum(
            r["expected"] == "coexist" and decisions[r["id"]] == "supersede"
            for r in scored
        )
        tn = sum(
            r["expected"] == "coexist" and decisions[r["id"]] == "coexist"
            for r in scored
        )
        fn = sum(
            r["expected"] == "supersede" and decisions[r["id"]] == "coexist"
            for r in scored
        )
        positive, negative = tp + fn, fp + tn
        predicted_positive = tp + fp
        return {
            "cases": len(scored),
            "positive_cases": positive,
            "negative_cases": negative,
            "true_positive": tp,
            "false_positive": fp,
            "true_negative": tn,
            "false_negative": fn,
            "precision": tp / predicted_positive if predicted_positive else None,
            "recall": tp / positive if positive else None,
            "false_supersede_rate": fp / negative if negative else None,
        }

    baseline_metrics = metrics_for(
        {
            r["id"]: "supersede" if gates[r["id"]]["baseline_auto"] else "coexist"
            for r in scored
        }
    )
    candidate_metrics = metrics_for(
        {
            r["id"]: "supersede" if gates[r["id"]]["review_candidate"] else "coexist"
            for r in scored
        }
    )
    controls = [r for r in results if r["category"].startswith("control-")]
    controls_passed = sum(r["current_write_outcome"] == r["expected"] for r in controls)
    current_behavior = {
        "cross_key_auto_supersedes": sum(r["current_auto_supersede"] for r in results),
        "same_key_correction_superseded": any(
            r["category"] == "control-same-key"
            and r["current_write_outcome"] == "supersede"
            for r in controls
        ),
        "confidence_control_preserved": any(
            r["category"] == "control-confidence"
            and r["current_write_outcome"] == "coexist"
            for r in controls
        ),
        "namespace_control_preserved": any(
            r["category"] == "control-namespace"
            and r["current_write_outcome"] == "coexist"
            for r in controls
        ),
        "controls_passed": controls_passed,
        "controls_total": len(controls),
    }
    threshold_sweep = []
    for threshold in (0.80, 0.82, 0.84, 0.86, 0.88, 0.90, 0.92):
        decisions = {}
        for case in scored:
            gate = gates[case["id"]]
            supersede = (
                gate["scope"]
                and gate["different_key"]
                and gate["confidence"]
                and gate["similarity"] is not None
                and gate["similarity"] >= threshold
            )
            decisions[case["id"]] = "supersede" if supersede else "coexist"
        threshold_sweep.append({"threshold": threshold, **metrics_for(decisions)})
    return {
        "provider": provider,
        "dimension": dimension,
        "interpretation": (
            "Hand-labeled challenge-set scores; not a population estimate."
        ),
        "policy": {
            "baseline_write_threshold": BASELINE_SIMILARITY_THRESHOLD,
            "baseline_confidence_window": BASELINE_CONFIDENCE_WINDOW,
            "review_candidate_threshold": REVIEW_CANDIDATE_THRESHOLD,
        },
        "metrics": {
            "baseline_auto_supersede": baseline_metrics,
            "review_candidate_detection": candidate_metrics,
            "current_write_behavior": current_behavior,
        },
        "threshold_sweep": threshold_sweep,
        "cases": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--embed",
        default=os.environ.get("AI_MEMORY_EMBED", "st"),
        choices=("st", "hash"),
        help="must match the embedder whose policy is being measured",
    )
    args = parser.parse_args()
    fixture = json.loads(FIXTURE.read_text())
    result = _score(fixture["cases"], args.embed)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
