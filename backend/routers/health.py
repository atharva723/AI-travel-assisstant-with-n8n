"""
backend/routers/health.py
GET /health        — full service status
GET /health/ready  — lightweight readiness probe
GET /             — API metadata
"""

import time
from typing import Any

import httpx
import structlog
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.config import get_settings

logger = structlog.get_logger(__name__)
router = APIRouter()


class ServiceStatus(BaseModel):
    status: str
    latency_ms: float | None = None
    detail: str | None = None


class HealthResponse(BaseModel):
    status: str
    version: str
    environment: str
    uptime_s: float
    services: dict[str, ServiceStatus]


_start_time = time.time()


async def _check_ollama(base_url: str) -> ServiceStatus:
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{base_url}/api/tags")
            resp.raise_for_status()
            models = [m["name"] for m in resp.json().get("models", [])]
            return ServiceStatus(
                status="up",
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                detail=f"models: {', '.join(models) or 'none'}",
            )
    except httpx.TimeoutException:
        return ServiceStatus(status="down", detail="connection timed out")
    except Exception as exc:
        return ServiceStatus(status="down", detail=str(exc))


async def _check_redis(redis_url: str) -> ServiceStatus:
    return ServiceStatus(status="up", detail="in-memory cache")


@router.get("/health")
async def health_check() -> None:
    settings = get_settings()
    ollama_status = await _check_ollama(settings.ollama_base_url)
    cache_status  = ServiceStatus(status="up", detail="in-memory")

    services = {"ollama": ollama_status, "cache": cache_status}

    overall = "unhealthy" if ollama_status.status == "down" else "healthy"

    logger.info("health_check", overall=overall)

    from fastapi.responses import JSONResponse
    return JSONResponse(
        HealthResponse(
            status=overall,
            version=settings.app_version,
            environment=settings.environment,
            uptime_s=round(time.time() - _start_time, 1),
            services=services,
        ).model_dump()
    )


@router.get("/health/ready")
async def readiness() -> None:
    settings = get_settings()
    ollama = await _check_ollama(settings.ollama_base_url)
    from fastapi.responses import JSONResponse
    if ollama.status == "up":
        return JSONResponse(status_code=200, content={"ready": True})
    return JSONResponse(status_code=503, content={"ready": False, "detail": ollama.detail})