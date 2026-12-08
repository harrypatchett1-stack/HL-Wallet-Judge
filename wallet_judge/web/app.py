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
from . import manager as manager_mod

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

    # ---- M2 discovery ----------------------------------------------------------------------
    @app.get("/api/candidates")
    def candidates(status: Optional[str] = Query(None), decision: Optional[str] = Query(None),
                   profile: Optional[str] = Query(None), limit: int = Query(300, ge=1, le=2000)):
        # Presentation redesign 2026-12-07: every row carries a plain-English `summary` derived from stored
        # fields; all original fields remain in the payload unchanged.
        with store() as s:
            rows = api.candidates_overview_v2(s, status, decision, limit)
        return [r for r in rows if profile is None or r.get("profile") == profile]

    @app.get("/api/candidates/counts")
    def candidate_counts():
        with store() as s:
            return api.candidate_counts(s)

    @app.get("/api/candidates/compare")
    def compare(addresses: str = Query(...)):
        with store() as s:
            return api.compare_v2(s, [a.strip().lower() for a in addresses.split(",") if a.strip()])

    @app.get("/api/candidates/{address}")
    def candidate(address: str):
        with store() as s:
            d = api.candidate_detail_v2(s, address)
        if d is None:
            raise HTTPException(404, "unknown candidate")
        return d

    @app.get("/api/candidates/{address}/trades")
    def trades(address: str, limit: int = Query(200, ge=1, le=2000), offset: int = Query(0, ge=0)):
        with store() as s:
            d = api.trade_view(s, address, limit, offset)
        if d is None:
            raise HTTPException(404, "no fills held for that wallet yet - it has not been evaluated")
        return d

    @app.post("/api/candidates")
    def add_candidate(payload: dict = Body(...)):
        with store() as s:
            return _run(api.add_manual_candidate, s, payload)

    @app.post("/api/candidates/decide")
    def decide(payload: dict = Body(...)):
        with store() as s:
            return _run(api.decide, s, payload)

    @app.post("/api/candidates/{address}/unscreen")
    def unscreen(address: str):
        with store() as s:
            return _run(api.unscreen, s, address)

    @app.post("/api/candidates/{address}/queue")
    def queue(address: str):
        with store() as s:
            return _run(api.queue_now, s, address)

    # ---- Wallet Manager (2026-12-08): recommendations, why-not-yet, bottlenecks; equity is appended, never edited
    @app.get("/api/manager")
    def manager():
        with store() as s:
            return manager_mod.manager_view(s, tier2_cap=cfg.tier2_daily_cap_wallets + cfg.tier2_daily_cap_vaults,
                                            cap_wallets=cfg.tier2_daily_cap_wallets, cap_vaults=cfg.tier2_daily_cap_vaults)

    @app.get("/api/equity")
    def equity():
        with store() as s:
            return manager_mod.equity_state(s)

    @app.post("/api/equity")
    def set_equity(payload: dict = Body(...)):
        with store() as s:
            return _run(manager_mod.set_equity, s, payload.get("value"))

    @app.get("/api/runs")
    def runs():
        with store() as s:
            return api.runs_overview(s)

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
