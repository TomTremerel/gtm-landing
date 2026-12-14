"""Production entry point: only the proposal-pages API, none of the original generation routes.

    uvicorn landing_app:app --host 0.0.0.0 --port $PORT
"""

from dotenv import load_dotenv

load_dotenv()

import logging  # noqa: E402
import os  # noqa: E402

from typing import Any  # noqa: E402

from fastapi import FastAPI, Request, Response  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from landing_pipeline import Pipeline, Settings  # noqa: E402
from landing_store import LandingStore, StoreError  # noqa: E402
from pathlib import Path  # noqa: E402
from urllib.parse import urlparse  # noqa: E402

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
        try:
            await app.state.pipeline.store.fail_stale_jobs()
        except Exception:
            # A database hiccup must not keep the API (and its health check) down.
            logging.getLogger("landing").exception("could not clean up interrupted jobs")

    @app.exception_handler(StoreError)
    async def database_error(request: Request, error: StoreError) -> JSONResponse:
        logging.getLogger("landing").error("database error: %.300s", error)
        return JSONResponse({"detail": "La base de données ne répond pas, réessaie dans un moment."}, status_code=502)

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    # The admin front is plain static files. It holds no secret: every call it makes needs the admin key.
    @app.middleware("http")
    async def admin_headers(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/admin"):
            # Only the site that serves the generated pages may be framed (the live preview), nothing else.
            pipeline = getattr(request.app.state, "pipeline", None)
            page_site = urlparse(pipeline.settings.page_base_url) if pipeline else None
            frame_src = f"{page_site.scheme}://{page_site.netloc}" if page_site and page_site.scheme == "https" else "'none'"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                f"img-src https: data: blob:; frame-src {frame_src}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            )
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
            response.headers["Cache-Control"] = "no-store"
        return response

    app.include_router(landing.router)
    app.mount("/admin", StaticFiles(directory=Path(__file__).parent / "admin", html=True), name="admin")
    return app


app = create_app()
