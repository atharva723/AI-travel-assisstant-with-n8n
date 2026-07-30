"""
backend/rag/ingest.py
──────────────────────
Knowledge base ingestion pipeline.

Chunking strategy:
  1. Parse YAML frontmatter from each city .md file → extract rich metadata
  2. Split document by H2 sections (semantic boundaries — sections are coherent topics)
  3. Recursive character splitter within each section (500 tokens, 50 overlap)
  4. Inject section title + city metadata as context prefix in every chunk
     (this is crucial for short-query retrieval — every chunk is self-contained)
  5. Embed with nomic-embed-text via Ollama (local, high quality)
  6. Build FAISS index with L2-normalised vectors for cosine similarity
  7. Persist: FAISS index + metadata JSON

Run:
    python -m backend.rag.ingest
    python -m backend.rag.ingest --rebuild   (force full rebuild)
    python -m backend.rag.ingest --validate  (check index health)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


# ── Paths ─────────────────────────────────────────────────────────────────────

ROOT = Path(__file__).parent.parent.parent
KB_DIR = ROOT / "data" / "knowledge_base"
VS_DIR = ROOT / "vector_store"
VS_DIR.mkdir(parents=True, exist_ok=True)

FAISS_INDEX_PATH = VS_DIR / "travel.index"
METADATA_PATH    = VS_DIR / "metadata.json"
CHECKSUM_PATH    = VS_DIR / "checksums.json"


# ── Frontmatter parser ────────────────────────────────────────────────────────

def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """
    Extract YAML frontmatter block and return (metadata_dict, body_text).
    Returns ({}, text) if no frontmatter found.
    """
    pattern = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
    match = pattern.match(text)
    if not match:
        return {}, text

    raw_yaml = match.group(1)
    body = text[match.end():]

    # Manual YAML parse to avoid adding PyYAML dependency if not needed
    # (pydantic-settings already requires it via python-dotenv)
    try:
        import yaml
        metadata = yaml.safe_load(raw_yaml) or {}
    except Exception:
        metadata = {}

    return metadata, body


# ── Section splitter ──────────────────────────────────────────────────────────

def _split_by_sections(body: str) -> list[tuple[str, str]]:
    """
    Split markdown body into (section_title, section_content) pairs on H2 headers.
    Returns [("Overview", "..."), ("Neighbourhoods", "..."), ...]
    """
    lines = body.split("\n")
    sections: list[tuple[str, str]] = []
    current_title = "Introduction"
    current_lines: list[str] = []

    for line in lines:
        if line.startswith("## "):
            if current_lines:
                sections.append((current_title, "\n".join(current_lines).strip()))
            current_title = line.lstrip("# ").strip()
            current_lines = []
        else:
            current_lines.append(line)

    if current_lines:
        sections.append((current_title, "\n".join(current_lines).strip()))

    return [(t, c) for t, c in sections if c.strip()]


# ── Chunk splitter (recursive) ────────────────────────────────────────────────

def _recursive_split(text: str, chunk_size: int = 500, overlap: int = 50) -> list[str]:
    """
    Recursively split text on paragraph boundaries, then sentences, then words.
    Produces chunks of approximately chunk_size characters with overlap.
    """
    separators = ["\n\n", "\n", ". ", "? ", "! ", ", ", " "]

    def _split(text: str, seps: list[str]) -> list[str]:
        if len(text) <= chunk_size:
            return [text] if text.strip() else []
        if not seps:
            # Hard split by character count
            return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size - overlap)]

        sep = seps[0]
        parts = text.split(sep)
        chunks: list[str] = []
        buffer = ""

        for part in parts:
            candidate = (buffer + sep + part).strip() if buffer else part.strip()
            if len(candidate) <= chunk_size:
                buffer = candidate
            else:
                if buffer:
                    chunks.append(buffer)
                if len(part) > chunk_size:
                    chunks.extend(_split(part, seps[1:]))
                    buffer = ""
                else:
                    buffer = part.strip()

        if buffer:
            chunks.append(buffer)

        # Add overlap between consecutive chunks
        result: list[str] = []
        for i, chunk in enumerate(chunks):
            if i > 0 and overlap > 0:
                prev_words = chunks[i - 1].split()[-overlap // 5 :]  # last N words as overlap
                overlap_text = " ".join(prev_words)
                chunk = overlap_text + " " + chunk
            result.append(chunk.strip())

        return [c for c in result if c.strip()]

    return _split(text, separators)


# ── Context-injected chunks ───────────────────────────────────────────────────

def _build_chunks(
    metadata: dict[str, Any],
    sections: list[tuple[str, str]],
    chunk_size: int,
    overlap: int,
) -> list[dict[str, Any]]:
    """
    For each section → split → inject context prefix.

    Context prefix format:
        "City: Tokyo | Country: Japan | Section: Food & Dining | Tags: food, ramen, sushi\n\n"

    This prefix ensures that even a very short chunk about "Ichiran" is
    retrievable when the user asks "best ramen in Japan" — the city and
    country context is embedded alongside the content.
    """
    city    = metadata.get("city", "Unknown")
    country = metadata.get("country", "Unknown")
    tags    = ", ".join(metadata.get("tags", []))
    months  = ", ".join(str(m) for m in metadata.get("best_months", []))
    currency = metadata.get("currency", "")

    chunks: list[dict[str, Any]] = []

    for section_title, section_body in sections:
        raw_chunks = _recursive_split(section_body, chunk_size, overlap)
        for i, raw in enumerate(raw_chunks):
            # Context-rich prefix — embedded into the chunk text itself
            prefix = (
                f"City: {city} | Country: {country} | Region: {metadata.get('region', '')} "
                f"| Section: {section_title} | Tags: {tags}"
                f"{' | Best months: ' + months if months else ''}"
                f"{' | Currency: ' + currency if currency else ''}\n\n"
            )
            full_text = prefix + raw

            chunks.append(
                {
                    "text": full_text,
                    "raw_text": raw,           # stored but not embedded — for BM25
                    "city": city.lower(),
                    "country": country.lower(),
                    "region": metadata.get("region", "").lower(),
                    "section": section_title,
                    "tags": metadata.get("tags", []),
                    "best_months": metadata.get("best_months", []),
                    "budget_per_day_usd": metadata.get("budget_per_day_usd", {}),
                    "currency": currency,
                    "chunk_index": i,
                    "source_file": f"{city.lower()}.md",
                }
            )

    return chunks


# ── Embedding via Ollama ──────────────────────────────────────────────────────

def _embed_texts(texts: list[str], model: str, base_url: str, batch_size: int = 32) -> np.ndarray:
    """
    Embed a list of texts using Ollama's embedding endpoint.
    Returns an (N, D) float32 numpy array of L2-normalised vectors.
    """
    import httpx

    all_embeddings: list[list[float]] = []
    total = len(texts)

    for i in range(0, total, batch_size):
        batch = texts[i : i + batch_size]
        logger.info("embedding_batch", batch=f"{i}–{min(i+batch_size, total)}/{total}")

        for text in batch:
            for attempt in range(3):
                try:
                    resp = httpx.post(
                        f"{base_url}/api/embed",
                        json={"model": model, "input": text},
                        timeout=60.0,
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    # Ollama returns embeddings list under "embeddings" key
                    emb = data.get("embeddings", [data.get("embedding", [])])[0]
                    all_embeddings.append(emb)
                    break
                except Exception as exc:
                    if attempt == 2:
                        logger.error("embed_failed", text_preview=text[:60], error=str(exc))
                        raise
                    time.sleep(1.5 ** attempt)

    arr = np.array(all_embeddings, dtype=np.float32)

    # L2 normalise → dot product = cosine similarity
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms = np.maximum(norms, 1e-10)
    return (arr / norms).astype(np.float32)


# ── FAISS index builder ───────────────────────────────────────────────────────

def _build_faiss_index(embeddings: np.ndarray) -> "faiss.IndexFlatIP":
    """Build an inner-product (cosine with L2-normed vecs) FAISS index."""
    import faiss

    dim = embeddings.shape[1]
    # IndexFlatIP: exact search, inner product (= cosine when vectors are normalised)
    # For >100k chunks, switch to IndexIVFFlat for speed.
    index = faiss.IndexFlatIP(dim)
    index.add(embeddings)
    logger.info("faiss_index_built", num_vectors=index.ntotal, dim=dim)
    return index


# ── BM25 index builder ────────────────────────────────────────────────────────
# (removed) Sparse BM25 retrieval was dropped in favour of plain FAISS cosine.


# ── Checksum helpers ──────────────────────────────────────────────────────────

def _file_checksums(kb_dir: Path) -> dict[str, str]:
    result = {}
    for f in sorted(kb_dir.glob("*.md")):
        result[f.name] = hashlib.md5(f.read_bytes()).hexdigest()
    return result


def _index_is_fresh(kb_dir: Path) -> bool:
    if not all(p.exists() for p in [FAISS_INDEX_PATH, METADATA_PATH, CHECKSUM_PATH]):
        return False
    try:
        saved = json.loads(CHECKSUM_PATH.read_text())
        current = _file_checksums(kb_dir)
        return saved == current
    except Exception:
        return False


# ── Validation ────────────────────────────────────────────────────────────────

def validate_index() -> None:
    """Smoke-test the persisted index."""
    import faiss

    index = faiss.read_index(str(FAISS_INDEX_PATH))
    metadata = json.loads(METADATA_PATH.read_text())

    assert index.ntotal == len(metadata), "FAISS vector count ≠ metadata count"
    logger.info(
        "index_valid",
        vectors=index.ntotal,
        cities=list({m["city"] for m in metadata}),
        sections=list({m["section"] for m in metadata}),
    )
    print(f"\n✅ Index is healthy — {index.ntotal} chunks across {len({m['city'] for m in metadata})} cities\n")


# ── Main ingestion entry point ────────────────────────────────────────────────

def run_ingestion(
    kb_dir: Path | None = None,
    chunk_size: int = 500,
    overlap: int = 50,
    rebuild: bool = False,
    ollama_url: str | None = None,
    embed_model: str | None = None,
) -> None:
    from backend.config import get_settings
    settings = get_settings()

    kb_dir = kb_dir or KB_DIR
    ollama_url = ollama_url or settings.ollama_base_url
    embed_model = embed_model or settings.ollama_embed_model

    if not rebuild and _index_is_fresh(kb_dir):
        logger.info("index_up_to_date", path=str(VS_DIR))
        print("✅ Index is up to date — no rebuild needed. Use --rebuild to force.")
        return

    md_files = sorted(kb_dir.glob("*.md"))
    if not md_files:
        raise FileNotFoundError(f"No .md files found in {kb_dir}")

    logger.info("ingestion_start", files=[f.name for f in md_files])

    all_chunks: list[dict[str, Any]] = []

    for md_file in md_files:
        logger.info("processing_file", file=md_file.name)
        text = md_file.read_text(encoding="utf-8")
        metadata, body = _parse_frontmatter(text)

        if not metadata:
            logger.warning("no_frontmatter", file=md_file.name)
            metadata = {"city": md_file.stem.replace("_", " ").title()}

        sections = _split_by_sections(body)
        chunks = _build_chunks(metadata, sections, chunk_size, overlap)
        logger.info("file_chunked", file=md_file.name, sections=len(sections), chunks=len(chunks))
        all_chunks.extend(chunks)

    logger.info("total_chunks", count=len(all_chunks))

    # Embed the context-prefixed texts
    texts_to_embed = [c["text"] for c in all_chunks]
    logger.info("starting_embedding", model=embed_model, count=len(texts_to_embed))
    t0 = time.time()
    embeddings = _embed_texts(texts_to_embed, model=embed_model, base_url=ollama_url)
    embed_time = round(time.time() - t0, 1)
    logger.info("embedding_complete", time_s=embed_time, shape=list(embeddings.shape))

    # Build and save FAISS
    faiss_index = _build_faiss_index(embeddings)
    import faiss
    faiss.write_index(faiss_index, str(FAISS_INDEX_PATH))
    logger.info("faiss_saved", path=str(FAISS_INDEX_PATH))

    # Save metadata (strip raw_text from persisted metadata — it's large)
    metadata_clean = []
    for i, c in enumerate(all_chunks):
        m = {k: v for k, v in c.items() if k != "raw_text"}
        m["chunk_id"] = i
        metadata_clean.append(m)

    METADATA_PATH.write_text(json.dumps(metadata_clean, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("metadata_saved", path=str(METADATA_PATH), count=len(metadata_clean))

    # Save checksums
    checksums = _file_checksums(kb_dir)
    CHECKSUM_PATH.write_text(json.dumps(checksums, indent=2), encoding="utf-8")

    print(
        f"\n✅ Ingestion complete\n"
        f"   Files:   {len(md_files)}\n"
        f"   Chunks:  {len(all_chunks)}\n"
        f"   Dim:     {embeddings.shape[1]}\n"
        f"   Time:    {embed_time}s\n"
        f"   Saved to: {VS_DIR}\n"
    )


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build the RAG index for AI Travel Planner")
    parser.add_argument("--rebuild",  action="store_true", help="Force full rebuild")
    parser.add_argument("--validate", action="store_true", help="Validate existing index")
    parser.add_argument("--chunk-size", type=int, default=500)
    parser.add_argument("--overlap",    type=int, default=50)
    args = parser.parse_args()

    from backend.config import configure_logging, get_settings
    settings = get_settings()
    configure_logging(settings)

    if args.validate:
        validate_index()
        sys.exit(0)

    run_ingestion(
        chunk_size=args.chunk_size,
        overlap=args.overlap,
        rebuild=args.rebuild,
    )