"""The only module that imports FastAPI. Thin: every route calls wallet_judge.web.api and maps errors.
Run with scripts/run_server.sh (needs the venv in requirements.txt); the CLI and ingest never import this."""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ..config import Settings, settings as load_settings
from ..instances.assignments import AssignmentError
from ..store import Store
from . import api

STATIC = Path(__file__).parent / "static"


def create_app(settings: Optional[Settings] = None, client_factory=None) -> FastAPI:
    cfg = settings or load_settings()
    factory = client_factory or (lambda inst: api.client_for(inst, cfg))
    app = FastAPI(title="Wallet Finder", version="0.1-m1")

    @contextmanager
    def store():
        # sqlite3 connections are bound to the thread that opens them (check_same_thread), so one per request.
        s = Store(cfg.db_path)
        try:
            yield s
        finally:
            s.close()

    def _run(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except AssignmentError as e:
            raise HTTPException(409, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/health")
    def health():
        return {"ok": True, "time_ms": int(time.time() * 1000), "guards": api.guards(cfg)}

    @app.get("/api/instances")
    def instances():
        with store() as s:
            return api.instances_overview(s)

    @app.post("/api/instances")
    def add_instance(payload: dict = Body(...)):
        with store() as s:
            return _run(api.add_instance, s, payload)

    @app.post("/api/refresh")
    def refresh(instance_id: Optional[str] = Query(None)):
        with store() as s:
            if instance_id:
                inst = s.instance(instance_id)
                if inst is None:
                    raise HTTPException(404, "unknown instance")
                return api.refresh_instance(s, factory(inst), inst, cfg)
            return api.refresh_all(s, factory, cfg)

    @app.get("/api/wallets")
    def wallets():
        with store() as s:
            return api.wallets_overview(s)

    @app.get("/api/wallets/{wallet}")
    def wallet(wallet: str):
        with store() as s:
            d = api.wallet_detail(s, wallet)
        if d is None:
            raise HTTPException(404, "no cached report for that wallet; run ingest")
        return d

    @app.get("/api/assignments")
    def assignments(instance_id: Optional[str] = Query(None)):
        with store() as s:
            return api.assignments_overview(s, instance_id)

    @app.post("/api/assignments")
    def create_assignment(payload: dict = Body(...)):
        with store() as s:
            return _run(api.create_assignment, s, payload, cfg)

    @app.post("/api/assignments/push")
    def push(payload: dict = Body(...)):
        with store() as s:
            return _run(api.push_assignment, s, factory, cfg, payload)

    @app.post("/api/assignments/remove")
    def remove(payload: dict = Body(...)):
        with store() as s:
            return _run(api.remove_assignment, s, factory, cfg, payload)

    @app.get("/api/events")
    def events(limit: int = Query(200, ge=1, le=2000), instance_id: Optional[str] = Query(None)):
        with store() as s:
            return api.events(s, limit, instance_id)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    return app


def main() -> None:
    import uvicorn
    cfg = load_settings()
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, log_level=os.environ.get("WJ_LOG_LEVEL", "info"))


if __name__ == "__main__":
    main()
