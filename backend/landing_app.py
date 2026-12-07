"""Production entry point: only the proposal-pages API, none of the original generation routes.

    uvicorn landing_app:app --host 0.0.0.0 --port $PORT
"""

from dotenv import load_dotenv

load_dotenv()

import logging  # noqa: E402
import os  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

from landing_pipeline import Pipeline, Settings  # noqa: E402
from landing_store import LandingStore  # noqa: E402
from routes import landing  # noqa: E402

logging.basicConfig(level=logging.INFO)


def create_app(pipeline: Pipeline | None = None) -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    origins = [o.strip() for o in os.environ.get("ADMIN_ORIGINS", "").split(",") if o.strip()]
    # The admin front is the only browser origin allowed; with none configured, no browser can call the API.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST", "PATCH"],
        allow_headers=["X-Admin-Key", "Content-Type"],
    )

    @app.on_event("startup")
    async def startup() -> None:
        app.state.pipeline = pipeline or Pipeline(LandingStore.from_env(), Settings.from_env())
        await app.state.pipeline.store.fail_stale_jobs()

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    app.include_router(landing.router)
    return app


app = create_app()
