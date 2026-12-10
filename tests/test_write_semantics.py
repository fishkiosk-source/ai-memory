"""T1.2/T1.3/T2.4: write-path semantic conflict resolution + merge."""

import sys

sys.path.insert(0, "src")

from ai_memory import db as DB
from ai_memory import doctor
from ai_memory import recall as R
from ai_memory import store as S
from ai_memory.embeddings import HashEmbedder


def _setup(tmp_path):
    con = DB.connect(str(tmp_path / "t.db"), dim=64)
    emb = HashEmbedder(64)
    return con, emb


def test_cross_key_similarity_preserves_both_for_review(tmp_path):
    con, emb = _setup(tmp_path)
    old_id = S.store_fact(
        con,
        "user",
        "model-table-old",
        "FINAL measured table strict accuracy comparison",
        vec=emb.embed(
            "user model-table FINAL measured table strict accuracy comparison"
        ),
    )
    new_id = S.store_fact(
        con,
        "user",
        "model-scorecard",
        "FINAL measured table strict accuracy comparison",
        vec=emb.embed(
            "user model-scorecard FINAL measured table strict accuracy comparison"
        ),
    )
    old = con.execute(
        "SELECT status,superseded_by FROM facts WHERE id=?", (old_id,)
    ).fetchone()
    assert old["status"] == "active"
    assert old["superseded_by"] is None
    assert (
        con.execute("SELECT status FROM facts WHERE id=?", (new_id,)).fetchone()[
            "status"
        ]
        == "active"
    )
    # Semantic similarity is surfaced for review; it does not mutate either fact.
    audit = doctor.fact_audit(con, embed_fn=emb.embed, sim_threshold=0.85)
    assert len(audit["conflicts"]) == 1
    assert {audit["conflicts"][0][side]["key"] for side in ("a", "b")} == {
        "model-table-old",
        "model-scorecard",
    }
    assert con.execute("SELECT COUNT(*) FROM fact_relations").fetchone()[0] == 0
    assert (
        con.execute("SELECT COUNT(*) FROM facts_fts WHERE id=?", (old_id,)).fetchone()[
            0
        ]
        == 1
    )
    assert (
        con.execute("SELECT COUNT(*) FROM vec_facts WHERE id=?", (old_id,)).fetchone()[
            0
        ]
        == 1
    )
    # Recall retains both until an owner explicitly supersedes one.
    hits = R.recall(
        con, "FINAL measured table", 5, qvec=emb.embed("FINAL measured table strict")
    )
    assert {h.ref_id for h in hits if h.store == "fact"} == {old_id, new_id}


def test_cross_key_similarity_does_not_auto_supersede_by_confidence(tmp_path):
    con, emb = _setup(tmp_path)
    old_id = S.store_fact(
        con,
        "user",
        "editor",
        "user editor configured editor nvim",
        vec=emb.embed("user configured editor nvim"),
        confidence=1.0,
    )
    new_id = S.store_fact(
        con,
        "user",
        "defaults",
        "user configured editor nvim",
        vec=emb.embed("user configured editor nvim"),
        confidence=0.6,
    )
    old = con.execute("SELECT status FROM facts WHERE id=?", (old_id,)).fetchone()
    new = con.execute("SELECT status FROM facts WHERE id=?", (new_id,)).fetchone()
    assert old["status"] == new["status"] == "active"


def test_no_vec_keeps_both(tmp_path):
    con, emp = _setup(tmp_path)  # noqa: F841
    a = S.store_fact(con, "user", "k1", "identical text stored offline without vectors")
    b = S.store_fact(con, "user", "k2", "identical text stored offline without vectors")
    assert (
        con.execute(
            "SELECT COUNT(*) FROM facts WHERE status='active' AND id IN (?,?)", (a, b)
        ).fetchone()[0]
        == 2
    )  # offline-first: no vec → no semantic call, plain insert


def test_same_key_supersede_cleans_slots(tmp_path):
    con, emb = _setup(tmp_path)
    old_id = S.store_fact(
        con, "user", "editor", "editor is nvim", vec=emb.embed("user editor is nvim")
    )
    S.store_fact(
        con, "user", "editor", "editor is helix", vec=emb.embed("user editor is helix")
    )
    assert (
        con.execute("SELECT status FROM facts WHERE id=?", (old_id,)).fetchone()[
            "status"
        ]
        == "superseded"
    )
    assert (
        con.execute("SELECT COUNT(*) FROM facts_fts WHERE id=?", (old_id,)).fetchone()[
            0
        ]
        == 0
    )
    assert (
        con.execute("SELECT COUNT(*) FROM vec_facts WHERE id=?", (old_id,)).fetchone()[
            0
        ]
        == 0
    )


def test_procedure_semantic_merge(tmp_path):
    con, emb = _setup(tmp_path)
    p1 = S.store_procedure(
        con,
        trigger="restart the llama server",
        steps="systemctl --user restart llamacpp then check /health",
        vec=emb.embed(
            "restart the llama server systemctl restart llamacpp check health"
        ),
        namespace="default",
    )
    p2 = S.store_procedure(
        con,
        trigger="llama server restart how to",
        steps="systemctl --user restart llamacpp then check /health again",
        vec=emb.embed(
            "llama server restart how to systemctl restart llamacpp check health"
        ),
        namespace="default",
    )
    assert p1 == p2
    assert con.execute("SELECT COUNT(*) FROM procedures").fetchone()[0] == 1
    assert (
        con.execute("SELECT uses FROM procedures WHERE id=?", (p1,)).fetchone()["uses"]
        == 2
    )


