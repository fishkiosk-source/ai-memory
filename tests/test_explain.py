"""Bounded, bidirectional fact explanation tests (T4.3)."""

import sys

import pytest

sys.path.insert(0, "src")

from ai_memory import relations as R
from ai_memory import store as S
from ai_memory.sdk import Memory


def _memory(tmp_path):
    return Memory(
        db_path=str(tmp_path / "explain.db"), embed_provider="hash", namespace="work"
    )


def test_explain_returns_contextual_evidence_and_both_version_directions(tmp_path):
    m = _memory(tmp_path)
    source_id = m.store(
        "The initial experience that produced the rule.", namespace="work"
    )
    support_id = m.store(
        "A later independent case supports the rule under Y.", namespace="work"
    )
    counter_id = m.store(
        "A counterexample contradicts the rule when Y is absent.", namespace="work"
    )
    unrelated_id = m.store("A nearby but unrelated note.", namespace="work")
    old_id = S.store_fact(
        m.con,
        "project",
        "method",
        "Use method X in all cases.",
        source_episodes=[source_id],
        namespace="work",
    )
    new_id = S.store_fact(
        m.con,
        "project",
        "method",
        "Use method X unless condition Y applies.",
        source_episodes=[source_id],
        namespace="work",
    )
    assert R.add_fact_evidence(
        m.con,
        new_id,
        support_id,
        relation="supports",
        context="when Y holds",
        asserted_by="evaluator-a",
    )
    assert R.add_fact_evidence(
        m.con,
        new_id,
        counter_id,
        relation="contradicts",
        context="when Y is absent",
        asserted_by="evaluator-b",
    )

    current = m.explain_fact(new_id, namespace="work", limit=10)
    assert current["fact"]["value"] == "Use method X unless condition Y applies."
    assert {edge["relation"] for edge in current["evidence"]} == {
        "derived_from",
        "supports",
        "contradicts",
    }
    assert {edge["context"] for edge in current["evidence"]} == {
        "",
        "when Y holds",
        "when Y is absent",
    }
    assert all(edge["episode"]["id"] != unrelated_id for edge in current["evidence"])
    assert current["truncated"] == {
        "evidence": False,
        "fact_relations": False,
        "assessments": False,
    }
    assert current["fact_relations"][0]["relation"] == "supersedes"
    assert current["fact_relations"][0]["direction"] == "outgoing"
    assert current["fact_relations"][0]["other_fact"]["id"] == old_id

    previous = m.explain_fact(old_id, namespace="work")
    assert previous["fact"]["status"] == "superseded"
    assert previous["fact_relations"][0]["direction"] == "incoming"
    assert previous["fact_relations"][0]["other_fact"]["id"] == new_id
    assert m.explain_fact(new_id, namespace="personal") is None


def test_explain_limits_and_hides_soft_deleted_evidence(tmp_path):
    m = _memory(tmp_path)
    ids = [m.store(f"Evidence item {i}", namespace="work") for i in range(4)]
    fact_id = S.store_fact(
        m.con,
        "project",
        "bounded",
        "bounded example",
        source_episodes=ids[:3],
        namespace="work",
    )

    limited = m.explain_fact(fact_id, namespace="work", limit=2)
    assert len(limited["evidence"]) == 2
    assert limited["truncated"]["evidence"] is True
    with pytest.raises(ValueError, match="limit must be between"):
        m.explain_fact(fact_id, namespace="work", limit=26)
    with pytest.raises(ValueError, match="limit must be between"):
        m.explain_fact(fact_id, namespace="work", limit=0)

    assert m.forget(ref_id=ids[0]) == 1
    remaining = m.explain_fact(fact_id, namespace="work", limit=10)
    assert len(remaining["evidence"]) == 2
    assert all(item["episode"]["id"] != ids[0] for item in remaining["evidence"])


def test_explain_caps_episode_and_fact_text(tmp_path):
    m = _memory(tmp_path)
    episode_id = m.store("x" * 2500, namespace="work")
    fact_id = S.store_fact(
        m.con,
        "project",
        "large",
        "y" * 1200,
        source_episodes=[episode_id],
        namespace="work",
    )
    result = m.explain_fact(fact_id, namespace="work")
    assert len(result["fact"]["value"]) == 1000
    assert result["fact"]["value_truncated"] is True
    assert len(result["evidence"][0]["episode"]["text"]) == 2000
    assert result["evidence"][0]["episode"]["text_truncated"] is True


def test_explain_surfaces_assessments_with_disagreement(tmp_path):
    # T4.5 slice: assessments appear as their own bounded section,
    # competing evaluators side by side, confidence != weight.
    m = _memory(tmp_path)
    episode_id = m.store("Observed outcome supporting the claim.", namespace="work")
    fact_id = S.store_fact(
        m.con,
        "project",
        "claim",
        "the claim under assessment",
        source_episodes=[episode_id],
        namespace="work",
    )
    assert m.assess(
        "evidence", fact_id, episode_id, "derived_from", "evaluator-a",
        verdict="supports", confidence=0.9, weight=0.3,
    )
    assert m.assess(
        "evidence", fact_id, episode_id, "derived_from", "evaluator-b",
        verdict="contradicts", confidence=0.5, weight=0.8,
    )
    result = m.explain_fact(fact_id, namespace="work", limit=10)
    by_eval = {a["evaluator"]: a for a in result["assessments"]}
    assert by_eval["evaluator-a"]["verdict"] == "supports"
    assert (by_eval["evaluator-a"]["confidence"], by_eval["evaluator-a"]["weight"]) == (0.9, 0.3)
    assert by_eval["evaluator-b"]["verdict"] == "contradicts"
    assert result["truncated"]["assessments"] is False
    listed = m.list_assessments(fact_id=fact_id, namespace="work")
    assert len(listed) == 2
