from flask import Flask

from backend import config
import backend.session as backend_session


def _create_test_app():
    app = Flask(__name__)
    app.secret_key = "test-secret"
    return app


def test_mcp_get_applies_default_timeout_and_auth_header(monkeypatch):
    app = _create_test_app()
    captured = []
    response = object()

    def fake_get(*args, **kwargs):
        captured.append((args, kwargs))
        return response

    monkeypatch.setattr(config, "MCP_SERVER_URL", "http://mcp.example")
    monkeypatch.setattr(config, "MCP_REQUEST_TIMEOUT_SECONDS", 42)
    monkeypatch.setattr(backend_session.requests, "get", fake_get)
    monkeypatch.setattr(backend_session, "get_passthrough_token", lambda: "tok-123")

    with app.test_request_context("/"):
        result = backend_session.mcp_get("/dataset/data", params={"limit": "10"})

    assert result is response
    assert captured == [
        (
            ("http://mcp.example/dataset/data",),
            {
                "headers": {"Authorization": "Bearer tok-123"},
                "params": {"limit": "10"},
                "timeout": 42,
            },
        )
    ]


def test_mcp_post_allows_explicit_timeout_override(monkeypatch):
    captured = []
    response = object()

    def fake_post(*args, **kwargs):
        captured.append((args, kwargs))
        return response

    monkeypatch.setattr(config, "MCP_SERVER_URL", "http://mcp.example")
    monkeypatch.setattr(config, "MCP_REQUEST_TIMEOUT_SECONDS", 42)
    monkeypatch.setattr(backend_session.requests, "post", fake_post)
    monkeypatch.setattr(backend_session, "get_passthrough_token", lambda: "tok-123")

    result = backend_session.mcp_post(
        "/table/data",
        session_id="sid-override",
        json={"page": 1},
        headers={"X-Trace-Id": "trace-1"},
        timeout=7,
    )

    assert result is response
    assert captured == [
        (
            ("http://mcp.example/table/data",),
            {
                "headers": {"X-Trace-Id": "trace-1", "Authorization": "Bearer tok-123"},
                "json": {"page": 1},
                "timeout": 7,
            },
        )
    ]


# ===== PER-REQUEST USER IDENTITY (DOM-83006) =====
#
# In production Flask runs under gunicorn's gthread worker, whose thread pool
# serves many requests on the same thread without resetting contextvars or
# thread-locals. These tests run every request on one reused worker thread to
# match that, so identity memoized for longer than one request shows up as
# the second user being given the first user's ID.

from concurrent.futures import ThreadPoolExecutor

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

import backend.routes.chat as chat_routes
import chat_agent_message_cache

_USERS_BY_TOKEN = {"Bearer token-alice": "alice-id", "Bearer token-bob": "bob-id"}


def _fake_get_current_user():
    from flask import request
    return {"id": _USERS_BY_TOKEN[request.headers["Authorization"]]}


def test_get_session_id_is_resolved_per_request_on_a_reused_thread(monkeypatch):
    """One worker resolves the caller's ID for each request as users alternate."""
    app = _create_test_app()
    monkeypatch.setattr(backend_session, "get_current_user", _fake_get_current_user)

    def session_id_for(token):
        with app.test_request_context("/", headers={"Authorization": token}):
            return backend_session.get_session_id()

    with ThreadPoolExecutor(max_workers=1) as one_reused_thread:
        seen = [
            one_reused_thread.submit(session_id_for, token).result()
            for token in ("Bearer token-alice", "Bearer token-bob", "Bearer token-alice")
        ]

    assert seen == ["alice-id", "bob-id", "alice-id"]


def test_get_session_id_looks_up_the_user_once_per_request(monkeypatch):
    """Reading the caller's ID twice in one request makes one Domino user lookup."""
    app = _create_test_app()
    calls = []

    def counting_get_current_user():
        calls.append(1)
        return {"id": "alice-id"}

    monkeypatch.setattr(backend_session, "get_current_user", counting_get_current_user)

    with app.test_request_context("/", headers={"Authorization": "Bearer token-alice"}):
        assert backend_session.get_session_id() == "alice-id"
        assert backend_session.get_session_id() == "alice-id"

    assert len(calls) == 1


def test_chat_history_is_not_served_to_another_user_on_a_reused_thread(monkeypatch):
    """The history route returns a stored transcript to its owner.

    A caller with no saved history gets an empty transcript on the same worker.
    """
    app = _create_test_app()
    app.config["TESTING"] = True
    app.register_blueprint(chat_routes.bp)
    monkeypatch.setattr(backend_session, "get_current_user", _fake_get_current_user)
    chat_agent_message_cache.clear_cache()
    chat_agent_message_cache.add_messages("alice-id", [
        ModelRequest(parts=[UserPromptPart(content="alice question")]),
        ModelResponse(parts=[TextPart(content="alice-only answer")]),
    ])

    def history_for(token):
        response = app.test_client().get("/chat/history", headers={"Authorization": token})
        assert response.status_code == 200
        return response.get_json()["messages"]

    try:
        with ThreadPoolExecutor(max_workers=1) as one_reused_thread:
            alice_history = one_reused_thread.submit(history_for, "Bearer token-alice").result()
            bob_history = one_reused_thread.submit(history_for, "Bearer token-bob").result()
    finally:
        chat_agent_message_cache.clear_cache()

    assert [m["text"] for m in alice_history] == ["alice question", "alice-only answer"]
    assert bob_history == []