def test_procedure_unrelated_no_merge(tmp_path):
    con, emb = _setup(tmp_path)
    S.store_procedure(
        con,
        trigger="rotate api keys",
        steps="vault policy update every 90 days",
        vec=emb.embed("rotate api keys vault policy update"),
    )
    S.store_procedure(
        con,
        trigger="print labels",
        steps="lpr printer queue with label stock",
        vec=emb.embed("print labels printer queue stock"),
    )
    assert con.execute("SELECT COUNT(*) FROM procedures").fetchone()[0] == 2


def test_supersede_sdk_method(tmp_path):
    con, emb = _setup(tmp_path)
    old_id = S.store_fact(
        con,
        "user",
        "measured",
        "fact A measured final",
        vec=emb.embed("fact A measured final"),
    )
    new_id = S.store_fact(
        con,
        "user",
        "final",
        "fact A measured newer",
        vec=emb.embed("fact A measured newer"),
    )
    # Similarity only proposes review candidates; explicit owner verdicts mutate.
    from ai_memory.sdk import Memory as M

    m = M(db_path=str(tmp_path / "t.db"), embed_provider="hash", dim=64)
    out = m.supersede_fact(old_id, new_id)
    assert out["superseded"] == old_id and out["by"] == new_id
    assert (
        con.execute("SELECT status FROM facts WHERE id=?", (old_id,)).fetchone()[
            "status"
        ]
        == "superseded"
    )
    assert (
        con.execute("SELECT COUNT(*) FROM vec_facts WHERE id=?", (old_id,)).fetchone()[
            0
        ]
        == 0
    )
    with_m = M(db_path=str(tmp_path / "t.db"), embed_provider="hash", dim=64)
    try:
        with_m.supersede_fact("nope", new_id)
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_fact_store_normalizes_prefixed_key_and_value(tmp_path):
    # Agents store rendered fact lines as values ("user.name = Sam...") and
    # sometimes repeat the entity in the key ("user.name" for entity=user).
    # Both forms must land on the clean (entity, key, value) row, not spawn a
    # parallel double-prefixed fact.
    con, emb = _setup(tmp_path)
    fid = S.store_fact(
        con,
        "user",
        "user.name",
        "user.name = Sam is the user of this box",
        vec=emb.embed("user name Sam is the user of this box"),
    )
    row = con.execute(
        "SELECT entity,key,value FROM facts WHERE id=?", (fid,)
    ).fetchone()
    assert (row["entity"], row["key"], row["value"]) == (
        "user",
        "name",
        "Sam is the user of this box",
    )
    # The clean form of the same fact reinforces the same row.
    again = S.store_fact(
        con,
        "user",
        "name",
        "Sam is the user of this box",
        vec=emb.embed("user name Sam is the user of this box"),
    )
    assert again == fid
    assert (
        con.execute("SELECT COUNT(*) FROM facts WHERE status='active'").fetchone()[0]
        == 1
    )
    # A different entity's prefix in the value is also a rendered line.
    other = S.store_fact(
        con,
        "user",
        "harness-schedules",
        "project.harness-schedules = nightly jobs run here",
        vec=emb.embed("user harness-schedules nightly jobs run here"),
    )
    assert (
        con.execute("SELECT value FROM facts WHERE id=?", (other,)).fetchone()[0]
        == "nightly jobs run here"
    )
    # Legacy rows written before normalization clean up at read time.
    con.execute(
        "UPDATE facts SET key='user.editor', value='user.editor = nvim is the editor' WHERE id=?",
        (other,),
    )
    con.commit()
    hits = R.recall(con, "nvim editor", 5, qvec=emb.embed("nvim editor"))
    rendered = [h.text for h in hits if h.ref_id == other]
    assert rendered == ["user.editor = nvim is the editor"], rendered


def test_namespace_isolation_in_collision(tmp_path):
    con, emb = _setup(tmp_path)
    old_id = S.store_fact(
        con,
        "user",
        "k1",
        "shared phrase alpha beta gamma delta epsilon",
        vec=emb.embed("user k1 shared phrase alpha beta gamma delta epsilon"),
        namespace="ns1",
    )
    new_id = S.store_fact(
        con,
        "user",
        "k2",
        "shared phrase alpha beta gamma delta epsilon",
        vec=emb.embed("user k2 shared phrase alpha beta gamma delta epsilon"),
        namespace="ns2",
    )
    # Different namespaces remain isolated and no cross-key auto-supersede occurs.
    assert (
        con.execute("SELECT status FROM facts WHERE id=?", (old_id,)).fetchone()[
            "status"
        ]
        == "active"
    )
    assert (
        con.execute("SELECT status FROM facts WHERE id=?", (new_id,)).fetchone()[
            "status"
        ]
        == "active"
    )
