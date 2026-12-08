"""Background worker: `ai-memory-consolidate [--loop]`. The 'sleep' cycle."""

from __future__ import annotations
import argparse
import os
import time

from .config import Config
from .db import connect
from . import consolidator as C


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AI memory consolidation worker")
    ap.add_argument("--db", default=os.environ.get("AI_MEMORY_DB", Config().db_path))
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument(
        "--interval",
        type=float,
        default=300,
        help="seconds between runs in --loop mode",
    )
    ap.add_argument("--loop", action="store_true", help="run forever until Ctrl-C")
    ap.add_argument("--vacuum", action="store_true", help="vacuum old trivia each run")
    ap.add_argument(
        "--reprocess",
        action="store_true",
        help="re-extract already-processed episodes (backfill after rule changes)",
    )
    ap.add_argument(
        "--llm",
        default=os.environ.get("AI_MEMORY_LLM", "off"),
        help="LLM hook: off|ollama|openai (rules-only when off)",
    )
    ap.add_argument(
        "--embed",
        default=os.environ.get("AI_MEMORY_EMBED", Config().embed_provider),
        help="embedder: hash|st|ollama (must match server or vec space mixes)",
    )
    args = ap.parse_args(argv)

    from .embeddings import get_embedder, DIM_DEFAULT

    # Lazy: the ST model costs ~1s to load and the cron fires 48x/day. Build it
    # only on cycles that actually have rows to embed (a --loop run reuses it).
    _state: dict = {"loaded": False, "embedder": None, "vec": None, "dim": DIM_DEFAULT}

    def _load_embedder():
        if _state["loaded"]:
            return _state["embedder"]
        _state["loaded"] = True
        try:
            _embedder = get_embedder(args.embed, DIM_DEFAULT)
            _state["dim"] = getattr(_embedder, "dim", DIM_DEFAULT)
        except Exception:
            _embedder = None
        _state["embedder"] = _embedder
        return _embedder

    def _vec(text: str):
        embedder = _state["embedder"]
        try:
            if embedder is None:
                return None
            v = embedder.embed(text)
            if v is not None and len(v) == _state["dim"]:
                return v
            return None
        except Exception:
            return None

    def _has_work(con) -> bool:
        from .vecfill import has_pending_vectors

        if args.reprocess or args.vacuum:
            return True
        if con.execute("SELECT 1 FROM episodes WHERE processed=0 LIMIT 1").fetchone():
            return True
        return has_pending_vectors(con)

    def run() -> dict:
        con = connect(args.db)
        try:
            active = _has_work(con)
            if active:
                _load_embedder()
            res = C.run_once(
                con,
                limit=args.limit,
                vacuum=args.vacuum,
                llm=args.llm,
                reprocess=args.reprocess,
                embed_fn=_vec if active else None,
            )
            # Writers that cannot embed (plugin CLI path uses AI_MEMORY_EMBED=off
            # for speed) leave text-only rows behind. The sleep cycle is the
            # natural place to give them real vectors, so recall sees them.
            if active and _state["embedder"] is not None:
                from .vecfill import backfill_vecs

                filled = backfill_vecs(con, _vec)
                if any(
                    v.get("filled") for k, v in filled.items() if k != "facts_evicted"
                ):
                    res["backfilled"] = filled
        finally:
            con.close()
        print(f"[consolidate] {res}", flush=True)
        return res

    run()
    if args.loop:
        while True:
            time.sleep(args.interval)
            run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
