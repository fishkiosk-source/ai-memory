"""v0.4 eval: namespace isolation + export/import roundtrip + backup."""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ai_memory import store as S
from ai_memory.sdk import Memory


def test_namespace_isolation():
    a = Memory(
        db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash", namespace="work"
    )
    a.store("Deploy freezes on Fridays, no exceptions")
    b = Memory(db_path=a.db_path, embed_provider="hash", namespace="personal")
    b.store("Deploy sourdough starter on Fridays for pizza night")
    got_a = a.recall("deploy fridays", k=5)
    got_b = b.recall("deploy fridays", k=5)
    assert any("freezes" in h["text"].lower() for h in got_a), got_a
    assert all("freezes" not in h["text"].lower() for h in got_b), got_b
    assert any("sourdough" in h["text"].lower() for h in got_b), got_b


def test_consolidate_stays_in_namespace():
    m = Memory(
        db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash", namespace="work"
    )
    m.store("My editor is helix")
    m.consolidate()
    assert m.recall("which editor?", k=3), "own ns must see distilled fact"
    other = Memory(db_path=m.db_path, embed_provider="hash", namespace="personal")
    assert not any(
        "helix" in h["text"].lower() for h in other.recall("which editor?", k=5)
    ), "ns leak"


def test_export_import_roundtrip():
    src = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    src.store("User prefers dark mode")
    src.store("Portugal", kind="fact", entity="user", key="vacation")
    src.store("Run onboard.sh first", kind="procedure", key="onboard")
    assert src.stats()["episodes"] == 1
    path = tempfile.mktemp(suffix=".jsonl")
    res = src.export(path)
    assert res["episodes"] == 1 and res["facts"] == 1 and res["procedures"] == 1, res
    assert json.loads(open(path).readline())["format"] == "ai-memory-export"

    dst = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    got = dst.import_(path)
    assert got["episodes"] == 1 and got["facts"] == 1, got
    assert dst.stats()["episodes"] == 1 and dst.stats()["facts"] == 1
    assert any("dark mode" in h["text"].lower() for h in dst.recall("dark mode", k=3))
    os.remove(path)


def test_export_prunes_trashed_episode_source_without_mutating_live_fact():
    src = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    active_id = src.store("active evidence episode")
    trashed_id = src.store("soft-deleted evidence episode")
    cross_namespace_id = src.store(
        "other namespace evidence episode", namespace="other"
    )
    fact_id = S.store_fact(
        src.con,
        "project",
        "export-source",
        "claim with active and trashed sources",
        source_episodes=[active_id, trashed_id, cross_namespace_id],
    )
    assert src.forget(ref_id=trashed_id) == 1

    path = tempfile.mktemp(suffix=".jsonl")
    exported = src.export(path)
    assert exported["source_links_pruned"] == 2
    assert exported["edges_pruned"] == 1
    assert exported["fact_evidence"] == 1
    live_refs = json.loads(
        src.con.execute(
            "SELECT source_episodes FROM facts WHERE id=?", (fact_id,)
        ).fetchone()[0]
    )
    assert live_refs == [active_id, trashed_id, cross_namespace_id]
    rows = [json.loads(line) for line in open(path).read().splitlines()]
    fact_row = next(item["row"] for item in rows if item.get("table") == "facts")
    assert json.loads(fact_row["source_episodes"]) == [active_id]

    dst = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    imported = dst.import_(path)
    assert imported["source_links_pruned"] == 0
    assert imported["fact_evidence"] == 1
    audit = dst.doctor_evidence()
    assert audit["active_episode_refs"] == 1
    assert audit["missing_episode_refs"] == 0
    assert audit["typed_evidence_edges"] == 1
    os.remove(path)


def test_import_prunes_unresolved_source_episode_ids():
    src = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    episode_id = src.store("episode omitted from portable file")
    S.store_fact(
        src.con,
        "project",
        "missing-import-source",
        "claim whose source is omitted",
        source_episodes=[episode_id],
    )
    original = tempfile.mktemp(suffix=".jsonl")
    src.export(original)
    omitted = tempfile.mktemp(suffix=".jsonl")
    with open(original) as source, open(omitted, "w") as target:
        for line in source:
            item = json.loads(line)
            if item.get("table") == "episodes" and item["row"]["id"] == episode_id:
                continue
            target.write(line)

    dst = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    imported = dst.import_(omitted)
    assert imported["source_links_pruned"] == 1
    assert imported["edges_pruned"] == 1
    audit = dst.doctor_evidence()
    assert audit["missing_episode_refs"] == 0
    assert audit["facts_without_sources"] == 1
    assert audit["missing_typed_endpoints"] == 0
    os.remove(original)
    os.remove(omitted)


