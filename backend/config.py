"""
backend/config.py
─────────────────
Centralised settings loaded from environment variables / .env file.
All phases read from this single source of truth.

Usage:
    from backend.config import get_settings
    settings = get_settings()
"""

from __future__ import annotations

import logging
import sys
from functools import lru_cache
from typing import Literal

import structlog
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# ── Settings ──────────────────────────────────────────────────────────────────

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── Application ───────────────────────────────────────────────────────────
    app_name: str = "AI Travel Planner"
    app_version: str = "0.1.0"
    environment: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    backend_url: str = "http://localhost:8000"
    # The static frontend is served same-origin by FastAPI (see main.py StaticFiles mount).
    frontend_url: str = "http://localhost:8000"

    # ── Ollama / LLM ──────────────────────────────────────────────────────────
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    ollama_embed_model: str = "nomic-embed-text"
    ollama_timeout: int = Field(default=120, description="Seconds to wait for Ollama response")
    llm_temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    llm_max_tokens: int = Field(default=2048, ge=64)

    # ── Cache (in-memory TTL) ─────────────────────────────────────────────────
    cache_ttl_default: int = Field(default=3600, description="Default cache TTL in seconds")

    # ── Free External APIs (no key required) ──────────────────────────────────
    open_meteo_url: str = "https://api.open-meteo.com/v1"
    frankfurter_url: str = "https://api.frankfurter.app"

    # ── External APIs (free keys — set in .env; empty = tool degrades gracefully) ──
    ticketmaster_api_key: str = Field(default="", description="https://developer.ticketmaster.com")
    ticketmaster_url: str = "https://app.ticketmaster.com/discovery/v2"

    # Places / attractions — OpenTripMap (https://opentripmap.io/product)
    opentripmap_api_key: str = Field(default="", description="https://opentripmap.io/product")
    opentripmap_url: str = "https://api.opentripmap.com/0.1/en"

    # Restaurants — Geoapify Places / OpenStreetMap (https://www.geoapify.com)
    geoapify_api_key: str = Field(default="", description="https://www.geoapify.com")

    # Flights + Hotels — Travelpayouts / Aviasales / Hotellook (https://www.travelpayouts.com)
    travelpayouts_token: str = Field(default="", description="https://www.travelpayouts.com")
    travelpayouts_marker: str = Field(default="", description="Travelpayouts partner marker id")
    travelpayouts_url: str = "https://api.travelpayouts.com"

    # ── n8n Tool Orchestration Gateway (modular flows) ────────────────────────
    # Each tool is its own n8n workflow with a webhook path under one base URL, e.g.
    #   http://localhost:5678/webhook/get_places
    # The itinerary pipeline calls the needed flows in parallel; each flow falls
    # back to its in-process tool when n8n is disabled/unreachable. Chat binds the
    # same flows as LLM tools. All fully offline-capable via the fallbacks.
    n8n_enabled: bool = Field(default=False, description="Route data-gathering through n8n when true")
    n8n_base_url: str = Field(default="", description="n8n webhook base, e.g. http://localhost:5678/webhook")
    n8n_timeout_s: float = Field(default=45.0, ge=1.0, description="Per-request timeout for an n8n flow")
    n8n_max_retries: int = Field(default=3, ge=1, le=6, description="Max attempts per n8n flow call")
    # Back-compat: a single aggregate webhook (used only if n8n_base_url is unset).
    n8n_travel_webhook_url: str = Field(default="", description="(legacy) single aggregate webhook URL")
    # Flights come from Aviationstack (100 req/month free tier) — cache hard to
    # protect the quota. Shared by the itinerary pipeline and the chat router.
    flights_cache_ttl_s: int = Field(default=86400, ge=60, description="TTL for cached get_flights results (seconds)")
    # General TTL for the other n8n flow results (places/food/stays/logistics/scrape),
    # so repeated identical requests don't re-hit Apify/Geoapify/OpenTripMap quotas.
    n8n_cache_ttl_s: int = Field(default=21600, ge=60, description="TTL for cached non-flight n8n flow results (seconds)")
    # Let /chat gather live n8n data via the deterministic router. Defaults to n8n_enabled.
    chat_use_n8n: bool = Field(default=True, description="Enable n8n live-data routing in the chat concierge")

    # ── Vector Store (Phase 2) ────────────────────────────────────────────────
    faiss_index_path: str = "vector_store/travel.index"
    faiss_metadata_path: str = "vector_store/metadata.json"
    chunk_size: int = 500
    chunk_overlap: int = 50
    retrieval_top_k: int = 5
    rerank_top_k: int = 3

    # ── Database (Phase 4) ────────────────────────────────────────────────────
    db_path: str = "database/sessions.db"

    # ── Rate Limiting ─────────────────────────────────────────────────────────
    rate_limit_chat: str = "30/minute"
    rate_limit_tools: str = "60/minute"
    rate_limit_itinerary: str = "10/minute"

    # ── CORS ──────────────────────────────────────────────────────────────────
    # The frontend is normally served same-origin by FastAPI on :8000 (no CORS
    # needed). These origins cover opening the frontend via VS Code Live Server or
    # another dev server, plus local file access.
    cors_origins: list[str] = [
        # HTML frontend served by FastAPI (same origin)
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        # HTML frontend — Live Server (VS Code default port)
        "http://localhost:5500",
        "http://127.0.0.1:5500",
        "http://localhost:5501",
        "http://127.0.0.1:5501",
        # Other common dev server ports
        "http://localhost:3000",
        "http://localhost:4000",
        "http://localhost:8080",
        "http://localhost:8081",
        # Local file access
        "null",
    ]

    @field_validator("log_level", mode="before")
    @classmethod
    def upper_log_level(cls, v: str) -> str:
        return v.upper()

    @property
    def is_development(self) -> bool:
        return self.environment == "development"

    @property
    def ollama_api_url(self) -> str:
        return f"{self.ollama_base_url}/api"


# ── Logging setup ─────────────────────────────────────────────────────────────

def configure_logging(settings: Settings) -> None:
    """
    Set up structlog with pretty console output in dev,
    JSON output in staging/production.
    """
    log_level = getattr(logging, settings.log_level, logging.INFO)

    shared_processors: list[structlog.types.Processor] = [
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.ExceptionRenderer(),
    ]

    if settings.is_development:
        renderer: structlog.types.Processor = structlog.dev.ConsoleRenderer(colors=True)
    else:
        renderer = structlog.processors.JSONRenderer()

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared_processors,
            structlog.stdlib.PositionalArgumentsFormatter(),
            renderer,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=log_level,
    )

    # Silence noisy third-party loggers
    for noisy in ("httpx", "httpcore", "urllib3", "multipart"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ── Singleton accessor ────────────────────────────────────────────────────────

@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance. Safe to call anywhere."""
    return Settings()
