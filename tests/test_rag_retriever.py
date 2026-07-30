"""RAG retriever — city detection and the stable chunk/result contract."""

from backend.rag.retriever import (
    RetrievalResult,
    RetrievedChunk,
    TravelRetriever,
    _detect_city,
    get_retriever,
)


def test_detect_city_direct_and_alias():
    assert _detect_city("best ramen in tokyo") == "tokyo"
    assert _detect_city("3 days in nyc") == "new york"      # alias
    assert _detect_city("a quiet beach somewhere") is None


def test_get_retriever_is_singleton():
    assert isinstance(get_retriever(), TravelRetriever)
    assert get_retriever() is get_retriever()


def test_chunk_contract_fields_exist():
    # These fields are read by chain.py and retriever_agent.py — keep them stable.
    chunk = RetrievedChunk(
        chunk_id=0, text="t", city="tokyo", country="japan",
        section="Food", tags=["food"], score=0.9, rerank_score=0.9,
    )
    for attr in ("chunk_id", "text", "city", "section", "tags", "rerank_score"):
        assert hasattr(chunk, attr)


def test_result_contract_fields_exist():
    result = RetrievalResult(chunks=[], query="q", detected_city=None, latency_ms=1.0)
    for attr in ("chunks", "query", "detected_city", "latency_ms"):
        assert hasattr(result, attr)
