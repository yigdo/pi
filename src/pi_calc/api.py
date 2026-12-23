"""Authenticated REST API, version-pinned reads and worker controls."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from time import perf_counter

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware

from .access import AccessConfig, AccessMiddleware
from .search import PiSearchEngine
from .state import Store

MAX_SQLITE = 2**63 - 1


def create_app(
    data_dir: str | Path | None = None,
    *,
    access: AccessConfig | None = None,
    managed: bool | None = None,
):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.access = access or AccessConfig.from_env()
        app.state.managed = (
            managed if managed is not None else os.getenv("PI_MANAGED_SERVICE") == "1"
        )
        app.state.store = Store(data_dir or os.getenv("PI_DATA_DIR", "./data"))
        app.state.scan_slots = threading.BoundedSemaphore(
            max(1, int(os.getenv("PI_SCAN_CONCURRENCY", "1")))
        )
        yield

    app = FastAPI(
        title="Pi API",
        version="0.3.0",
        lifespan=lifespan,
        description="Explore exact decimal digits and manage passive computation.",
    )
    app.add_middleware(AccessMiddleware)
    original_openapi = app.openapi

    def openapi():
        schema = original_openapi()
        schema.setdefault("components", {}).setdefault("securitySchemes", {})[
            "BasicAuth"
        ] = {"type": "http", "scheme": "basic"}
        schema["security"] = [{"BasicAuth": []}]
        schema["paths"]["/health"]["get"]["security"] = []
        return schema

    app.openapi = openapi

    def store(request):
        return request.app.state.store

    def get_generation(request, generation):
        row = store(request).generation(generation)
        if not row:
            raise HTTPException(
                503 if generation is None else 404,
                (
                    "No published dataset yet"
                    if generation is None
                    else "Unknown generation"
                ),
            )
        path = store(request).datasets / row["filename"]
        if not path.is_file() or path.stat().st_size != row["digits"]:
            raise HTTPException(503, "Published dataset missing or inconsistent")
        return row, path

    @contextmanager
    def scan_slot(request):
        sem = request.app.state.scan_slots
        if not sem.acquire(blocking=False):
            raise HTTPException(
                429, "Search capacity busy; retry shortly", headers={"Retry-After": "1"}
            )
        try:
            yield
        finally:
            sem.release()

    @app.get("/health")
    def health(request: Request):
        progress = store(request).progress()
        return {
            "status": "ok",
            "worker_status": progress["status"],
            "dataset_ready": progress["available_digits"] > 0,
        }

    def control_worker(request, running, confirmation):
        if confirmation != "1":
            raise HTTPException(400, "Send X-Pi-Control: 1 to confirm this action")
        if not request.app.state.managed:
            raise HTTPException(
                503, "Worker controls require pi-calc run or the Docker service"
            )
        try:
            result = store(request).request_running(running)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {
            "accepted": True,
            "action": "start" if running else "stop",
            "control": result,
            "worker_status": store(request).progress()["status"],
        }

    @app.post("/start", status_code=202, tags=["worker control"])
    @app.post("/v1/start", status_code=202, include_in_schema=False)
    def start_worker(
        request: Request, confirmation: str | None = Header(None, alias="X-Pi-Control")
    ):
        return control_worker(request, True, confirmation)

    @app.post("/stop", status_code=202, tags=["worker control"])
    @app.post("/v1/stop", status_code=202, include_in_schema=False)
    def stop_worker(
        request: Request, confirmation: str | None = Header(None, alias="X-Pi-Control")
    ):
        return control_worker(request, False, confirmation)

    @app.get("/v1/info")
    def info(
        request: Request, generation: int | None = Query(None, ge=1, le=MAX_SQLITE)
    ):
        row = store(request).generation(generation)
        if generation is not None and not row:
            raise HTTPException(404, "Unknown generation")
        return {
            "constant": "pi",
            "decimal_digits": row["digits"] if row else 0,
            "generation": row["digits"] if row else None,
            "sha256": row["sha256"] if row else None,
            "published_at": row["published_at"] if row else None,
            "encoding": "ascii",
            "position_base": 1,
            "offset_base": 0,
        }

    @app.get("/v1/progress")
    def progress(request: Request):
        return store(request).progress()

    @app.get("/v1/progress/stream")
    async def progress_stream(request: Request):
        async def events():
            while not await request.is_disconnected():
                value = await asyncio.to_thread(store(request).progress)
                yield "event: progress\ndata: " + json.dumps(value) + "\n\n"
                await asyncio.sleep(2)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/v1/generations")
    def generations(
        request: Request,
        cursor: int | None = Query(None, ge=1, le=MAX_SQLITE),
        limit: int = Query(20, ge=1, le=100),
    ):
        return store(request).list_generations(cursor, limit)

    @app.get("/v1/digits")
    def digits(
        request: Request,
        offset: int = Query(0, ge=0, le=MAX_SQLITE),
        limit: int = Query(100, ge=1, le=100_000),
        generation: int | None = Query(None, ge=1, le=MAX_SQLITE),
    ):
        row, path = get_generation(request, generation)
        total = row["digits"]
        if offset > total:
            raise HTTPException(416, "Offset exceeds available digits")
        with PiSearchEngine(path) as engine:
            data = engine.digits(offset, limit)
        end = offset + len(data)
        return {
            "generation": total,
            "data": data,
            "pagination": {
                "offset": offset,
                "limit": limit,
                "total": total,
                "next_offset": end if end < total else None,
                "has_more": end < total,
            },
        }

    @app.get("/v1/search")
    def search(
        request: Request,
        sequence: str = Query(..., min_length=1, max_length=1024, pattern=r"^[0-9]+$"),
        cursor: int = Query(0, ge=0, le=MAX_SQLITE),
        limit: int = Query(100, ge=1, le=1000),
        generation: int | None = Query(None, ge=1, le=MAX_SQLITE),
    ):
        row, path = get_generation(request, generation)
        if cursor > row["digits"]:
            raise HTTPException(416, "Cursor exceeds available digits")
        with scan_slot(request), PiSearchEngine(path) as engine:
            result = engine.search(sequence, cursor, limit)
        return {"generation": row["digits"], **result}

    @app.get("/v1/search/count")
    def count(
        request: Request,
        sequence: str = Query(..., min_length=1, max_length=1024, pattern=r"^[0-9]+$"),
        generation: int | None = Query(None, ge=1, le=MAX_SQLITE),
    ):
        row, path = get_generation(request, generation)
        with scan_slot(request), PiSearchEngine(path) as engine:
            start = perf_counter()
            occurrences = engine.count(sequence)
        return {
            "generation": row["digits"],
            "sequence": sequence,
            "count": occurrences,
            "elapsed_ms": (perf_counter() - start) * 1000,
        }

    @app.get("/v1/stats")
    def stats(
        request: Request, generation: int | None = Query(None, ge=1, le=MAX_SQLITE)
    ):
        row, path = get_generation(request, generation)
        with scan_slot(request), PiSearchEngine(path) as engine:
            counts = engine.frequencies()
        return {
            "generation": row["digits"],
            "digit_count": row["digits"],
            "frequencies": counts,
        }

    @app.get("/v1/download")
    def download(
        request: Request, generation: int | None = Query(None, ge=1, le=MAX_SQLITE)
    ):
        row, path = get_generation(request, generation)
        return FileResponse(
            path,
            media_type="text/plain",
            filename=row["filename"],
            headers={"X-Pi-SHA256": row["sha256"]},
        )

    @app.get("/", include_in_schema=False)
    def serve_home():
        return FileResponse(
            "/app/src/pi_calc/index.html",
            media_type="text/html",
        )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5500"],
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "X-Pi-Control"],
        expose_headers=["Retry-After"],
    )

    return app


app = create_app()
