"""T1.1: doctor fact_audit tests."""

import sys

sys.path.insert(0, "src")

from ai_memory import db as DB
from ai_memory import doctor
from ai_memory import store as S
from ai_memory import trash as T
from ai_memory.embeddings import HashEmbedder


def _setup(tmp_path):
    con = DB.connect(str(tmp_path / "t.db"), dim=64)
    emb = HashEmbedder(64)
    return con, emb


def test_doctor_flags_cross_key_conflict(tmp_path):
    con, emb = _setup(tmp_path)
    S.store_fact(
        con,
        "user",
        "dial_radius",
        "prefers radius 40 for dial",
        vec=emb.embed("user dial_radius prefers radius 40 for dial"),
    )
    S.store_fact(
        con,
        "user",
        "dial_size",
        "prefers radius 40 for dial",
        vec=None,  # offline path: semantic check can't fire, doctor still spots pair
    )
    out = doctor.fact_audit(con, embed_fn=emb.embed)
    assert len(out["conflicts"]) == 1
    assert out["conflicts"][0]["a"]["key"] != out["conflicts"][0]["b"]["key"]
    rep = doctor.audit_report(out)
    assert "conflict" in rep.lower()


def test_doctor_flags_same_key_dupes(tmp_path):
    con, emb = _setup(tmp_path)
    fid = S.store_fact(
        con, "user", "editor", "editor is nvim", vec=emb.embed("user editor is nvim")
    )
    S.store_fact(
        con, "user", "editor", "editor is helix", vec=emb.embed("user editor is helix")
    )
    # force a same-key double-active to prove detection (write path guards it;
    # audit must catch invariant breaks from imports/restore)
    con.execute("UPDATE facts SET status='active' WHERE id=?", (fid,))
    con.commit()
    out = doctor.fact_audit(con, embed_fn=emb.embed)
    assert len(out["same_key_dupes"]) == 1


def test_doctor_dead_slots_from_supersede(tmp_path):
    con, emb = _setup(tmp_path)
    S.store_fact(
        con, "user", "editor", "editor is nvim", vec=emb.embed("user editor is nvim")
    )
    S.store_fact(
        con, "user", "editor", "editor is helix", vec=emb.embed("user editor is helix")
    )
    # T1.3: supersede now CLEANS old fts/vec slots; doctor must see zero dead
    out = doctor.fact_audit(con, embed_fn=emb.embed)
    assert out["superseded"] == 1
    assert out["dead_fts_slots"] == []
    assert out["dead_vec_slots"] == []
    # doctor still DETECTS manually-created dead slots (ghost index rows)
    con.execute(
        "INSERT INTO facts_fts(id,entity,key,value) VALUES('ghost','u','k','v')"
    )
    con.commit()
    out2 = doctor.fact_audit(con, embed_fn=emb.embed)
    assert "ghost" in out2["dead_fts_slots"]


def test_doctor_missing_vec_rows(tmp_path):
    con, emb = _setup(tmp_path)
    S.store_fact(con, "user", "note", "fact with no vector", vec=None)
    out = doctor.fact_audit(con, embed_fn=emb.embed)
    assert len(out["missing_vec_rows"]) == 1


def test_doctor_ignores_superseded_rows_in_missing_vec(tmp_path):
    # v0.9.1 T1.3: superseded facts lose their vec slot by design, and
    # backfill_vecs only refills active rows -> doctor must not cry wolf forever
    con, emb = _setup(tmp_path)
    old = S.store_fact(
        con, "user", "editor", "editor is nvim", vec=emb.embed("user editor is nvim")
    )
    S.store_fact(
        con, "user", "editor", "editor is helix", vec=emb.embed("user editor is helix")
    )
    assert (
        con.execute("SELECT status FROM facts WHERE id=?", (old,)).fetchone()["status"]
        == "superseded"
    )
    out = doctor.fact_audit(con, embed_fn=emb.embed)
    assert out["missing_vec_rows"] == []
    assert out["dead_vec_slots"] == []
    assert "missing vec rows" not in doctor.audit_report(out)


def test_doctor_namespace_filter(tmp_path):
    con, emb = _setup(tmp_path)
    S.store_fact(
        con,
        "user",
        "ns_a",
        "fact in namespace one",
        vec=emb.embed("fact in namespace one"),
        namespace="one",
    )
    S.store_fact(
        con,
        "user",
        "ns_b",
        "fact in namespace two",
        vec=emb.embed("fact in namespace two"),
        namespace="two",
    )
    out = doctor.fact_audit(con, embed_fn=emb.embed, namespace="one")
    assert out["active_facts"] == 1


def test_doctor_clean_db_no_conflicts(tmp_path):
    con, emb = _setup(tmp_path)
    S.store_fact(
        con, "user", "editor", "editor is nvim", vec=emb.embed("user editor is nvim")
    )
    S.store_fact(
        con, "user", "shell", "shell is zsh", vec=emb.embed("user shell is zsh")
    )
    out = doctor.fact_audit(con, embed_fn=emb.embed)
    assert out["conflicts"] == []
    assert out["same_key_dupes"] == []


