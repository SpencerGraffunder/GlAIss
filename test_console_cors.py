"""CORS for the Hermes desktop/webapp plugin (2026-12-16).

The plugin embeds the console in a SANDBOXED iframe: the frame's document has
an opaque origin, so every fetch the page makes to its own server is treated
as cross-origin and needs Access-Control-Allow-Origin. Without these headers
the page loads inside Hermes but every poll silently fails — a blank console
with a green process.

The fetches use credentials:"include" because behind the Cloudflare tunnel the
page's API calls must carry the Access cookie: a cookie-less API call gets a
302 to the login page (which has no CORS headers), and the sandboxed frame's
default cookie-less cross-origin request is exactly that. Credentialed CORS
forbids the ACAO wildcard, so the server must ECHO the request Origin and say
Access-Control-Allow-Credentials: true — pinned below (the wildcard/credentials
trap is what blanked Spec's tunnel console on day one).

Requests WITHOUT an Origin header (plain navigation, curl, monitoring) must
keep receiving no CORS headers at all.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from glaiss_app import console


def _assert_credential_safe(headers, origin: str) -> None:
    """CORS that works with credentials:'include' — echo, never wildcard."""
    assert headers.get("access-control-allow-origin") == origin
    assert headers.get("access-control-allow-credentials") == "true"


def test_opaque_origin_get_gets_echoed_allowance():
    with TestClient(console.app) as client:
        r = client.get("/", headers={"Origin": "null"})
        assert r.status_code == 200, "the page itself must serve to the frame"
        _assert_credential_safe(r.headers, "null")


def test_real_webapp_origin_is_echoed_verbatim():
    """The plugin's own health fetch comes from the webapp's origin (the
    tunnel hostname in production) — it must be echoed, not wildcarded, or
    the dot reads 'unreachable' with credentials:'include'."""
    origin = "https://hermes.nuclearquads.com"
    with TestClient(console.app) as client:
        r = client.get("/", headers={"Origin": origin})
        assert r.status_code == 200
        _assert_credential_safe(r.headers, origin)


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
        _assert_credential_safe(pre.headers, "null")


def test_requests_without_origin_get_no_cors_headers():
    with TestClient(console.app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "access-control-allow-origin" not in r.headers
