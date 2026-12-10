"""Portability: JSONL export/import (vectors recomputed) + file backup."""

from __future__ import annotations
import json
import os
import sqlite3
import time

FORMAT = "ai-memory-export"
VERSION = 1
TABLES = (
    "episodes",
    "facts",
    "procedures",
    "fact_evidence",
    "fact_relations",
    "fact_assessments",
)


def _filter_source_episodes(
    raw: str | None, fact_ns: str | None, episode_namespaces: dict[str, str]
) -> tuple[str | None, int]:
    """Keep only source IDs present in the same namespace; preserve malformed data."""
    try:
        refs = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return raw, 0
    if not isinstance(refs, list):
        return raw, 0
    ns = fact_ns or "default"
    valid = [
        ref
        for ref in refs
        if isinstance(ref, str) and episode_namespaces.get(ref) == ns
    ]
    pruned = len(refs) - len(valid)
    return (json.dumps(valid) if pruned else raw), pruned


def export_db(con: sqlite3.Connection, path: str) -> dict:
    counts = {}
    episode_namespaces = {
        r["id"]: (r["ns"] or "default")
        for r in con.execute("SELECT id, ns FROM episodes").fetchall()
    }
    fact_namespaces = {
        r["id"]: (r["ns"] or "default")
        for r in con.execute("SELECT id, ns FROM facts").fetchall()
    }
    source_links_pruned = 0
    edges_pruned = 0
    with open(path, "w") as f:
        f.write(
            json.dumps(
                {"format": FORMAT, "version": VERSION, "exported_at": time.time()}
            )
            + "\n"
        )
        for tbl in TABLES:
            try:
                cols = [
                    r["name"]
                    for r in con.execute(f"PRAGMA table_info({tbl})").fetchall()
                ]
            except Exception:
                continue
            n = 0
            for r in con.execute(f"SELECT * FROM {tbl}").fetchall():
                row = {c: r[c] for c in cols}
                if tbl == "facts":
                    row["source_episodes"], pruned = _filter_source_episodes(
                        row.get("source_episodes"), row.get("ns"), episode_namespaces
                    )
                    source_links_pruned += pruned
                elif tbl == "fact_evidence":
                    fact_ns = fact_namespaces.get(row["fact_id"])
                    episode_ns = episode_namespaces.get(row["episode_id"])
                    edge_ns = row.get("ns") or "default"
                    if fact_ns is None or fact_ns != episode_ns or fact_ns != edge_ns:
                        edges_pruned += 1
                        continue
                elif tbl == "fact_relations":
                    src_ns = fact_namespaces.get(row["src_fact_id"])
                    dst_ns = fact_namespaces.get(row["dst_fact_id"])
                    edge_ns = row.get("ns") or "default"
                    if src_ns is None or src_ns != dst_ns or src_ns != edge_ns:
                        edges_pruned += 1
                        continue
                elif tbl == "fact_assessments":
                    fact_ns = fact_namespaces.get(row["fact_id"])
                    if row.get("edge_kind") == "relation":
                        other_ns = fact_namespaces.get(row["other_id"])
                    else:
                        other_ns = episode_namespaces.get(row["other_id"])
                    edge_ns = row.get("ns") or "default"
                    if fact_ns is None or fact_ns != other_ns or fact_ns != edge_ns:
                        edges_pruned += 1
                        continue
                f.write(json.dumps({"table": tbl, "row": row}) + "\n")
                n += 1
            counts[tbl] = n
    return {
        "path": path,
        "bytes": os.path.getsize(path),
        "source_links_pruned": source_links_pruned,
        "edges_pruned": edges_pruned,
        **counts,
    }


