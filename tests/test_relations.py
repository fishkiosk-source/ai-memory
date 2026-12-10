"""Typed fact/episode evidence and fact-version relation tests (T4.2)."""

import sys

import pytest

sys.path.insert(0, "src")

from ai_memory import db as DB
from ai_memory import trash as T
from ai_memory.doctor import evidence_audit
from ai_memory import relations as R
from ai_memory import store as S
from ai_memory.sdk import Memory


def test_store_fact_records_provenance_and_supersession(tmp_path):
    con = DB.connect(str(tmp_path / "relations.db"), dim=64)
    episode_id = S.store_episode(con, "source episode", namespace="project")
    old_id = S.store_fact(
        con,
        "project",
        "setting",
        "setting was alpha",
        source_episodes=[episode_id],
        namespace="project",
    )
    new_id = S.store_fact(
        con,
        "project",
        "setting",
        "setting is beta",
        namespace="project",
    )

    evidence = con.execute(
        "SELECT fact_id,episode_id,relation,asserted_by,ns FROM fact_evidence"
    ).fetchall()
    assert [tuple(row) for row in evidence] == [
        (old_id, episode_id, "derived_from", "store_path", "project")
    ]
    relation = con.execute(
        "SELECT src_fact_id,dst_fact_id,relation,ns FROM fact_relations"
    ).fetchone()
    assert tuple(relation) == (new_id, old_id, "supersedes", "project")


def test_legacy_backfill_is_typed_and_idempotent(tmp_path):
    path = str(tmp_path / "legacy.db")
    con = DB.connect(path, dim=64)
    episode_id = S.store_episode(con, "legacy source", namespace="work")
    old_id = S.store_fact(
        con,
        "project",
        "choice",
        "old choice",
        source_episodes=[episode_id],
        namespace="work",
    )
    new_id = S.store_fact(con, "project", "choice", "new choice", namespace="work")
    episode_row = con.execute(
        "SELECT * FROM episodes WHERE id=?", (episode_id,)
    ).fetchone()
    T.stash(con, "episodes", episode_row)
    con.execute("DELETE FROM episodes WHERE id=?", (episode_id,))
    con.execute("DELETE FROM fact_evidence")
    con.execute("DELETE FROM fact_relations")
    con.execute("DELETE FROM schema_migrations WHERE version=1")
    con.commit()
    con.close()

    migrated = DB.connect(path, dim=64)
    evidence = migrated.execute(
        "SELECT fact_id,episode_id,relation,asserted_by,ns FROM fact_evidence"
    ).fetchall()
    assert [tuple(row) for row in evidence] == [
        (old_id, episode_id, "derived_from", "migration", "work")
    ]
    assert (
        migrated.execute(
            "SELECT COUNT(*) FROM fact_evidence WHERE relation='supports'"
        ).fetchone()[0]
        == 0
    )
    assert tuple(
        migrated.execute(
            "SELECT src_fact_id,dst_fact_id,relation,ns FROM fact_relations"
        ).fetchone()
    ) == (new_id, old_id, "supersedes", "work")
    assert evidence_audit(migrated)["trashed_typed_edges"] == 1
    counts = (
        migrated.execute("SELECT COUNT(*) FROM fact_evidence").fetchone()[0],
        migrated.execute("SELECT COUNT(*) FROM fact_relations").fetchone()[0],
    )
    migrated.close()

    reopened = DB.connect(path, dim=64)
    assert counts == (
        reopened.execute("SELECT COUNT(*) FROM fact_evidence").fetchone()[0],
        reopened.execute("SELECT COUNT(*) FROM fact_relations").fetchone()[0],
    )


