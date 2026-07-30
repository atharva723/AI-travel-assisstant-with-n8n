"""
backend/rag/retriever.py
─────────────────────────
Plain FAISS top-k retriever.

Pipeline (one step): embed query with nomic-embed-text → cosine search over a
FAISS IndexFlatIP → optional city filter → return top-k chunks.

This replaced a 5-stage hybrid pipeline (FAISS + BM25 + RRF + cross-encoder +
optional HyDE/query-expansion). For a knowledge base of ~10 city guides that
machinery added heavy dependencies (sentence-transformers, rank_bm25), slow cold
starts, and many failure points without a meaningful quality gain. The public
interface (`get_retriever`, `TravelRetriever.ensure_index`,
`TravelRetriever.retrieve`, `RetrievedChunk`, `RetrievalResult`) is unchanged, so
every caller keeps working.
"""

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np
import structlog

logger = structlog.get_logger(__name__)

ROOT   = Path(__file__).parent.parent.parent
VS_DIR = ROOT / "vector_store"

KNOWN_CITIES = {
    "tokyo", "paris", "london", "new york", "new york city", "nyc",
    "rome", "barcelona", "dubai", "singapore", "sydney", "bangkok",
}

CITY_ALIASES = {
    "nyc":           "new york",
    "new york city": "new york",
    "big apple":     "new york",
    "city of light": "paris",
    "eternal city":  "rome",
    "lion city":     "singapore",
}


# ---------------------------------------------------------------------------
# Data classes  (fields kept stable for callers)
# ---------------------------------------------------------------------------

@dataclass
class RetrievedChunk:
    chunk_id: int
    text: str
    city: str
    country: str
    section: str
    tags: list
    score: float
    rerank_score: float = 0.0          # == cosine score (kept for caller compatibility)
    source_file: str = ""
    budget_per_day_usd: dict = field(default_factory=dict)
    best_months: list = field(default_factory=list)


@dataclass
class RetrievalResult:
    chunks: list
    query: str
    detected_city: Optional[str]
    latency_ms: float


# ---------------------------------------------------------------------------
# Index store — lazy singleton
# ---------------------------------------------------------------------------

class _IndexStore:
    def __init__(self):
        self._faiss  = None
        self._meta   = []
        self._loaded = False

    def load(self):
        if self._loaded:
            return

        import faiss

        for name, path in [
            ("FAISS index", VS_DIR / "travel.index"),
            ("metadata",    VS_DIR / "metadata.json"),
        ]:
            if not path.exists():
                raise FileNotFoundError(
                    f"{name} not found at {path}. Run: python -m backend.rag.ingest"
                )

        t0 = time.time()
        self._faiss  = faiss.read_index(str(VS_DIR / "travel.index"))
        self._meta   = json.loads((VS_DIR / "metadata.json").read_text(encoding="utf-8"))
        self._loaded = True

        logger.info(
            "index_loaded",
            vectors=self._faiss.ntotal,
            chunks=len(self._meta),
            ms=round((time.time() - t0) * 1000, 1),
        )

    @property
    def faiss(self):
        self.load()
        return self._faiss

    @property
    def meta(self):
        self.load()
        return self._meta


_store = _IndexStore()


# ---------------------------------------------------------------------------
# Query embedding (synchronous — called from an executor thread)
# ---------------------------------------------------------------------------

