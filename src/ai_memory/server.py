"""MCP server: stdio (local) or streamable HTTP (LAN) with Bearer token auth."""

from __future__ import annotations
import argparse
import json
import os
import secrets

from .sdk import Memory

DB = os.environ.get("AI_MEMORY_DB", "memory.db")
EMBED = os.environ.get("AI_MEMORY_EMBED", "hash")
mem = Memory(db_path=DB, embed_provider=EMBED)

try:
    from fastmcp import FastMCP

    mcp = FastMCP("ai-memory")

    @mcp.tool()
    def memory_store(
        text: str,
        kind: str = "episode",
        entity: str = "user",
        key: str = "note",
        importance: float | None = None,
        namespace: str | None = None,
        session_id: str | None = None,
    ) -> str:
        """Store an episode, fact, or procedure. Prefix text with 'proc: trigger -> steps' to force procedure capture. Returns id."""
        return mem.store(
            text,
            kind=kind,
            entity=entity,
            key=key,
            importance=importance,
            namespace=namespace,
            session_id=session_id,
        )

    @mcp.tool()
    def memory_recall(
        query: str,
        k: int = 5,
        namespace: str | None = None,
        since: float | None = None,
        until: float | None = None,
        min_vec_sim: float | None = None,
        min_lex: float | None = None,
        min_combined: float | None = None,
    ) -> list[dict]:
        """Hybrid recall (sqlite-vec cosine + FTS + importance + recency + frequency). since/until are epoch bounds on row time. Optional relevance gate: vec_sim >= min_vec_sim OR lex >= min_lex, AND 0.6*vec_sim+0.4*lex >= min_combined when set; gated recall excludes auto-captured prompt episodes (ambient consumers; explicit recall omit)."""
        return mem.recall(
            query,
            k,
            namespace=namespace,
            since=since,
            until=until,
            min_vec_sim=min_vec_sim,
            min_lex=min_lex,
            min_combined=min_combined,
        )

    @mcp.tool()
    def memory_recent(limit: int = 5, namespace: str | None = None) -> list[dict]:
        """Last N working-memory notes for the namespace (session context)."""
        return mem.recent(limit, namespace=namespace)

    @mcp.tool()
    def memory_forget(ref_id: str | None = None, query: str | None = None) -> int:
        """Soft-delete into trash (30d restore grace). Returns rows moved."""
        return mem.forget(ref_id, query)

    @mcp.tool()
    def memory_restore(ref_id: str | None = None, query: str | None = None) -> int:
        """Restore trashed rows by id or text query. Returns rows restored."""
        return mem.restore(ref_id, query)

    @mcp.tool()
    def memory_consolidate(
        limit: int = 50,
        vacuum: bool = False,
        llm: str | None = None,
        reprocess: bool = False,
    ) -> dict:
        """Distill episodes into facts/procedures. reprocess=true backfills after rule changes. llm=ollama|openai enables the LLM hook."""
        return mem.consolidate(limit, vacuum=vacuum, llm=llm, reprocess=reprocess)

    @mcp.tool()
    def memory_vacuum(older_than_days: int = 90) -> int:
        """Delete old low-importance trivia. Returns rows removed."""
        return mem.vacuum(older_than_days)

    @mcp.tool()
    def memory_export(path: str) -> dict:
        """Dump memory to JSONL (vectors recomputed on import)."""
        return mem.export(path)

    @mcp.tool()
    def memory_import(path: str) -> dict:
        """Load a JSONL export."""
        return mem.import_(path)

    @mcp.tool()
    def memory_stats() -> dict:
        return mem.stats()

    @mcp.tool()
    def memory_temporal(hours: int = 24) -> dict:
        """Temporal context: now + today summary + sliding-window activity."""
        return mem.temporal(hours)

    @mcp.tool()
    def memory_maintenance() -> dict:
        """Integrity check, orphan cleanup, FTS optimize, VACUUM. Returns space stats."""
        return mem.maintenance()

    @mcp.tool()
    def memory_backfill_vecs() -> dict:
        """Recompute vectors for rows missing from vec tables. Returns counts."""
        return mem.backfill_vecs()

    @mcp.tool()
    def memory_reembed_long_vecs() -> dict:
        """Recompute truncated vectors for long rows. Returns per-table counts."""
        return mem.reembed_long_vecs()

    @mcp.tool()
    def memory_doctor_facts(
        namespace: str | None = None, sim_threshold: float = 0.85
    ) -> dict:
        """Read-only fact audit: cross-key conflicts, same-key dupes, dead index slots, missing vec rows."""
        return mem.doctor_facts(namespace=namespace, sim_threshold=sim_threshold)

    @mcp.tool()
    def memory_doctor_evidence(namespace: str | None = None) -> dict:
        """Audit source provenance and typed edge endpoints; source isn't a support verdict."""
        return mem.doctor_evidence(namespace=namespace)

    @mcp.tool()
    def memory_explain_fact(
        ref_id: str, limit: int = 5, namespace: str | None = None
    ) -> dict | None:
        """Explain a fact with bounded linked episodes and neighboring fact versions."""
        return mem.explain_fact(ref_id, limit=limit, namespace=namespace)

    @mcp.tool()
    def memory_supersede(old_ref_id: str, new_ref_id: str) -> dict:
        """Mark old active fact superseded by new active fact (drops old index slots). Returns verdict."""
        return mem.supersede_fact(old_ref_id, new_ref_id)

    @mcp.tool()
    def memory_assess(
        edge_kind: str,
        fact_id: str,
        other_id: str,
        relation: str,
        evaluator: str,
        verdict: str | None = None,
        confidence: float | None = None,
        weight: float | None = None,
        context: str = "",
    ) -> bool:
        """Record one evaluator's assessment of a typed link: confidence (classification) separate from weight (evidential). Competing evaluators coexist. Returns False if an endpoint is missing or cross-namespace."""
        return mem.assess(
            edge_kind,
            fact_id,
            other_id,
            relation,
            evaluator,
            verdict=verdict,
            confidence=confidence,
            weight=weight,
            context=context,
        )

    @mcp.tool()
    def memory_list_assessments(
        fact_id: str | None = None,
        other_id: str | None = None,
        relation: str | None = None,
        edge_kind: str | None = None,
        namespace: str | None = None,
        limit: int = 25,
    ) -> list[dict]:
        """List link assessments (newest first), optionally scoped to one fact."""
        return mem.list_assessments(
            fact_id=fact_id,
            other_id=other_id,
            relation=relation,
            edge_kind=edge_kind,
            namespace=namespace,
            limit=limit,
        )