def test_import_prunes_cross_namespace_source_episode_ids():
    src = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    episode_id = src.store("episode changes namespace in portable file")
    S.store_fact(
        src.con,
        "project",
        "cross-namespace-import-source",
        "claim with cross-namespace source",
        source_episodes=[episode_id],
    )
    original = tempfile.mktemp(suffix=".jsonl")
    src.export(original)
    changed = tempfile.mktemp(suffix=".jsonl")
    with open(original) as source, open(changed, "w") as target:
        for line in source:
            item = json.loads(line)
            if item.get("table") == "episodes" and item["row"]["id"] == episode_id:
                item["row"]["ns"] = "other"
                line = json.dumps(item) + "\n"
            target.write(line)

    dst = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    imported = dst.import_(changed)
    assert imported["source_links_pruned"] == 1
    assert imported["edges_pruned"] == 1
    audit = dst.doctor_evidence()
    assert audit["cross_namespace_episode_refs"] == 0
    assert audit["missing_episode_refs"] == 0
    os.remove(original)
    os.remove(changed)


def test_import_backfills_typed_edges_from_legacy_export():
    src = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    episode_id = src.store("legacy export source episode")
    old_id = S.store_fact(
        src.con,
        "project",
        "legacy-choice",
        "old value",
        source_episodes=[episode_id],
    )
    new_id = S.store_fact(src.con, "project", "legacy-choice", "new value")
    current = tempfile.mktemp(suffix=".jsonl")
    src.export(current)
    legacy = tempfile.mktemp(suffix=".jsonl")
    with open(current) as source, open(legacy, "w") as target:
        for line in source:
            item = json.loads(line)
            if item.get("table") not in {"fact_evidence", "fact_relations"}:
                target.write(line)

    dst = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    dst.import_(legacy)
    evidence = dst.con.execute(
        "SELECT fact_id,episode_id,relation,asserted_by,ns FROM fact_evidence"
    ).fetchall()
    assert [tuple(row) for row in evidence] == [
        (old_id, episode_id, "derived_from", "migration", "default")
    ]
    relation = dst.con.execute(
        "SELECT src_fact_id,dst_fact_id,relation,ns FROM fact_relations"
    ).fetchone()
    assert tuple(relation) == (new_id, old_id, "supersedes", "default")
    os.remove(current)
    os.remove(legacy)


def test_typed_fact_relations_roundtrip():
    src = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    old_id = S.store_fact(src.con, "project", "versioned", "old version")
    new_id = S.store_fact(src.con, "project", "versioned", "new version")
    path = tempfile.mktemp(suffix=".jsonl")
    src.export(path)

    dst = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    imported = dst.import_(path)
    assert imported["fact_relations"] == 1
    relation = dst.con.execute(
        "SELECT src_fact_id,dst_fact_id,relation,ns FROM fact_relations"
    ).fetchone()
    assert tuple(relation) == (new_id, old_id, "supersedes", "default")
    os.remove(path)


def test_backup_opens():
    m = Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")
    m.store("remember this for backup test")
    bak = m.backup()
    try:
        m2 = Memory(db_path=bak, embed_provider="hash")
        assert m2.stats()["episodes"] == 1, m2.stats()
    finally:
        for suf in ("", "-journal", "-wal", "-shm"):
            try:
                os.remove(bak + suf)
            except OSError:
                pass


if __name__ == "__main__":
    for fn in (
        test_namespace_isolation,
        test_consolidate_stays_in_namespace,
        test_export_import_roundtrip,
        test_export_prunes_trashed_episode_source_without_mutating_live_fact,
        test_import_prunes_unresolved_source_episode_ids,
        test_import_prunes_cross_namespace_source_episode_ids,
        test_import_backfills_typed_edges_from_legacy_export,
        test_typed_fact_relations_roundtrip,
        test_backup_opens,
    ):
        fn()
        print(f"OK {fn.__name__}")
