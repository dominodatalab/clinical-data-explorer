import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import mcp_server.session as session_module
from mcp_server.app import create_app


def test_unhandled_exception_returns_json_500(monkeypatch):
    monkeypatch.setattr(session_module, "get_current_user", lambda: {"id": "test-error-middleware"})
    session_module._current_user_id.set(None)
    app = create_app()

    @app.get("/test-unhandled-error")
    async def test_unhandled_error():
        raise RuntimeError("boom")

    client = TestClient(app)

    response = client.get("/test-unhandled-error")

    assert response.status_code == 500
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"detail": "boom"}


def test_http_exception_preserves_status_and_detail(monkeypatch):
    monkeypatch.setattr(session_module, "get_current_user", lambda: {"id": "test-http-exception"})
    session_module._current_user_id.set(None)
    app = create_app()

    @app.get("/test-http-exception")
    async def test_http_exception():
        raise HTTPException(status_code=418, detail="short and stout")

    client = TestClient(app)

    response = client.get("/test-http-exception")

    assert response.status_code == 418
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"detail": "short and stout"}


def _stream_then_return_none_app(wrap):
    """What fastapi_mcp's SSE endpoint does: write a stream to the raw ASGI `send`,
    stop without a final chunk (the client went away), then return None."""
    from fastapi import FastAPI, Request
    from starlette.middleware.base import BaseHTTPMiddleware

    from mcp_server.app import drop_response_after_stream

    app = FastAPI()

    class PassThrough(BaseHTTPMiddleware):  # stands in for SessionMiddleware
        async def dispatch(self, request, call_next):
            return await call_next(request)

    app.add_middleware(PassThrough)

    @app.get("/stream")
    async def stream(request: Request):
        await request._send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await request._send({"type": "http.response.body", "body": b"event: endpoint\ndata: /messages/\n\n", "more_body": True})
        return None

    if wrap:
        route = next(r for r in app.router.routes if getattr(r, "path", None) == "/stream")
        route.app = drop_response_after_stream(route.app)
    return app


def test_stream_route_without_the_guard_reproduces_the_assertion():
    client = TestClient(_stream_then_return_none_app(wrap=False))

    with pytest.raises(AssertionError, match="Unexpected message"):
        client.get("/stream")


def test_stream_route_with_the_guard_drops_the_trailing_null_response():
    client = TestClient(_stream_then_return_none_app(wrap=True))

    response = client.get("/stream")

    assert response.status_code == 200
    assert response.text == "event: endpoint\ndata: /messages/\n\n"


def test_create_app_guards_the_mcp_event_stream_route(monkeypatch):
    monkeypatch.setattr(session_module, "get_current_user", lambda: {"id": "test-guard"})
    app = create_app()

    route = next(
        r for r in app.router.routes
        if getattr(r, "path", None) == "/mcp" and "GET" in (getattr(r, "methods", None) or ())
    )

    assert route.app.__qualname__ == "drop_response_after_stream.<locals>.wrapped"
