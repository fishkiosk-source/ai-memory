"""v0.8 eval: forget is undoable (trash), auto-purges after 30d, backups pruned."""

import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ai_memory import store as S
from ai_memory.sdk import Memory


def _mem():
    return Memory(db_path=tempfile.mktemp(suffix=".db"), embed_provider="hash")


def test_forget_restore_roundtrip():
    m = _mem()
    m.store("Remember: safety net test phrase")
    assert m.forget(query="safety net") == 1
    assert not any(
        "safety net" in h["text"].lower() for h in m.recall("safety net", k=5)
    ), "trashed must be unrecallable"
    assert m.restore(query="safety net") == 1
    assert any(
        "safety net" in h["text"].lower() for h in m.recall("safety net", k=5)
    ), "restored must recall"


def test_forget_fact_restore():
    m = _mem()
    m.store("helix", kind="fact", entity="user", key="editor")
    assert m.forget(query="helix") == 1
    assert m.stats()["facts"] == 0
    assert m.restore(ref_id=None, query="helix") == 1
    assert m.stats()["facts"] == 1
    assert any("helix" in h["text"].lower() for h in m.recall("editor", k=3))


def test_trash_purges_after_30d():
    m = _mem()
    m.store("ephemeral oops")
    assert m.forget(query="ephemeral") == 1
    # age the trash row past the grace window
    m.con.execute("UPDATE trash SET deleted_at=?", (time.time() - 31 * 86400,))
    m.con.commit()
    assert m.vacuum(trash_days=30) >= 1
    assert m.restore(query="ephemeral") == 0, "purged trash must stay gone"


def test_episode_source_survives_forget_restore_window():
    m = _mem()
    episode_id = m.store("source episode for a fact")
    S.store_fact(
        m.con,
        "project",
        "source-link",
        "fact derived from source episode",
        source_episodes=[episode_id],
    )

    assert m.forget(ref_id=episode_id) == 1
    trashed = m.doctor_evidence()
    assert trashed["trashed_episode_refs"] == 1
    assert trashed["missing_episode_refs"] == 0
    assert trashed["typed_evidence_edges"] == 1
    assert trashed["trashed_typed_edges"] == 1

    assert m.restore(ref_id=episode_id) == 1
    restored = m.doctor_evidence()
    assert restored["active_episode_refs"] == 1
    assert restored["trashed_episode_refs"] == 0
    assert restored["missing_episode_refs"] == 0
    assert restored["trashed_typed_edges"] == 0


def test_trash_purge_detaches_episode_sources():
    m = _mem()
    episode_id = m.store("source episode to permanently purge")
    fact_id = S.store_fact(
        m.con,
        "project",
        "purged-source",
        "fact keeps its value after source purge",
        source_episodes=[episode_id],
    )
    assert m.forget(ref_id=episode_id) == 1
    m.con.execute(
        "UPDATE trash SET deleted_at=? WHERE id=?",
        (time.time() - 31 * 86400, episode_id),
    )
    m.con.commit()

    assert m.vacuum(trash_days=30) >= 1
    refs = json.loads(
        m.con.execute(
            "SELECT source_episodes FROM facts WHERE id=?", (fact_id,)
        ).fetchone()[0]
    )
    assert refs == []
    audit = m.doctor_evidence()
    assert audit["trashed_episode_refs"] == 0
    assert audit["missing_episode_refs"] == 0
    assert audit["typed_evidence_edges"] == 0


def test_episode_vacuum_detaches_active_and_restorable_fact_sources():
    m = _mem()
    episode_id = m.store("old low-salience source episode", importance=0.01)
    m.con.execute(
        "UPDATE episodes SET ts=?,importance=0.01,processed=1 WHERE id=?",
        (time.time() - 100 * 86400, episode_id),
    )
    active_fact_id = S.store_fact(
        m.con,
        "project",
        "active-source",
        "active fact survives source vacuum",
        source_episodes=[episode_id],
    )
    trashed_fact_id = S.store_fact(
        m.con,
        "project",
        "trashed-source",
        "restorable fact survives source vacuum",
        source_episodes=[episode_id],
    )
    assert m.forget(ref_id=trashed_fact_id) == 1
    m.con.commit()

    assert m.vacuum(older_than_days=90) >= 1
    assert m.stats()["episodes"] == 0
    active_refs = json.loads(
        m.con.execute(
            "SELECT source_episodes FROM facts WHERE id=?", (active_fact_id,)
        ).fetchone()[0]
    )
    assert active_refs == []

    assert m.restore(ref_id=trashed_fact_id) == 1
    restored_refs = json.loads(
        m.con.execute(
            "SELECT source_episodes FROM facts WHERE id=?", (trashed_fact_id,)
        ).fetchone()[0]
    )
    assert restored_refs == []
    audit = m.doctor_evidence()
    assert audit["missing_episode_refs"] == 0
    assert audit["facts_without_sources"] == 2
    assert audit["typed_evidence_edges"] == 0


def test_permanent_fact_purge_removes_typed_edges():
    m = _mem()
    episode_id = m.store("source for a superseded fact")
    old_id = S.store_fact(
        m.con,
        "project",
        "replace-me",
        "old value",
        source_episodes=[episode_id],
    )
    S.store_fact(m.con, "project", "replace-me", "new value")
    assert m.con.execute("SELECT COUNT(*) FROM fact_relations").fetchone()[0] == 1
    assert m.con.execute("SELECT COUNT(*) FROM fact_evidence").fetchone()[0] == 1

    assert m.forget(ref_id=old_id) == 1
    m.con.execute(
        "UPDATE trash SET deleted_at=? WHERE id=?", (time.time() - 31 * 86400, old_id)
    )
    m.con.commit()
    assert m.vacuum(trash_days=30) >= 1
    assert m.con.execute("SELECT COUNT(*) FROM fact_relations").fetchone()[0] == 0
    assert m.con.execute("SELECT COUNT(*) FROM fact_evidence").fetchone()[0] == 0


def test_backup_prune_keep():
    m = _mem()
    m.store("backup prune check")
    made = [m.backup(keep=2) for _ in range(4)]
    import glob

    left = glob.glob(f"{m.db_path}.*.bak")
    assert len(left) == 2, left
    newest = Memory(db_path=max(left, key=os.path.getmtime), embed_provider="hash")
    assert newest.stats()["episodes"] == 1, "newest backup must hold the data"
    for p in made:
        for suf in ("", "-journal", "-wal", "-shm"):
            try:
                os.remove(p + suf)
            except OSError:
                pass


def test_backup_prune_drops_wal_siblings():
    """Prune must not orphan a deleted backup's -wal/-shm litter."""
    m = _mem()
    m.store("backup prune sibling check")
    old = m.backup(keep=1)
    old_mtime = os.path.getmtime(old)
    os.utime(old, (old_mtime - 10, old_mtime - 10))
    for suf in ("-wal", "-shm"):
        with open(old + suf, "wb") as f:
            f.write(b"stale")
    m.backup(keep=1)  # newer .bak exists now, so prune drops `old`
    assert not os.path.exists(old)
    assert not os.path.exists(old + "-wal")
    assert not os.path.exists(old + "-shm")


if __name__ == "__main__":
    for fn in (
        test_forget_restore_roundtrip,
        test_forget_fact_restore,
        test_trash_purges_after_30d,
        test_episode_source_survives_forget_restore_window,
        test_trash_purge_detaches_episode_sources,
        test_episode_vacuum_detaches_active_and_restorable_fact_sources,
        test_backup_prune_keep,
        test_backup_prune_drops_wal_siblings,
    ):
        fn()
        print(f"OK {fn.__name__}")
