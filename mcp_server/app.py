"""MCP server — FastAPI app factory, session middleware, MCP wiring.

Top-level structure of the MCP server. All 25 business endpoints live in
per-area `APIRouter` modules under `mcp_server/routes/`:

- `routes/analytics.py` — feature stats, correlations, group analysis
- `routes/charts.py`    — server-side chart aggregations
- `routes/datasets.py`  — dataset discovery + load + info + head + describe + data
- `routes/filters.py`   — expression filter + samples
- `routes/tables.py`    — paginated table data + column values + summary + column stats

Helpers live under `mcp_server/services/` (data_loading, columns, filters,
expressions); Pydantic request/response models live in `mcp_server/types.py`;
the per-session DataFrame storage + middleware lives in `mcp_server/session.py`.

`create_app()` is the canonical entry point and is now a real factory: it
constructs a fresh FastAPI instance, wires middleware, includes all five
per-area routers, attaches `FastApiMCP`, and mounts the MCP transport.
The module-level `app = create_app()` call below preserves the legacy
import path (`from mcp_server.app import app`) and the
`data_analysis_mcp.py` shim contract (`app`, `_sessions`,
`_convert_arrow_types`).

Per the §2 watch-out documented in REFACTOR_PROGRESS.md (P8), the MCP
mount() call snapshots `app.routes` at construction time, so all
`include_router(...)` calls MUST happen inside `create_app()` BEFORE
`FastApiMCP(app, ...)` is constructed. Routes added after that point
would still serve over HTTP but would NOT be exposed as MCP tools.

Reference for the original FastAPI-MCP wiring:
https://huggingface.co/blog/lynn-mikami/fastapi-mcp-server
"""
import logging
import sys

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi_mcp import FastApiMCP

from mcp_server import config
from mcp_server.errors import error_body, register_error_handlers
from mcp_server.config import INTERNAL_TAG, PREVIEW_HEADER
from mcp_server.session import (
    SessionMiddleware,
    _evict_stale_sessions,
    _get_session_dataset_name,
    _sessions,
    _set_current_df,
    get_current_df,
)
# `_convert_arrow_types` is re-imported from services.data_loading purely
# so the top-level `data_analysis_mcp.py` shim's `_convert_arrow_types`
# re-export (set up in step 2.1) keeps holding for any caller that imports
# the symbol from the legacy module path.
from mcp_server.services.data_loading import _convert_arrow_types
from mcp_server.routes.analytics import router as analytics_router
from mcp_server.routes.charts import router as charts_router
from mcp_server.routes.datasets import router as datasets_router
from mcp_server.routes.filters import router as filters_router
from mcp_server.routes.tables import router as tables_router

# Configure logging - write to stdout so logs appear in Domino app logs
logging.basicConfig(
    level=config.LOG_LEVEL,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)


class UnhandledExceptionMiddleware:
    """Return FastAPI-style JSON for exceptions that escape route handlers."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        try:
            await self.app(scope, receive, send)
        except HTTPException as exc:
            response = JSONResponse(
                error_body(exc),
                status_code=exc.status_code,
                headers=exc.headers,
            )
            await response(scope, receive, send)
        except Exception as exc:
            logger.exception("Unhandled MCP server error")
            response = JSONResponse({"detail": str(exc)}, status_code=500)
            await response(scope, receive, send)


def drop_response_after_stream(app):
    """Wrap an ASGI app so a second response on the same request is dropped.

    `fastapi_mcp`'s SSE endpoint writes the event stream straight to the ASGI
    `send`, then returns None. When the stream ends (the agent disconnects at the
    end of every chat turn), FastAPI serializes that None and sends a second
    response, `null` (4 bytes). `SessionMiddleware`, a `BaseHTTPMiddleware`, then
    fails an assertion and logs a long "Unhandled MCP server error" traceback
    that is only noise. Nothing can be sent once the stream has started anyway.
    """

    async def wrapped(scope, receive, send):
        started = False
        dropping = False

        async def send_once(message):
            nonlocal started, dropping
            if message["type"] == "http.response.start":
                if started:
                    dropping = True
                    logger.debug("Dropped a second response after the MCP event stream ended")
                    return
                started = True
            elif dropping and message["type"] == "http.response.body":
                return
            await send(message)

        await app(scope, receive, send_once)

    return wrapped


def _guard_mcp_stream_route(app: FastAPI, mount_path: str = "/mcp") -> None:
    for route in app.router.routes:
        if getattr(route, "path", None) == mount_path and "GET" in (getattr(route, "methods", None) or ()):
            route.app = drop_response_after_stream(route.app)
            return
    raise RuntimeError(f"MCP event stream route GET {mount_path} not found")


def create_app() -> FastAPI:
    """Construct and fully wire a fresh MCP server FastAPI instance.

    Returns a new FastAPI app on every call. Wires session middleware,
    CORS, the welcome `/` route, all five per-area APIRouters, and
    finally the FastApiMCP transport. The MCP construction MUST come
    after `include_router(...)` calls because `FastApiMCP(app, ...)`
    snapshots `app.routes` at construction time and `mcp.mount()`
    snapshots them again — any route registered later would not be
    exposed as an MCP tool. See the P8 session log in
    REFACTOR_PROGRESS.md for the discovery.
    """
    app = FastAPI(
        title="Generic Dataset Analysis API",
        description="API for analyzing any CSV or Parquet dataset",
        version="1.0.0",
    )

    # Session middleware must be added before CORS
    app.add_middleware(SessionMiddleware)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(UnhandledExceptionMiddleware)
    register_error_handlers(app)

    @app.get("/", tags=[INTERNAL_TAG])
    async def read_root():
        return {"message": "Welcome to the Generic Dataset Analysis API"}

    app.include_router(analytics_router)
    app.include_router(charts_router)
    app.include_router(datasets_router)
    app.include_router(filters_router)
    app.include_router(tables_router)

    # Wire FastApiMCP after all routers so every business route is exposed
    # as an MCP tool (other than routes tagged `internal`, which are excluded).
    # Connect to this MCP by default with (in pydantic ai for example):
    #   server = MCPServerHTTP(url='http://localhost:3333/mcp')
    #   agent = Agent('openai:gpt-4.1-mini', mcp_servers=[server])
    # See chat_agent.py.
    mcp = FastApiMCP(
        app,
        name="Generic dataset analysis MCP server",
        description="MCP server for generic dataset analysis API - works with any CSV dataset",
        # Maintenance and loading routes are for the Flask backend, not the agent.
        exclude_tags=[INTERNAL_TAG],
        # Forward session ID so MCP tool calls hit the right DataFrame, and the
        # preview header so admin-page tool previews stay in their sandbox session.
        headers=["authorization", "x-session-id", PREVIEW_HEADER],
    )
    mcp.mount()
    _guard_mcp_stream_route(app)
    # Exposed so tests and tooling can inspect the tool catalog without a live MCP connection.
    app.state.mcp = mcp

    return app


# Module-level singleton instance. Preserves the legacy import path
# (`from mcp_server.app import app`) and the `data_analysis_mcp.py` shim
# contract (which re-exports this symbol so existing callers in
# tests/conftest.py and tests/contract/test_mcp_parquet.py keep working).
app = create_app()