def _embed_query_sync(text: str, base_url: str, model: str) -> np.ndarray:
    import httpx
    resp = httpx.post(
        f"{base_url}/api/embed",
        json={"model": model, "input": text},
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json()
    emb = data.get("embeddings", [data.get("embedding", [])])[0]
    vec = np.array(emb, dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    return (vec / max(norm, 1e-10)).reshape(1, -1)


def _detect_city(query: str) -> Optional[str]:
    q = query.lower()
    for alias, canonical in CITY_ALIASES.items():
        if alias in q:
            return canonical
    for city in KNOWN_CITIES:
        if city in q:
            return city
    return None


def _faiss_search(query_vec: np.ndarray, top_k: int, city_filter: Optional[str]) -> list:
    """Return up to top_k (chunk_id, cosine_score), optionally filtered by city."""
    fetch_k = min(top_k * 4 if city_filter else top_k, _store.faiss.ntotal)
    scores, indices = _store.faiss.search(query_vec, fetch_k)
    results = []
    for idx, score in zip(indices[0], scores[0]):
        if idx < 0:
            continue
        if city_filter and _store.meta[idx].get("city") != city_filter:
            continue
        results.append((int(idx), float(score)))
        if len(results) >= top_k:
            break
    return results


def _retrieve_sync_core(
    query: str,
    top_k: int,
    city_hint: Optional[str],
    ollama_url: str,
    embed_model: str,
) -> RetrievalResult:
    t0 = time.perf_counter()

    detected_city = city_hint or _detect_city(query)
    city_filter   = detected_city.lower() if detected_city else None

    vec  = _embed_query_sync(query, ollama_url, embed_model)
    hits = _faiss_search(vec, top_k, city_filter)

    # If a city filter returned nothing, fall back to an unfiltered search.
    if not hits and city_filter:
        hits = _faiss_search(vec, top_k, None)

    chunks = []
    for chunk_id, score in hits:
        meta = _store.meta[chunk_id]
        chunks.append(RetrievedChunk(
            chunk_id=chunk_id,
            text=meta["text"],
            city=meta.get("city", ""),
            country=meta.get("country", ""),
            section=meta.get("section", ""),
            tags=meta.get("tags", []),
            score=score,
            rerank_score=score,
            source_file=meta.get("source_file", ""),
            budget_per_day_usd=meta.get("budget_per_day_usd", {}),
            best_months=meta.get("best_months", []),
        ))

    latency_ms = round((time.perf_counter() - t0) * 1000, 1)
    logger.info("retrieval_done", query=query[:60], chunks=len(chunks),
                city=detected_city, ms=latency_ms)

    return RetrievalResult(
        chunks=chunks,
        query=query,
        detected_city=detected_city,
        latency_ms=latency_ms,
    )


# ---------------------------------------------------------------------------
# Public retriever
# ---------------------------------------------------------------------------

class TravelRetriever:
    """Plain FAISS top-k retriever over the city-guide knowledge base."""

    def __init__(
        self,
        ollama_base_url: Optional[str] = None,
        embed_model: Optional[str] = None,
        final_top_k: int = 5,
    ):
        from backend.config import get_settings
        s = get_settings()
        self.ollama_url  = ollama_base_url or s.ollama_base_url
        self.embed_model = embed_model     or s.ollama_embed_model
        self.final_top_k = final_top_k

    def ensure_index(self):
        """Load index into memory. Raises FileNotFoundError if index missing."""
        _store.load()

    async def retrieve(
        self,
        query: str,
        top_k: Optional[int] = None,
        city_hint: Optional[str] = None,
    ) -> RetrievalResult:
        """Async retrieval. Runs the sync core in an executor with a hard timeout."""
        loop = asyncio.get_running_loop()
        _top_k = top_k or self.final_top_k

        try:
            return await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    _retrieve_sync_core,
                    query, _top_k, city_hint,
                    self.ollama_url, self.embed_model,
                ),
                timeout=120.0,  # embed model cold start can take 45-60s
            )
        except asyncio.TimeoutError:
            logger.error("retrieval_timeout", query=query[:60])
            raise RuntimeError(
                "Retrieval timed out after 120s — Ollama may be loading the embed model. Retry in 10s."
            )


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_retriever_instance: Optional[TravelRetriever] = None


def get_retriever() -> TravelRetriever:
    global _retriever_instance
    if _retriever_instance is None:
        _retriever_instance = TravelRetriever()
    return _retriever_instance
