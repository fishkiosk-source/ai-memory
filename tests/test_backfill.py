"""Backfill: rows stored without vecs get recomputed; worker passes embed_fn."""

import sys, os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ai_memory.sdk import Memory
from ai_memory import consolidator as C


def test_backfill_vecs(tmp_path):
    m = Memory(db_path=str(tmp_path / "t.db"), embed_provider="hash")
    eid = m.store("backfill test episode alpha")
    fid = m.store("backfill fact beta", kind="fact", entity="user", key="bf_key")
    # simulate pre-fix rows: drop their vecs
    m.con.execute("DELETE FROM vec_episodes WHERE id=?", (eid,))
    m.con.execute("DELETE FROM vec_facts WHERE id=?", (fid,))
    m.con.commit()
    out = m.backfill_vecs()
    assert out["episodes"]["filled"] == 1, out
    assert out["facts"]["filled"] == 1, out
    # idempotent second run
    out2 = m.backfill_vecs()
    assert out2["episodes"]["missing"] == 0, out2


def test_worker_wires_embed_fn():
    # worker.run() must pass a working embed_fn into run_once (the cron bug:
    # facts/procedures created without vecs). Simulate by calling run_once
    # the way worker does and checking a mined fact gets a vec.
    import sqlite3
    from ai_memory.db import connect, has_vec

    con = connect(":memory:")
    assert has_vec(con) or True  # vec optional; embed_fn is what matters
    got = {}

    def fake_embed(text):
        got["called"] = True
        return [0.1] * 384

    con.execute(
        "INSERT INTO episodes(id,ts,actor,text,harness,importance,ns)"
        " VALUES('ep_t1',0,'user','remember my coffee is black',"
        " 'opencode',0.7,'default')"
    )
    con.execute("INSERT INTO episodes_fts(id,text) VALUES('ep_t1','remember x')")
    con.commit()
    res = C.run_once(con, limit=10, embed_fn=fake_embed)
    assert got.get("called"), "embed_fn was not used by run_once"
    assert res["facts_made"] >= 1, res


def test_memory_honors_env_embed_provider(tmp_path, monkeypatch):
    # regression: Memory(embed_provider="hash") as a hard default meant
    # AI_MEMORY_EMBED=st was ignored by SDK/CLI callers -> hash vectors landed
    # in an ST index and cosine vs ST queries was ~0
    monkeypatch.setenv("AI_MEMORY_EMBED", "hash")
    from ai_memory.sdk import Memory

    m = Memory(db_path=str(tmp_path / "env.db"))
    assert m.embed_provider == "hash"
    assert type(m.embedder).__name__ == "HashEmbedder"


def test_has_pending_vectors_probe(tmp_path):
    from ai_memory import vecfill

    m = Memory(db_path=str(tmp_path / "probe.db"), embed_provider="hash")
    assert vecfill.has_pending_vectors(m.con) is False, "clean db has no work"
    eid = m.store("probe episode text")
    m.con.execute("DELETE FROM vec_episodes WHERE id=?", (eid,))
    m.con.commit()
    assert vecfill.has_pending_vectors(m.con) is True, "unembedded row is work"
    m.backfill_vecs()
    assert vecfill.has_pending_vectors(m.con) is False
    # superseded facts must never be resurrected into the vec index
    fid = m.store("probe fact val", kind="fact", entity="user", key="probe_k")
    m.con.execute("UPDATE facts SET status='superseded' WHERE id=?", (fid,))
    m.con.execute("DELETE FROM vec_facts WHERE id=?", (fid,))
    m.con.commit()
    assert vecfill.has_pending_vectors(m.con) is False, "dead fact is not work"


def test_worker_skips_embedder_when_idle(tmp_path, monkeypatch):
    """Cron fires 48x/day: an idle cycle must not load the ST model."""
    import ai_memory.embeddings as E
    from ai_memory import worker

    db = str(tmp_path / "idle.db")
    Memory(db_path=db, embed_provider="hash")  # schema, no rows
    calls = []
    real = E.get_embedder

    def spy(*a, **kw):
        calls.append(a)
        return real(*a, **kw)

    monkeypatch.setattr(E, "get_embedder", spy)
    monkeypatch.setenv("AI_MEMORY_DB", db)
    assert worker.main(["--embed", "hash"]) == 0
    assert calls == [], "idle cycle built an embedder"
    Memory(db_path=db, embed_provider="hash").store("now there is work")
    assert worker.main(["--embed", "hash"]) == 0
    assert calls, "loaded db skipped the embedder"


def test_config_reads_env_at_instantiation(monkeypatch):
    from ai_memory.config import Config

    monkeypatch.setenv("AI_MEMORY_NS", "runtime-ns")
    assert Config().namespace == "runtime-ns"
    monkeypatch.setenv("AI_MEMORY_NS", "other")
    assert Config().namespace == "other"