except Exception:  # fastmcp not installed: SDK still works
    mcp = None


class BearerAuthMiddleware:
    """Pure-ASGI Bearer check. Rejects without valid Authorization header."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        got = headers.get(b"authorization", b"").decode("latin1")
        if secrets.compare_digest(got, f"Bearer {self.token}"):
            return await self.app(scope, receive, send)
        body = json.dumps({"error": "unauthorized"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def main(argv: list[str] | None = None):
    if mcp is None:
        raise SystemExit(
            "fastmcp not installed. Run: uv sync  (core SDK works without it)"
        )
    ap = argparse.ArgumentParser(description="AI memory MCP server")
    ap.add_argument(
        "--transport",
        default=os.environ.get("AI_MEMORY_TRANSPORT", "stdio"),
        choices=["stdio", "http"],
    )
    ap.add_argument("--host", default=os.environ.get("AI_MEMORY_HOST", "127.0.0.1"))
    ap.add_argument(
        "--port", type=int, default=int(os.environ.get("AI_MEMORY_PORT", "8000"))
    )
    ap.add_argument("--path", default=os.environ.get("AI_MEMORY_PATH", "/mcp"))
    ap.add_argument("--token", default=os.environ.get("AI_MEMORY_TOKEN"))
    ap.add_argument(
        "--no-auth",
        action="store_true",
        help="allow unauthenticated HTTP (loopback only)",
    )
    args = ap.parse_args(argv)

    if args.transport == "stdio":
        mcp.run()
        return

    middleware = []
    if args.token:
        from starlette.middleware import Middleware

        middleware = [Middleware(BearerAuthMiddleware, token=args.token)]
    elif not args.no_auth and not _is_loopback(args.host):
        raise SystemExit(
            "refusing to serve LAN without a token: set --token or AI_MEMORY_TOKEN"
        )
    mcp.run(
        transport="http",
        host=args.host,
        port=args.port,
        path=args.path,
        middleware=middleware or None,
        show_banner=False,
    )


def serve_main(argv: list[str] | None = None):
    """`ai-memory-serve`: HTTP by default, safe loopback default."""
    os.environ.setdefault("AI_MEMORY_TRANSPORT", "http")
    main(argv)


if __name__ == "__main__":
    main()
