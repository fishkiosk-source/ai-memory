"""v0.9 recall: time-range filters, frequency boost, namespace isolation."""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ai_memory.sdk import Memory

PROVIDER = os.environ.get("AI_MEMORY_EMBED", "hash")


def _mem(tmp_path) -> Memory:
    return Memory(db_path=str(tmp_path / "r09.db"), embed_provider=PROVIDER)


def test_range_filter(tmp_path):
    m = _mem(tmp_path)
    now = time.time()
    old_ts, new_ts = now - 60 * 86400, now - 1 * 86400
    for ts, txt in (
        (old_ts, "rangeprobe ancient decision alpha"),
        (new_ts, "rangeprobe recent decision beta"),
    ):
        eid = m.store(f"{txt} marker")
        m.con.execute("UPDATE episodes SET ts=? WHERE id=?", (ts, eid))
    m.con.commit()

    all_hits = [h["text"] for h in m.recall("rangeprobe decision", k=5)]
    assert any("alpha" in t for t in all_hits), all_hits
    assert any("beta" in t for t in all_hits), all_hits

    week = [
        h["text"] for h in m.recall("rangeprobe decision", k=5, since=now - 7 * 86400)
    ]
    assert all("alpha" not in t for t in week), week
    assert any("beta" in t for t in week), week

    past = [
        h["text"] for h in m.recall("rangeprobe decision", k=5, until=now - 30 * 86400)
    ]
    assert any("alpha" in t for t in past), past
    assert all("beta" not in t for t in past), past


def test_frequency_boost_and_logging(tmp_path):
    m = _mem(tmp_path)
    m.store("freqprobe the lighthouse keeper's log")
    first = m.recall("freqprobe lighthouse", k=3)
    assert first, "no hits at all"
    s0 = first[0]["score"]
    for _ in range(25):
        m.recall("freqprobe lighthouse", k=3)
    last = m.recall("freqprobe lighthouse", k=3)
    assert last[0]["score"] > s0, (s0, last[0]["score"])
    n = m.con.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]
    assert n >= 25, n  # every recall logs its hits


def test_namespace_isolation(tmp_path):
    m = _mem(tmp_path)
    m.store("Quinoa is the codeword", namespace="probe")
    default_hits = [h["text"] for h in m.recall("codeword", k=5)]
    assert all("Quinoa" not in t for t in default_hits), default_hits
    scoped = [h["text"] for h in m.recall("codeword", k=5, namespace="probe")]
    assert any("Quinoa" in t for t in scoped), scoped


def test_maintenance_prunes_access_log(tmp_path):
    m = _mem(tmp_path)
    eid = m.store("pruneprobe episode")
    ancient = time.time() - 100 * 86400
    m.con.execute(
        "INSERT INTO access_log(ref_id,store,accessed_at) VALUES(?,?,?)",
        (eid, "episode", ancient),
    )
    m.con.execute(
        "INSERT INTO access_log(ref_id,store,accessed_at) VALUES(?,?,?)",
        ("no-such-id", "episode", time.time()),
    )
    m.con.commit()
    out = m.maintenance()
    left = m.con.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]
    assert left == 0, (out, left)


def test_recall_suppresses_cross_store_near_duplicate(tmp_path):
    # The same statement stored as an episode and again as a fact (the
    # consolidator/agent duplicate shape) must not burn two top-k slots:
    # one copy survives and the next distinct row fills the result.
    from ai_memory import db as DB
    from ai_memory import recall as R
    from ai_memory import store as S

    con = DB.connect(str(tmp_path / "dedupe.db"), dim=64)
    dup_text = (
        "vaultprobe docs vault location is /home/llm/docs with opencode "
        "and harness2 material stored there for reference"
    )
    ep_id = S.store_episode(con, dup_text)
    fact_id = S.store_fact(con, "user", "vaultprobe", dup_text)
    distinct_id = S.store_episode(
        con, "vaultprobe unrelated cooking recipes and kitchen timer notes"
    )
    hits = R.recall(con, "vaultprobe docs vault location", 2)
    ids = [h.ref_id for h in hits]
    assert len(ids) == 2, [(h.store, h.text) for h in hits]
    assert {ep_id, fact_id} & set(ids) and not {ep_id, fact_id} <= set(ids), ids
    assert distinct_id in ids, ids


