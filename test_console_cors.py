"""CORS for the Hermes desktop/webapp plugin (2026-12-16).

The plugin embeds the console in a SANDBOXED iframe: the frame's document has
an opaque origin, so every fetch the page makes to its own server is treated
as cross-origin and needs Access-Control-Allow-Origin. Without these headers
the page loads inside Hermes but every poll silently fails — a blank console
with a green process.

The console has no auth and no cookies (Zero Trust guards the tunnel), so the
wildcard origin costs nothing. Requests WITHOUT an Origin header (plain
navigation, curl, monitoring) must keep receiving no CORS headers at all.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from glaiss_app import console


def test_opaque_origin_get_gets_wildcard_allowance():
    with TestClient(console.app) as client:
        r = client.get("/", headers={"Origin": "null"})
        assert r.status_code == 200, "the page itself must serve to the frame"
        assert r.headers.get("access-control-allow-origin") == "*"


def test_opaque_origin_post_to_api_is_allowed():
    """The page posts JSON to /api/control/*; the preflight must not 404 —
    CORSMiddleware answers it before routing, so the monitor's presence in
    the app is irrelevant to this test."""
    with TestClient(console.app) as client:
        pre = client.options(
            "/api/control/load",
            headers={"Origin": "null", "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "content-type"},
        )
        assert pre.status_code == 200
        assert pre.headers.get("access-control-allow-origin") == "*"


def test_requests_without_origin_get_no_cors_headers():
    with TestClient(console.app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "access-control-allow-origin" not in r.headers
