#!/usr/bin/env python3
"""Fill the active embedding model's index from another model's index.

Each embedding model has its own Qdrant collections (see
``monitor_data.db.embedding_index``), because vectors from different models
cannot be compared. After the active embedding model changes, its collections
start empty. This script reads the passages stored for another model, embeds
them with the active one and writes them to the active one's collections.

The source text is the ``text`` payload of each point. Memory points keep only
an id, so their text is read from MongoDB. Points with no text anywhere are
skipped; ``--dry-run`` shows how many there are. The source
collections are only read, so going back to the previous model needs no reindex.

USAGE
-----
    # Report what would happen — no writes:
    uv run python scripts/reindex_embeddings.py --dry-run

    # Fill every collection of the active model:
    uv run python scripts/reindex_embeddings.py --yes

    # Only specific collections:
    uv run python scripts/reindex_embeddings.py --yes --collections snippets,knowledge

    # When several other models have data, name the one to read:
    uv run python scripts/reindex_embeddings.py --yes --source ollama-nomic-embed-text
"""
from __future__ import annotations

import argparse
import asyncio
import sys

sys.path.insert(0, "packages/data-layer/src")


async def _scroll_all(client, collection: str, page: int = 256):
    """Yield every point in ``collection`` (payload only, no vectors)."""
    offset = None
    while True:
        points, offset = await client.scroll(
            collection_name=collection,
            limit=page,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for p in points:
            yield p
        if offset is None:
            break


async def _source_of(client, collection: str, active: str, source: str | None) -> str | None:
    """The other model's collection to read, or None if none has points."""
    from monitor_data.db.embedding_index import collection_variants

    others = [
        name
        for name in await collection_variants(collection, client)
        if name != active and (await client.count(name)).count
    ]
    if source:
        wanted = collection if source == "unsuffixed" else f"{collection}__{source}"
        return next((name for name in others if name == wanted), None)
    if len(others) > 1:
        raise SystemExit(
            f"[{collection}] several models have data: {', '.join(others)}. "
            "Name one with --source (the part after '__', or 'unsuffixed')."
        )
    return others[0] if others else None


def _memory_texts(memory_ids: list[str]) -> dict[str, str]:
    """Memory id -> text, from MongoDB, which holds the canonical text."""
    from monitor_data.db.mongodb import get_mongodb_client

    rows = get_mongodb_client().get_collection("character_memories").find({"memory_id": {"$in": memory_ids}})
    return {str(row["memory_id"]): row.get("text") or "" for row in rows}


async def _reindex_one(
    service, qdrant, collection: str, *, source: str | None, dry_run: bool, batch_size: int
) -> dict:
    from qdrant_client.models import PointStruct

    client = qdrant.get_client()
    active = await client.physical_name(collection)
    origin = await _source_of(client, collection, active, source)
    if origin is None:
        print(f"  [{collection}] no other model's data to read — skipping")
        return {"collection": collection, "total": 0, "reindexed": 0, "no_text": 0}

    points = [point async for point in _scroll_all(client, origin)]
    stored = _memory_texts([str(p.id) for p in points]) if collection == "memories" else {}
    docs = []
    for point in points:
        payload = dict(point.payload or {})
        text = str(payload.get("text") or stored.get(str(point.id)) or "").strip()
        if text:
            docs.append((point.id, text, payload))
    no_text = len(points) - len(docs)

    print(f"  [{collection}] {origin} -> {active}: {len(docs)} to embed, {no_text} without text (skipped)")
    result = {"collection": collection, "total": len(docs) + no_text, "reindexed": 0, "no_text": no_text}
    if dry_run:
        return result

    await qdrant.ensure_collection(collection)
    for start in range(0, len(docs), batch_size):
        batch = docs[start : start + batch_size]
        vectors = await service.embed_docs([text for _, text, _ in batch])
        await client.upsert(
            collection_name=collection,
            points=[
                PointStruct(id=point_id, vector=vector, payload=payload)
                for (point_id, _, payload), vector in zip(batch, vectors, strict=True)
            ],
        )
        result["reindexed"] += len(batch)
        print(f"    [{collection}] {result['reindexed']}/{len(docs)}")
    return result


async def _run(collections: list[str], *, source: str | None, dry_run: bool, batch_size: int) -> int:
    from monitor_data.db.qdrant import COLLECTION_CONFIGS, QdrantClient
    from monitor_data.retrieval import default_retrieval_service

    targets = collections or list(COLLECTION_CONFIGS.keys())
    unknown = [c for c in targets if c not in COLLECTION_CONFIGS]
    if unknown:
        print(f"ERROR: unknown collection(s): {', '.join(unknown)}", file=sys.stderr)
        print(f"Valid collections: {', '.join(COLLECTION_CONFIGS)}", file=sys.stderr)
        return 2

    service = default_retrieval_service()
    print(f"Active embedding model: {await service.model()} ({await service.dimension()} dimensions)")
    print(f"Mode: {'dry run (no writes)' if dry_run else 'write'}\n")

    qdrant = QdrantClient()
    results = [
        await _reindex_one(service, qdrant, c, source=source, dry_run=dry_run, batch_size=batch_size)
        for c in targets
    ]

    print("\nSummary")
    for r in results:
        print(f"  {r['collection']}: {r['total']} points read, {r['reindexed']} embedded, {r['no_text']} without text")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--collections",
        default="",
        help="Comma-separated collection names (default: all known collections).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report only; make no writes.")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Required to write. Without it (and without --dry-run), refuses to run.",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="Model to read from: the part of the collection name after '__', or 'unsuffixed'.",
    )
    parser.add_argument("--batch-size", type=int, default=128, help="Docs per embed/upsert batch.")
    args = parser.parse_args()

    if not args.dry_run and not args.yes:
        print(
            "Refusing to run: this calls the embedding model for every stored passage. "
            "Pass --dry-run to preview, or --yes to write.",
            file=sys.stderr,
        )
        return 1

    collections = [c.strip() for c in args.collections.split(",") if c.strip()]
    return asyncio.run(_run(collections, source=args.source, dry_run=args.dry_run, batch_size=args.batch_size))


if __name__ == "__main__":
    raise SystemExit(main())