def test_recall_keeps_competing_facts_visible(tmp_path):
    # T4.4 guard: dedupe is cross-store only. Two similar facts under
    # different keys both stay in recall for owner review (doctor flags them).
    from ai_memory import db as DB
    from ai_memory import recall as R
    from ai_memory import store as S

    con = DB.connect(str(tmp_path / "keepfacts.db"), dim=64)
    a = S.store_fact(
        con, "user", "compete-a", "competeprobe measured final result alpha beta gamma"
    )
    b = S.store_fact(
        con, "user", "compete-b", "competeprobe measured final result alpha beta gamma"
    )
    hits = R.recall(con, "competeprobe measured final", 5)
    assert {a, b} <= {h.ref_id for h in hits}


def test_recall_exposes_score_components_in_meta(tmp_path):
    # T4.6 calibration slice: hits carry vec_sim/lex so consumers can
    # tell relevance from importance/frequency. Ranking unchanged.
    m = _mem(tmp_path)
    m.store("componentprobe the exact answer lives here", namespace="comp")
    hits = m.recall("componentprobe exact answer", namespace="comp", k=3)
    assert hits, "no hits"
    meta = hits[0]["meta"]
    assert meta["lex"] > 0, meta  # exact-token hit earns lexical score
    assert 0.0 <= meta["vec_sim"] <= 1.0, meta
    # Temporal meta from Step 3 coexists with components.
    assert "stale" in meta and "access_count" in meta, meta
    # Direct recall without a query vector reports vec_sim 0.0 honestly.
    from ai_memory import db as DB
    from ai_memory import recall as R

    con = DB.connect(str(tmp_path / "comp.db"), dim=64)
    from ai_memory import store as S

    fid = S.store_fact(con, "user", "answer", "componentprobe exact answer text")
    direct = R.recall(con, "componentprobe exact", 3)
    top = next(h for h in direct if h.ref_id == fid)
    assert top.meta["vec_sim"] == 0.0 and top.meta["lex"] > 0, top.meta


def test_recall_relevance_gate(tmp_path):
    # Step 9: optional OR gate on vec_sim/lex drops ambient noise hits
    # while exact-token (lex) and paraphrase (vec) relevant hits pass.
    from ai_memory import db as DB
    from ai_memory import recall as R
    from ai_memory import store as S
    from ai_memory.embeddings import HashEmbedder

    con = DB.connect(str(tmp_path / "gate.db"), dim=64)
    emb = HashEmbedder(64)
    exact_text = "gateprobe alpha beta gamma exact tokens in this row"
    exact = S.store_episode(con, exact_text, vec=emb.embed(exact_text))
    para_text = "user prefers dark themes in every application window"
    para = S.store_episode(con, para_text, vec=emb.embed(para_text))
    noise_text = "cooking recipes tomato basil pasta dinner notes"
    S.store_episode(con, noise_text, vec=emb.embed(noise_text))

    # Lex channel: exact-token query, no vector -> kept via lex alone.
    hits = R.recall(con, "gateprobe alpha beta", 5, min_lex=0.3)
    assert exact in {h.ref_id for h in hits}, [(h.ref_id, h.meta) for h in hits]
    # Vec channel: zero lexical overlap query, vector identical to the
    # paraphrase row -> kept via vec_sim alone, noise dropped.
    hits = R.recall(
        con,
        "completely different wording entirely",
        5,
        qvec=emb.embed(para_text),
        min_vec_sim=0.9,
        min_lex=0.9,
    )
    assert [h.ref_id for h in hits] == [para], [(h.ref_id, h.meta) for h in hits]
    # Impossible thresholds -> nothing survives (ambient path injects
    # nothing instead of confident noise).
    assert R.recall(con, "gateprobe alpha", 5, min_vec_sim=0.99, min_lex=0.99) == []
    # No gate -> previous behavior (hits returned).
    assert R.recall(con, "gateprobe alpha", 5)


def test_fts_rank_uses_relevance_not_insertion_order(tmp_path):
    # v0.9.2: FTS query lacked ORDER BY bm25(), so rank 0 was the OLDEST row and
    # a brand-new exact match landed last in the FTS component (0.056 vs 1.0).
    from ai_memory import db as DB
    from ai_memory import recall as R
    from ai_memory import store as S

    con = DB.connect(str(tmp_path / "fts.db"), dim=64)
    weak = S.store_fact(con, "project", "notes", "mcp server mentioned in passing")
    strong = S.store_fact(
        con,
        "project",
        "mcp.reload",
        "mcp reload script for server code editing after changes",
    )
    hits = R.recall(con, "mcp reload script server code editing", 5)
    assert hits[0].ref_id == strong
    assert {h.ref_id for h in hits} == {weak, strong}
