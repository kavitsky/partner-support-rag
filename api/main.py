"""The FastAPI application.

    uvicorn api.main:app --port 8000            # docs at http://127.0.0.1:8000/docs
    docker compose up                           # the same app plus Redis

create_app() takes ready-made Resources so tests can run the real routes and the real pipeline on fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tomllib
from collections.abc import AsyncIterator
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from api import demo
from api.errors import ApiError, api_error_handler, redis_unavailable
from api.resources import Resources, build_resources
from api.routes import agent, answer, jobs, ops
from api.settings import Settings, load_settings
from obs import metrics
from obs.logsafe import install_masking

ROOT = Path(__file__).resolve().parent.parent

# Fixed label values for requests that fail before a route's own metrics run. A raw URL path as a label would let any
# client create new time series (/v1/jobs/<id> is a new path per job).
_ENDPOINT_BY_PATH = {"/v1/answer": "answer", "/v1/agent": "agent", "/v1/agent/stream": "agent.stream", "/v1/jobs/batch": "jobs"}


async def redis_error_handler(request: Request, exc: RedisError) -> JSONResponse:
    """Redis died BEFORE the request reached the route's metrics: in the API key + rate limit dependency (api/deps.py),
    or in a route that has no `observe` (jobs, approvals). Without this handler the client got a plain-text 500 and no
    metric counted the failure, so a Redis outage was invisible on /metrics."""
    path = request.url.path
    endpoint = _ENDPOINT_BY_PATH.get(path) or ("jobs" if path.startswith("/v1/jobs/") else "other")
    metrics.DEPENDENCY_ERRORS.labels("redis").inc()
    metrics.REQUESTS.labels(endpoint, "5xx").inc()
    logging.getLogger("api").error("redis unavailable (%s) on %s", type(exc).__name__, endpoint)
    return await api_error_handler(request, redis_unavailable())


def load_config() -> dict:
    return tomllib.loads((ROOT / "config.toml").read_text())


def create_app(settings: Settings | None = None, resources: Resources | None = None, cfg: dict | None = None) -> FastAPI:
    load_dotenv(ROOT / ".env")  # a no-op when the variables already come from the environment (docker compose)
    cfg = cfg or load_config()
    settings = settings or (resources.settings if resources else load_settings(cfg))
    install_masking()  # every log line is masked for PII before it is written, whoever logs it

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # STARTUP: build the expensive, shared things once. The async HTTP client, the search index (ONNX models, BM25,
        # vectors) and the Redis pool are created here and live as long as the process.
        if not settings.api_keys:
            raise RuntimeError("API_KEYS is empty: set it in .env (see .env.example). The API refuses to run without keys.")
        res = resources or await build_resources(settings, cfg)
        app.state.resources = res
        swept = await res.jobs.sweep_interrupted()  # jobs that were `running` when the last process died
        if swept:
            logging.getLogger("api").warning("marked %d job(s) interrupted after a restart", swept)
        try:
            yield
        finally:
            # SHUTDOWN: stop background work first so it can record `interrupted`, then close connections.
            for task in list(res.tasks):
                task.cancel()
            await asyncio.gather(*res.tasks, return_exceptions=True)
            for close in res.closers:
                with contextlib.suppress(Exception):
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result

    app = FastAPI(title="partner-support-rag API", version="4.0", lifespan=lifespan)
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RedisError, redis_error_handler)
    for module in (answer, agent, jobs, ops, demo):
        app.include_router(module.router)
    return app


def app_factory() -> FastAPI:
    """`uvicorn api.main:app_factory --factory` and the module-level `app` below build the same thing."""
    return create_app()


def __getattr__(name: str):
    # `uvicorn api.main:app` builds the app on first access, not at import time, so importing this module in a test
    # never reads .env or requires keys.
    if name == "app":
        global _app
        try:
            return _app
        except NameError:
            _app = create_app()
            return _app
    raise AttributeError(name)