def test_doctor_flags_prefixed_values_and_keys(tmp_path):
    con, emb = _setup(tmp_path)
    clean = S.store_fact(
        con, "user", "editor", "nvim is the editor", vec=emb.embed("user editor nvim")
    )
    legacy = S.store_fact(
        con, "user", "shell", "zsh is the shell", vec=emb.embed("user shell zsh")
    )
    # Simulate a pre-normalization row: write path would clean this today.
    con.execute(
        "UPDATE facts SET key='user.shell', value='user.shell = zsh is the shell' WHERE id=?",
        (legacy,),
    )
    con.commit()
    out = doctor.fact_audit(con, embed_fn=emb.embed)
    assert out["prefixed_values"] == [legacy]
    assert out["prefixed_keys"] == [legacy]
    assert clean not in out["prefixed_values"]
    rep = doctor.audit_report(out)
    assert "prefixed_values" in rep and "prefixed_keys" in rep


def test_doctor_flags_long_values_and_suspect_keys(tmp_path):
    con, emb = _setup(tmp_path)
    clean = S.store_fact(
        con, "user", "editor", "nvim is the editor", vec=emb.embed("user editor nvim")
    )
    long_id = S.store_fact(
        con, "project", "journal", "x" * 900, vec=emb.embed("project journal entry")
    )
    slug_id = S.store_fact(
        con,
        "learnings",
        "stage_1_scarcityselection_experiment_done_12",
        "experiment finished with seeded runs",
        vec=emb.embed("learnings experiment finished seeded runs"),
    )
    out = doctor.fact_audit(con, embed_fn=emb.embed)
    assert [v["id"] for v in out["long_values"]] == [long_id]
    assert out["long_values"][0]["chars"] == 900
    assert [v["id"] for v in out["suspect_keys"]] == [slug_id]
    assert clean not in [v["id"] for v in out["long_values"]]
    rep = doctor.audit_report(out)
    assert "long_values" in rep and "suspect_keys" in rep


def test_evidence_audit_distinguishes_active_trashed_missing_and_cross_namespace(
    tmp_path,
):
    con, _ = _setup(tmp_path)
    active_id = S.store_episode(con, "active evidence", namespace="one")
    cross_ns_id = S.store_episode(con, "other namespace evidence", namespace="two")
    trashed_id = S.store_episode(con, "trashed evidence", namespace="one")
    trashed_row = con.execute(
        "SELECT * FROM episodes WHERE id=?", (trashed_id,)
    ).fetchone()
    T.stash(con, "episodes", trashed_row)
    con.execute("DELETE FROM episodes WHERE id=?", (trashed_row["id"],))

    S.store_fact(
        con,
        "project",
        "linked",
        "claim with source references",
        source_episodes=[active_id, cross_ns_id, trashed_row["id"], "missing-episode"],
        namespace="one",
    )
    S.store_fact(con, "project", "unlinked", "claim without sources", namespace="one")
    con.commit()

    out = doctor.evidence_audit(con, namespace="one")
    assert out == {
        "namespace": "one",
        "facts": 2,
        "facts_with_sources": 1,
        "facts_without_sources": 1,
        "source_links": 4,
        "active_episode_refs": 2,
        "trashed_episode_refs": 1,
        "missing_episode_refs": 1,
        "cross_namespace_episode_refs": 1,
        "malformed_source_lists": 0,
        "typed_evidence_edges": 2,
        "typed_fact_relations": 0,
        "missing_typed_endpoints": 0,
        "trashed_typed_edges": 1,
        "cross_namespace_typed_edges": 0,
        "assessments": 0,
        "orphan_assessments": 0,
    }


def test_evidence_audit_reports_malformed_source_lists(tmp_path):
    con, _ = _setup(tmp_path)
    fact_id = S.store_fact(con, "project", "broken", "bad source list")
    con.execute("UPDATE facts SET source_episodes='not-json' WHERE id=?", (fact_id,))
    con.commit()

    out = doctor.evidence_audit(con)
    assert out["malformed_source_lists"] == 1
    assert out["facts_without_sources"] == 0
    assert "malformed_lists=1" in doctor.evidence_audit_report(out)


def test_evidence_audit_flags_invalid_source_ids(tmp_path):
    con, _ = _setup(tmp_path)
    fact_id = S.store_fact(con, "project", "broken", "bad source list")
    con.execute(
        "UPDATE facts SET source_episodes='[17, \"episode-id\"]' WHERE id=?",
        (fact_id,),
    )
    con.commit()

    out = doctor.evidence_audit(con)
    assert out["facts_with_sources"] == 1
    assert out["facts_without_sources"] == 0
    assert out["source_links"] == 1
    assert out["missing_episode_refs"] == 1
    assert out["malformed_source_lists"] == 1