def test_v2_migration_backfills_namespaces_on_v1_relationship_tables(tmp_path):
    path = str(tmp_path / "v1-relationships.db")
    con = DB.connect(path, dim=64)
    episode_id = S.store_episode(con, "work namespace episode", namespace="work")
    old_id = S.store_fact(
        con,
        "project",
        "v1-setting",
        "old value",
        source_episodes=[episode_id],
        namespace="work",
    )
    new_id = S.store_fact(con, "project", "v1-setting", "new value", namespace="work")
    evidence = [
        tuple(row)
        for row in con.execute(
            "SELECT fact_id,episode_id,relation,context,asserted_by,created_at "
            "FROM fact_evidence"
        )
    ]
    relations = [
        tuple(row)
        for row in con.execute(
            "SELECT src_fact_id,dst_fact_id,relation,context,asserted_by,created_at "
            "FROM fact_relations"
        )
    ]
    con.execute("DROP TABLE fact_evidence")
    con.execute("DROP TABLE fact_relations")
    con.execute(
        "CREATE TABLE fact_evidence("
        "fact_id TEXT NOT NULL,episode_id TEXT NOT NULL,"
        "relation TEXT NOT NULL,context TEXT NOT NULL,"
        "asserted_by TEXT NOT NULL,created_at REAL NOT NULL,"
        "PRIMARY KEY(fact_id,episode_id,relation,context))"
    )
    con.execute(
        "CREATE TABLE fact_relations("
        "src_fact_id TEXT NOT NULL,dst_fact_id TEXT NOT NULL,"
        "relation TEXT NOT NULL,context TEXT NOT NULL,"
        "asserted_by TEXT NOT NULL,created_at REAL NOT NULL,"
        "PRIMARY KEY(src_fact_id,dst_fact_id,relation,context))"
    )
    con.executemany(
        "INSERT INTO fact_evidence"
        "(fact_id,episode_id,relation,context,asserted_by,created_at) "
        "VALUES(?,?,?,?,?,?)",
        evidence,
    )
    con.executemany(
        "INSERT INTO fact_relations"
        "(src_fact_id,dst_fact_id,relation,context,asserted_by,created_at) "
        "VALUES(?,?,?,?,?,?)",
        relations,
    )
    con.execute("DELETE FROM schema_migrations WHERE version=2")
    con.commit()
    con.close()

    migrated = DB.connect(path, dim=64)
    assert tuple(
        migrated.execute(
            "SELECT fact_id,episode_id,relation,ns FROM fact_evidence"
        ).fetchone()
    ) == (old_id, episode_id, "derived_from", "work")
    assert tuple(
        migrated.execute(
            "SELECT src_fact_id,dst_fact_id,relation,ns FROM fact_relations"
        ).fetchone()
    ) == (new_id, old_id, "supersedes", "work")
    assert [
        row[0]
        for row in migrated.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )
    ] == [1, 2, 3]


def test_evidence_link_validation_and_relation_types(tmp_path):
    con = DB.connect(str(tmp_path / "validation.db"), dim=64)
    fact_id = S.store_fact(con, "project", "claim", "a claim")
    other_namespace_episode = S.store_episode(con, "other namespace", namespace="other")
    other_namespace_fact = S.store_fact(
        con, "project", "other-claim", "another claim", namespace="other"
    )

    assert not R.add_fact_evidence(con, fact_id, "missing-episode")
    assert not R.add_fact_evidence(con, fact_id, other_namespace_episode)
    assert R.add_fact_evidence(con, other_namespace_fact, other_namespace_episode)
    assert R.add_fact_evidence(
        con,
        other_namespace_fact,
        other_namespace_episode,
        relation="supports",
        context="only under condition Y",
        asserted_by="evaluator-a",
    )
    assert R.add_fact_evidence(
        con,
        other_namespace_fact,
        other_namespace_episode,
        relation="contradicts",
        context="when condition Y is absent",
        asserted_by="evaluator-b",
    )
    with pytest.raises(ValueError, match="invalid fact-evidence relation"):
        R.add_fact_evidence(
            con, fact_id, other_namespace_episode, relation="probably_supports"
        )
    assert con.execute("SELECT COUNT(*) FROM fact_evidence").fetchone()[0] == 3
    contexts = {
        row["context"]
        for row in con.execute(
            "SELECT context FROM fact_evidence "
            "WHERE relation IN ('supports','contradicts')"
        )
    }
    assert contexts == {"only under condition Y", "when condition Y is absent"}
    assert evidence_audit(con, namespace="default")["typed_evidence_edges"] == 0
    assert evidence_audit(con, namespace="other")["typed_evidence_edges"] == 3


def test_owner_supersede_rejects_cross_namespace_facts(tmp_path):
    memory = Memory(db_path=str(tmp_path / "supersede.db"), embed_provider="hash")
    old_id = memory.store(
        "old value", kind="fact", entity="project", key="setting", namespace="one"
    )
    new_id = memory.store(
        "new value", kind="fact", entity="project", key="setting", namespace="two"
    )
    with pytest.raises(ValueError, match="different namespaces"):
        memory.supersede_fact(old_id, new_id)
    assert memory.con.execute("SELECT COUNT(*) FROM fact_relations").fetchone()[0] == 0