def import_db(con: sqlite3.Connection, path: str, embed_fn=None) -> dict:
    from .db import vec_insert
    from .relations import backfill_legacy_relationships

    counts = {t: 0 for t in TABLES}
    imported_fact_ids: set[str] = set()
    pending_edges: list[tuple[str, dict]] = []
    source_links_pruned = 0
    edges_pruned = 0
    with open(path) as f:
        header = json.loads(f.readline())
        assert header.get("format") == FORMAT, f"not an ai-memory export: {path}"
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            tbl, row = obj["table"], obj["row"]
            if tbl not in TABLES:
                continue
            if tbl in ("fact_evidence", "fact_relations", "fact_assessments"):
                pending_edges.append((tbl, row))
                continue
            cols = ", ".join(row.keys())
            qs = ", ".join("?" for _ in row)
            con.execute(
                f"INSERT OR REPLACE INTO {tbl}({cols}) VALUES({qs})",
                tuple(row.values()),
            )
            if tbl == "episodes":
                con.execute(
                    "INSERT OR REPLACE INTO episodes_fts(id,text) VALUES(?,?)",
                    (row["id"], row["text"]),
                )
                if embed_fn:
                    vec_insert(con, "vec_episodes", row["id"], embed_fn(row["text"]))
            elif tbl == "facts":
                imported_fact_ids.add(row["id"])
                con.execute(
                    "INSERT OR REPLACE INTO facts_fts(id,entity,key,value) VALUES(?,?,?,?)",
                    (row["id"], row["entity"], row["key"], row["value"]),
                )
                if embed_fn:
                    vec_insert(
                        con,
                        "vec_facts",
                        row["id"],
                        embed_fn(f"{row['entity']} {row['key']} {row['value']}"),
                    )
            elif tbl == "procedures":
                if embed_fn:
                    vec_insert(
                        con,
                        "vec_procedures",
                        row["id"],
                        embed_fn(f"{row.get('trigger', '')} {row.get('steps', '')}"),
                    )
            counts[tbl] += 1
    episode_namespaces = {
        r["id"]: (r["ns"] or "default")
        for r in con.execute("SELECT id, ns FROM episodes").fetchall()
    }
    fact_namespaces = {
        r["id"]: (r["ns"] or "default")
        for r in con.execute("SELECT id, ns FROM facts").fetchall()
    }
    for tbl, edge in pending_edges:
        if tbl == "fact_assessments":
            fact_ns = fact_namespaces.get(edge.get("fact_id"))
            if edge.get("edge_kind") == "relation":
                other_ns = fact_namespaces.get(edge.get("other_id"))
            else:
                other_ns = episode_namespaces.get(edge.get("other_id"))
            edge_ns = edge.get("ns") or "default"
            valid = fact_ns is not None and fact_ns == other_ns and fact_ns == edge_ns
        elif tbl == "fact_evidence":
            fact_ns = fact_namespaces.get(edge.get("fact_id"))
            episode_ns = episode_namespaces.get(edge.get("episode_id"))
            edge_ns = edge.get("ns") or "default"
            valid = fact_ns is not None and fact_ns == episode_ns and fact_ns == edge_ns
        else:
            src_ns = fact_namespaces.get(edge.get("src_fact_id"))
            dst_ns = fact_namespaces.get(edge.get("dst_fact_id"))
            edge_ns = edge.get("ns") or "default"
            valid = src_ns is not None and src_ns == dst_ns and src_ns == edge_ns
        if not valid:
            edges_pruned += 1
            continue
        cols = ", ".join(edge.keys())
        qs = ", ".join("?" for _ in edge)
        con.execute(
            f"INSERT OR REPLACE INTO {tbl}({cols}) VALUES({qs})",
            tuple(edge.values()),
        )
        counts[tbl] += 1

    for fact_id in imported_fact_ids:
        row = con.execute(
            "SELECT ns, source_episodes FROM facts WHERE id=?", (fact_id,)
        ).fetchone()
        if row is None:
            continue
        updated, pruned = _filter_source_episodes(
            row["source_episodes"], row["ns"], episode_namespaces
        )
        if pruned:
            con.execute(
                "UPDATE facts SET source_episodes=? WHERE id=?", (updated, fact_id)
            )
            source_links_pruned += pruned
    # Older exports contain source_episodes / superseded_by but no typed-edge
    # tables. Keep imported rows compatible by deriving provenance and
    # supersession edges after all endpoints have been loaded.
    backfill_legacy_relationships(con)
    con.commit()
    return {
        "path": path,
        "source_links_pruned": source_links_pruned,
        "edges_pruned": edges_pruned,
        **counts,
    }


def backup_db(db_path: str, dest: str | None = None, keep: int | None = None) -> str:
    if dest is None:
        stamp = (
            time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1e6) % 1000000:06d}"
        )
        dest = f"{db_path}.{stamp}.bak"
    src = sqlite3.connect(db_path)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    if keep is not None:
        prune_backups(db_path, keep)
    return dest


def prune_backups(db_path: str, keep: int = 14) -> int:
    """Keep newest `keep` *.bak files beside db_path, delete the rest."""
    import glob

    cands = sorted(glob.glob(f"{db_path}.*.bak"), key=os.path.getmtime)
    doomed = cands[: max(0, len(cands) - keep)]
    for p in doomed:
        # A backup taken from a WAL source inherits WAL mode, so closing it can
        # leave -wal/-shm siblings behind. Drop them with the .bak or they
        # outlive every prune and litter the repo root.
        for path in (p, f"{p}-wal", f"{p}-shm"):
            try:
                os.remove(path)
            except OSError:
                pass
    return len(doomed)
