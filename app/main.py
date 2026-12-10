"""FastAPI entry point: `uvicorn app.main:app --port 7860`."""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import db
from app.web.routes import router

log = logging.getLogger("herondesk")
STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Each step is guarded so a missing/broken module never stops the UI from starting.
    try:
        db.init()
    except Exception:  # pragma: no cover
        log.exception("db.init failed")
    try:
        from app import seed
        seed.seed_if_empty()
    except Exception:
        log.exception("seeding skipped")
    try:
        from app import rag
        rag.build_index()
    except Exception:
        log.exception("RAG index build skipped")
    yield


app = FastAPI(title="HeronDesk", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.include_router(router)


@app.get("/healthz")
def healthz():
    return {"ok": True}
