"""
backend/main.py
───────────────
FastAPI application entry point.

Start the server:
    uvicorn backend.main:app --reload --port 8000

All routers are registered here. Middleware (CORS, rate limiting, logging)
is configured once at startup via the lifespan context manager.
"""


import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx
import structlog
from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from backend.config import configure_logging, get_settings
from backend.limiter import limiter
from backend.routers import chat, health, itinerary, memory, tools

logger = structlog.get_logger(__name__)


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    Startup: configure logging, verify Ollama is reachable.
    Shutdown: clean up any open resources.
    """
    settings = get_settings()
    configure_logging(settings)

    log = structlog.get_logger(__name__)
    log.info(
        "starting",
        app=settings.app_name,
        version=settings.app_version,
        environment=settings.environment,
    )

    # ── Verify Ollama is reachable ────────────────────────────────────────────
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{settings.ollama_base_url}/api/tags")
            resp.raise_for_status()
            models = [m["name"] for m in resp.json().get("models", [])]
            log.info("ollama_connected", models=models)

            if not any(settings.ollama_model in m for m in models):
                log.warning(
                    "model_not_found",
                    model=settings.ollama_model,
                    available=models,
                    hint=f"Run: ollama pull {settings.ollama_model}",
                )
    except Exception as exc:
        log.error("ollama_unreachable", error=str(exc), hint="Is Ollama running?")

    # ── Pre-warm RAG index (load FAISS into memory) ───────────────────────────
    try:
        from backend.rag.retriever import get_retriever
        retriever = get_retriever()
        retriever.ensure_index()
        log.info("rag_index_ready")
    except FileNotFoundError:
        log.warning(
            "rag_index_missing",
            hint="Run: python -m backend.rag.ingest  to build the vector index",
        )
    except Exception as exc:
        log.error("rag_index_load_failed", error=str(exc))

    log.info("startup_complete", url=settings.backend_url)
    yield

    log.info("shutdown")


# ── Application factory ───────────────────────────────────────────────────────

def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="Multi-agent AI travel planner with RAG, real-time tools, and memory.",
        docs_url="/docs" if settings.is_development else None,
        redoc_url="/redoc" if settings.is_development else None,
        lifespan=lifespan,
    )

    # ── Rate limiting ─────────────────────────────────────────────────────────
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    # ── CORS ──────────────────────────────────────────────────────────────────
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── Request / response logging middleware ─────────────────────────────────
    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        start = time.perf_counter()
        log = structlog.get_logger(__name__).bind(
            method=request.method,
            path=request.url.path,
            client=request.client.host if request.client else "unknown",
        )
        log.info("request_received")
        try:
            response: Response = await call_next(request)
        except Exception as exc:
            log.exception("unhandled_error", error=str(exc))
            return JSONResponse(status_code=500, content={"detail": "Internal server error"})

        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        log.info("request_complete", status=response.status_code, duration_ms=duration_ms)
        return response

    # ── Routers ───────────────────────────────────────────────────────────────
    app.include_router(health.router, tags=["health"])
    app.include_router(chat.router, prefix="/chat", tags=["chat"])
    app.include_router(itinerary.router, prefix="/itinerary", tags=["itinerary"])
    app.include_router(tools.router, prefix="/tools", tags=["tools"])
    app.include_router(memory.router, prefix="/memory", tags=["memory"])

    # ── Serve frontend HTML files ──────────────────────────────────────────────
    # Mount frontend/ so opening http://localhost:8000 serves index.html
    # This also eliminates all CORS issues since frontend and API share the same origin.
    import os
    frontend_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")
    if os.path.isdir(frontend_path):
        app.mount("/", StaticFiles(directory=frontend_path, html=True), name="frontend")

    return app


app = create_app()