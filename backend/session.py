"""Per-request user identity + MCP HTTP helpers.

The "session ID" is the Domino user ID of whoever is making the current
request, resolved from the visiting user's Bearer token via
`/api/users/v1/self`. It keys per-user state in this process, such as chat
history. MCP requests forward the same Bearer token, and the MCP server
resolves the user ID itself.

The helpers (`get_session_id`, `mcp_get`, `mcp_post`) read `flask.g` /
`flask.request` at call time, so they only work inside a Flask request
context.
"""
from flask import g
import requests

from backend.auth import get_passthrough_token
from backend import config
from backend.services.httpclient import get_current_user


def get_session_id():
    """Return the Domino user ID of the user making the current request.

    The ID is memoized on `flask.g`, which lives for exactly one request.
    Never memoize it in a module-level ContextVar or thread-local: gunicorn's
    gthread workers reuse threads across requests without resetting either,
    so the first user served by a thread would be returned for every later
    request on that thread, leaking their chat history to other users
    (DOM-83006).
    """
    user_id = g.get('current_user_id')

    if not user_id:
        user_id = get_current_user()['id']
        g.current_user_id = user_id

    return user_id


def mcp_get(path, session_id=None, **kwargs):
    """GET request to MCP server, authenticated as the current user."""
    headers = dict(kwargs.pop('headers', None) or {})
    headers['Authorization'] = f'Bearer {get_passthrough_token()}'
    kwargs.setdefault('timeout', config.MCP_REQUEST_TIMEOUT_SECONDS)
    return requests.get(f"{config.MCP_SERVER_URL}{path}", headers=headers, **kwargs)


def mcp_post(path, session_id=None, **kwargs):
    """POST request to MCP server, authenticated as the current user."""
    headers = dict(kwargs.pop('headers', None) or {})
    headers['Authorization'] = f'Bearer {get_passthrough_token()}'
    kwargs.setdefault('timeout', config.MCP_REQUEST_TIMEOUT_SECONDS)
    return requests.post(f"{config.MCP_SERVER_URL}{path}", headers=headers, **kwargs)