def test_assessments_preserve_disagreement_and_separate_confidence_weight(
    tmp_path,
):
    # T4.5 slice: two evaluators disagree on the same link; both rows
    # survive. Confidence (classification) != weight (evidential).
    con = DB.connect(str(tmp_path / "assess.db"), dim=64)
    episode_id = S.store_episode(con, "observed outcome", namespace="work")
    fact_id = S.store_fact(
        con, "project", "claim", "a claim", namespace="work",
        source_episodes=[episode_id],
    )
    assert R.add_assessment(
        con, "evidence", fact_id, episode_id, "derived_from", "evaluator-a",
        verdict="supports", confidence=0.9, weight=0.4,
    )
    assert R.add_assessment(
        con, "evidence", fact_id, episode_id, "derived_from", "evaluator-b",
        verdict="contradicts", confidence=0.6, weight=0.9,
    )
    rows = R.list_assessments(con, fact_id=fact_id, namespace="work")
    assert {r["evaluator"] for r in rows} == {"evaluator-a", "evaluator-b"}
    by_eval = {r["evaluator"]: r for r in rows}
    assert (by_eval["evaluator-a"]["confidence"], by_eval["evaluator-a"]["weight"]) == (0.9, 0.4)
    assert by_eval["evaluator-b"]["verdict"] == "contradicts"
    # Same evaluator + context re-assessing replaces only their own row.
    assert R.add_assessment(
        con, "evidence", fact_id, episode_id, "derived_from", "evaluator-a",
        verdict="uncertain", confidence=0.3, weight=0.4,
    )
    rows = R.list_assessments(con, fact_id=fact_id, namespace="work")
    assert len(rows) == 2
    assert {r["evaluator"]: r["verdict"] for r in rows} == {
        "evaluator-a": "uncertain",
        "evaluator-b": "contradicts",
    }
    # Archive hygiene follows the edges: purging the episode removes
    # its evidence assessments; purging the fact removes the rest.
    R.remove_episode_links(con, {episode_id})
    assert R.list_assessments(con, fact_id=fact_id, namespace="work") == []
    other_fact = S.store_fact(con, "project", "other", "another claim", namespace="work")
    assert R.add_assessment(
        con, "relation", fact_id, other_fact, "derived_from", "evaluator-a",
        verdict="contradicts", confidence=0.8, weight=0.5,
    )
    R.remove_fact_links(con, {other_fact})
    assert R.list_assessments(con, fact_id=fact_id, namespace="work") == []


def test_recall_annotates_fact_assessment_counts(tmp_path):
    # Step 10: SDK recall fact hits carry supports/contradicts counts,
    # absent when the fact has no such assessments.
    memory = Memory(db_path=str(tmp_path / "annot.db"), embed_provider="hash")
    episode_id = memory.store("observed outcome evidence", namespace="work")
    fact_id = S.store_fact(
        memory.con, "project", "claim", "annotated claim about outcomes",
        source_episodes=[episode_id], namespace="work",
    )
    plain_id = S.store_fact(
        memory.con, "project", "plain", "unannotated plain claim text",
        namespace="work",
    )
    assert memory.assess(
        "evidence", fact_id, episode_id, "derived_from", "evaluator-a",
        verdict="supports", confidence=0.9, weight=0.5,
    )
    assert memory.assess(
        "evidence", fact_id, episode_id, "derived_from", "evaluator-b",
        verdict="contradicts", confidence=0.7, weight=0.6,
    )
    hits = memory.recall("annotated claim outcomes", namespace="work", k=5)
    by_id = {h["ref_id"]: h for h in hits}
    assert by_id[fact_id]["meta"]["assessments"] == {
        "supports": 1,
        "contradicts": 1,
    }, by_id[fact_id]["meta"]
    assert "assessments" not in by_id[plain_id]["meta"]


def test_assessment_validation_and_namespace_gates(tmp_path):
    con = DB.connect(str(tmp_path / "assess2.db"), dim=64)
    episode_id = S.store_episode(con, "evidence", namespace="one")
    fact_id = S.store_fact(con, "project", "claim", "a claim", namespace="one")
    with pytest.raises(ValueError, match="confidence"):
        R.add_assessment(
            con, "evidence", fact_id, episode_id, "derived_from", "ev",
            confidence=1.5,
        )
    with pytest.raises(ValueError, match="invalid evidence verdict"):
        R.add_assessment(
            con, "evidence", fact_id, episode_id, "derived_from", "ev",
            verdict="supersedes",
        )
    with pytest.raises(ValueError, match="invalid assessment edge_kind"):
        R.add_assessment(con, "bogus", fact_id, episode_id, "derived_from", "ev")
    assert not R.add_assessment(
        con, "evidence", fact_id, "missing-episode", "derived_from", "ev"
    )
    other_episode = S.store_episode(con, "other ns evidence", namespace="two")
    assert not R.add_assessment(
        con, "evidence", fact_id, other_episode, "derived_from", "ev"
    )
    assert con.execute("SELECT COUNT(*) FROM fact_assessments").fetchone()[0] == 0
