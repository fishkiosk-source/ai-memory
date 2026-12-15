"""Doctor-flag cleanup for memory.db (rehearsed 2026-12-15, then applied to prod).

Usage:
  .venv/bin/python scripts/doctor-cleanup.py /tmp/opencode/copy.db   # rehearsal (hash)
  CLEANUP_MERGE=1 CLEANUP_EMBED=st .venv/bin/python scripts/doctor-cleanup.py <prod-db-path>

Always back up the DB first (sqlite backup API) when targeting prod.
Env: CLEANUP_EMBED=hash|st (default hash), CLEANUP_MERGE=1 merges
key-prefix collisions (legacy prefixed row's value wins).

Actions (active facts only):
- strip redundant entity.key prefix from values (clean_fact_value)
- strip entity prefix from keys (normalize_fact_key), collision-checked
- split values >800 chars at sentence boundaries: head (<=700) stays the
  fact value, tail becomes a detail episode linked via source_episodes
  single-sentence >800 facts are left alone (reported)
Writes go through store.store_fact/store_episode so FTS/vec/supersede
relations stay consistent. Provenance (source_episodes), confidence and
importance are preserved.
"""
import json
import os
import re
import sqlite3
import sys

sys.path.insert(0, "/home/llm/ai-memory/src")
from ai_memory.sdk import Memory  # noqa: E402
from ai_memory import store as S  # noqa: E402

SRC = "/home/llm/ai-memory/memory.db"
DST = sys.argv[1] if len(sys.argv) > 1 else "/tmp/opencode/cleanup-rehearsal.db"
EMBED = os.environ.get("CLEANUP_EMBED", "hash")
MERGE_COLLISIONS = os.environ.get("CLEANUP_MERGE", "0") == "1"

if os.path.abspath(DST) == SRC:
    print("target = PROD (backup must already exist)")
else:
    # --- make a consistent copy (backup API handles WAL) ---
    src = sqlite3.connect(f"file:{SRC}?mode=ro", uri=True)
    dst = sqlite3.connect(DST)
    src.backup(dst)
    dst.close()
    src.close()
    print(f"copy made: {DST}")

mem = Memory(db_path=DST, embed_provider=EMBED)
con = mem.con
rows = con.execute(
    "SELECT id,entity,key,value,confidence,importance,source_episodes,ns FROM facts "
    "WHERE status='active'"
).fetchall()
print(f"active facts: {len(rows)}")

report = {
    "value_cleaned": 0,
    "key_cleaned": 0,
    "split_long": 0,
    "skipped_long_single_sentence": [],
    "skipped_key_collision": [],
    "unchanged": 0,
    "actions": [],
}
SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")


def split_long(value):
    """(head, tail) with head <=700 chars at a sentence boundary, else None."""
    sents = SENT.split(value)
    if len(sents) < 2:
        return None
    head = sents[0]
    used = 1
    for s in sents[1:]:
        if len(head) + 1 + len(s) > 700:
            break
        head = head + " " + s
        used += 1
    if used < 2 or used >= len(sents):
        return None
    return head, " ".join(sents[used:])


for r in rows:
    fid, entity, key, value = r["id"], r["entity"], r["key"], r["value"]
    # Snapshot may be stale if an earlier merge superseded this row.
    cur = con.execute("SELECT status FROM facts WHERE id=?", (fid,)).fetchone()
    if cur is None or cur[0] != "active":
        continue
    conf, imp = r["confidence"], r["importance"]
    old_src = json.loads(r["source_episodes"] or "[]")
    ns = r["ns"] or "default"
    nkey = S.normalize_fact_key(entity, key)
    nval = S.clean_fact_value(entity, key, value)
    final_value, detail_ep = nval, None

    if len(nval) > 800:
        sp = split_long(nval)
        if sp is None:
            report["skipped_long_single_sentence"].append(f"{entity}.{nkey} ({len(nval)}c)")
        else:
            head, tail = sp
            detail_text = f"[{entity}.{nkey} detail] {tail}"
            detail_ep = S.store_episode(
                con, detail_text, actor="user", harness="cleanup",
                vec=mem._vec(detail_text), namespace=ns,
            )
            final_value = head
            report["split_long"] += 1

    new_src = old_src + ([detail_ep] if detail_ep else [])
    changed = (nval != value) or (final_value != nval)

    if nkey != key:
        hit = con.execute(
            "SELECT id,value,confidence,importance,source_episodes FROM facts "
            "WHERE entity=? AND key=? AND ns=? AND status='active'",
            (entity, nkey, ns),
        ).fetchone()
        if hit is not None:
            if hit["value"] == final_value:
                S._supersede_row(con, fid, hit["id"])
                report["key_cleaned"] += 1
                report["actions"].append(f"key-merge {entity}.{key} -> {entity}.{nkey} (into {hit['id']})")
            elif MERGE_COLLISIONS:
                # Owner-approved merge: legacy prefixed row's cleaned value
                # wins under the clean key; both old rows superseded by it.
                hit_src = json.loads(hit["source_episodes"] or "[]")
                merged_src = sorted(set(new_src) | set(hit_src))
                new_id = S.store_fact(
                    con, entity, nkey, final_value,
                    confidence=max(conf, hit["confidence"]),
                    importance=max(imp or 0, hit["importance"] or 0),
                    source_episodes=merged_src,
                    vec=mem._vec(f"{entity} {nkey} {final_value}"), namespace=ns,
                )
                # store_fact superseded hit (same key+ns lookup); now retire legacy row.
                S._supersede_row(con, fid, new_id)
                report["merged_collisions"] = report.get("merged_collisions", 0) + 1
                report["actions"].append(
                    f"collision-merge {entity}.{key} + {entity}.{nkey}({hit['id']}) -> {new_id}"
                )
            else:
                report["skipped_key_collision"].append(
                    f"{entity}.{key} -> {nkey} collides with {hit['id']} (different value)"
                )
            continue
        new_id = S.store_fact(
            con, entity, nkey, final_value, confidence=conf, importance=imp,
            source_episodes=new_src, vec=mem._vec(f"{entity} {nkey} {final_value}"), namespace=ns,
        )
        S._supersede_row(con, fid, new_id)
        report["key_cleaned"] += 1
        report["actions"].append(f"key-clean {entity}.{key} -> {entity}.{nkey} ({fid} -> {new_id})")
    elif changed:
        new_id = S.store_fact(
            con, entity, key, final_value, confidence=conf, importance=imp,
            source_episodes=new_src, vec=mem._vec(f"{entity} {key} {final_value}"), namespace=ns,
        )
        kind = "split" if detail_ep else "value-clean"
        if not detail_ep:
            report["value_cleaned"] += 1
        report["actions"].append(f"{kind} {entity}.{key} ({fid} -> {new_id}, {len(value)}c -> {len(final_value)}c)")
    else:
        if detail_ep:
            # split produced a detail episode but value unchanged shouldn't happen; guard
            raise AssertionError(f"detail episode without value change for {fid}")
        report["unchanged"] += 1

print(json.dumps({k: v for k, v in report.items() if k != "actions"}, indent=2))
print(f"actions: {len(report['actions'])}")
for a in report["actions"]:
    print(" ", a)
with open("/tmp/opencode/cleanup-rehearsal-report.json", "w") as f:
    json.dump(report, f, indent=2)
print("report: /tmp/opencode/cleanup-rehearsal-report.json")
