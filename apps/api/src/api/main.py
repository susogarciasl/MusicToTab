import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from mtt_core.storage import Storage, build_storage, close_storage, ensure_storage_ready
from observability import bind_trace_id, clear_context, configure_logging, get_logger, new_trace_id

from api.compute_control import reconcile_compute
from api.config import Settings, get_settings
from api.db import create_engine, create_sessionmaker
from api.plans import run_plans
from api.queue import close_arq_pool
from api.routers import (
    admin,
    arrangements,
    auth,
    jobs,
    plans,
    projects,
    storage_files,
    system,
    tracks,
)

log = get_logger("api")


def create_app(settings: Settings | None = None, storage: Storage | None = None) -> FastAPI:
    settings = settings or get_settings()
    if (
        settings.environment.lower() not in {"local", "test", "dev", "development"}
        and not settings.auth_disabled
        and not settings.google_client_id
    ):
        raise RuntimeError("MTT_GOOGLE_CLIENT_ID is required when API authentication is enabled")
    configure_logging("api", settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        log.info("api.startup", environment=settings.environment)
        try:
            await ensure_storage_ready(app.state.storage)
        except Exception as exc:  # noqa: BLE001
            if settings.environment.lower() not in {"local", "test", "dev", "development"}:
                raise
            log.warning("storage.backend_unavailable", error=str(exc))
        if settings.elastic_compute_enabled:
            app.state.compute_reconciler_task = asyncio.create_task(reconcile_compute(app))
        app.state.plans_task = asyncio.create_task(run_plans(app))
        try:
            yield
        finally:
            for name in ("compute_reconciler_task", "plans_task"):
                task = getattr(app.state, name, None)
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            await close_arq_pool(app)
            await close_storage(app.state.storage)
            await app.state.engine.dispose()
            log.info("api.shutdown")

    app = FastAPI(title="MusicToTab API", version="0.2.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = create_engine(settings.database_url)
    app.state.sessionmaker = create_sessionmaker(app.state.engine)
    app.state.storage = storage or build_storage(settings)
    # Los routers resuelven Settings por dependencia; deben ver los de esta app,
    # no los globales de get_settings() (crítico en tests).
    app.dependency_overrides[get_settings] = lambda: settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Trace-Id"],
    )

    @app.middleware("http")
    async def trace_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        clear_context()
        trace_id = request.headers.get("x-trace-id") or new_trace_id()
        bind_trace_id(trace_id)
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        return response

    app.include_router(system.router)
    app.include_router(auth.router)
    app.include_router(admin.router)
    app.include_router(projects.router)
    app.include_router(jobs.router)
    app.include_router(tracks.router)
    app.include_router(arrangements.router)
    app.include_router(plans.router)
    app.include_router(storage_files.router)
    return app


app = create_app()
