"""
Security tests for monitor server origin and path handling.

Tests CORS origin restriction, DNS-rebinding host guard, and path allow-list
enforcement on the HTTP routes in UnifiedMonitorServer.
"""

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.claude_mpm.services.monitor.server import UnifiedMonitorServer
from src.claude_mpm.services.socketio.server.core import SocketIOServerCore

PORT = 8765
GOOD_HOST = f"127.0.0.1:{PORT}"
GOOD_ORIGIN = f"http://localhost:{PORT}"

# Full dotted paths of register calls made at the bottom of _setup_http_routes()
_P0 = "claude_mpm.services.monitor.config_routes.register_config_routes"
_P1 = "claude_mpm.services.monitor.routes.config_sources.register_source_routes"
_P2 = "claude_mpm.services.config_api.agent_deployment_handler.register_agent_deployment_routes"
_P3 = "claude_mpm.services.config_api.autoconfig_handler.register_autoconfig_routes"
_P4 = "claude_mpm.services.config_api.skill_deployment_handler.register_skill_deployment_routes"


def _build_middlewares(port: int):
    """Return (host_guard, cors_middleware) closures matching _start_async_server logic.

    Why: Tests must use the same middleware logic as production without starting a real server.
    What: Replicates the host-guard and CORS-origin-check closures defined in _start_async_server.
    Test: `test_host_header_dns_rebinding_blocked`, `test_cross_origin_header_absent`
    """
    allowed_hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
    allowed_origins = {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}

    @web.middleware
    async def host_guard(request, handler):
        host = request.headers.get("Host", "")
        if host not in allowed_hosts:
            return web.Response(status=403, text="Forbidden")
        return await handler(request)

    @web.middleware
    async def cors_middleware(request, handler):
        origin = request.headers.get("Origin", "")
        if request.method == "OPTIONS":
            headers = {
                "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, If-None-Match",
            }
            if origin in allowed_origins:
                headers["Access-Control-Allow-Origin"] = origin
            return web.Response(headers=headers)
        response = await handler(request)
        if origin in allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
        return response

    return host_guard, cors_middleware


@pytest.fixture
def server_app(tmp_path, monkeypatch):
    """Build aiohttp app with security middlewares and routes for testing.

    Why: Provides a fully-wired but non-running app for request-level security tests.
    What: Creates UnifiedMonitorServer, sets up middlewares matching _start_async_server,
          calls _setup_http_routes() with tail register calls mocked out.
    Test: used by the `client` fixture below.
    """
    monkeypatch.chdir(tmp_path)

    with patch.object(UnifiedMonitorServer, "start", return_value=True):
        srv = UnifiedMonitorServer(port=PORT)
        srv.logger = MagicMock()
        srv.sio = AsyncMock()
        srv.config_event_handler = MagicMock()
        srv.config_file_watcher = MagicMock()

        host_guard, cors_middleware = _build_middlewares(PORT)
        srv.app = web.Application(middlewares=[host_guard, cors_middleware])

        with patch(_P0), patch(_P1), patch(_P2), patch(_P3), patch(_P4):
            srv._setup_http_routes()

    return srv.app


@pytest.fixture
async def client(server_app):
    """Async aiohttp test client wrapping the secured app."""
    async with TestClient(TestServer(server_app)) as cl:
        yield cl


# ---------------------------------------------------------------------------
# Test 1: Cross-origin header is absent for evil origins
# ---------------------------------------------------------------------------


async def test_cross_origin_header_absent(client, tmp_path):
    """POST /api/file with an evil Origin must not reflect Access-Control-Allow-Origin."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("content")

    resp = await client.post(
        "/api/file",
        json={"path": str(test_file)},
        headers={"Host": GOOD_HOST, "Origin": "http://evil.example.com"},
    )
    assert "Access-Control-Allow-Origin" not in resp.headers


# ---------------------------------------------------------------------------
# Test 2: Localhost origin is reflected
# ---------------------------------------------------------------------------


async def test_localhost_origin_allowed(client, tmp_path):
    """POST /api/file with a localhost Origin must reflect the origin in the response."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("content")

    resp = await client.post(
        "/api/file",
        json={"path": str(test_file)},
        headers={"Host": GOOD_HOST, "Origin": GOOD_ORIGIN},
    )
    assert resp.headers.get("Access-Control-Allow-Origin") == GOOD_ORIGIN


# ---------------------------------------------------------------------------
# Test 3: DNS rebinding blocked via Host header check
# ---------------------------------------------------------------------------


async def test_host_header_dns_rebinding_blocked(client):
    """Any request with a non-localhost Host header must receive HTTP 403."""
    resp = await client.get(
        "/health",
        headers={"Host": "evil.example.com"},
    )
    assert resp.status == 403


async def test_host_header_evil_with_correct_port_blocked(client):
    """Evil domain with correct port number must still receive HTTP 403."""
    resp = await client.get(
        "/health",
        headers={"Host": f"evil.example.com:{PORT}"},
    )
    assert resp.status == 403


# ---------------------------------------------------------------------------
# Test 4: Path outside cwd is rejected
# ---------------------------------------------------------------------------


async def test_path_outside_cwd_rejected(client):
    """POST /api/file with a path outside cwd must receive HTTP 403."""
    with tempfile.TemporaryDirectory() as other_dir:
        outside_file = Path(other_dir) / "secret.txt"
        outside_file.write_text("secret content")

        resp = await client.post(
            "/api/file",
            json={"path": str(outside_file)},
            headers={"Host": GOOD_HOST},
        )
        assert resp.status == 403


# ---------------------------------------------------------------------------
# Test 5: Symlink inside cwd pointing outside cwd is rejected
# ---------------------------------------------------------------------------


async def test_symlink_outside_cwd_rejected(client, tmp_path):
    """POST /api/file with a symlink inside cwd that resolves outside must receive HTTP 403."""
    with tempfile.TemporaryDirectory() as other_dir:
        outside_file = Path(other_dir) / "outside.txt"
        outside_file.write_text("outside content")

        symlink = tmp_path / "link.txt"
        symlink.symlink_to(outside_file)

        resp = await client.post(
            "/api/file",
            json={"path": str(symlink)},
            headers={"Host": GOOD_HOST},
        )
        assert resp.status == 403


# ---------------------------------------------------------------------------
# Test 6: Git path starting with dash is rejected
# ---------------------------------------------------------------------------


async def test_git_path_starting_with_dash_rejected(client):
    """POST /api/git-history with path '-bad-argument' must receive HTTP 400 or 403."""
    resp = await client.post(
        "/api/git-history",
        json={"path": "-bad-argument"},
        headers={"Host": GOOD_HOST},
    )
    assert resp.status in (400, 403)


# ---------------------------------------------------------------------------
# Test: invalid commit hash is rejected in GET /api/file/diff
# ---------------------------------------------------------------------------


async def test_invalid_commit_hash_rejected(client, tmp_path):
    """GET /api/file/diff with commit=--no-pager must receive HTTP 400."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("content")

    resp = await client.get(
        "/api/file/diff",
        params={"path": str(test_file), "commit": "--no-pager"},
        headers={"Host": GOOD_HOST},
    )
    assert resp.status == 400


# ---------------------------------------------------------------------------
# Test 7: socketio.AsyncServer does not use wildcard cors_allowed_origins
# ---------------------------------------------------------------------------


async def test_socketio_allowed_origins_not_wildcard():
    """socketio.AsyncServer must receive a list of localhost origins, not '*'."""
    captured: dict = {}

    def capture_sio_kwargs(**kwargs):
        captured.update(kwargs)
        raise RuntimeError("test-stop-after-capture")

    with (
        patch.object(UnifiedMonitorServer, "start", return_value=True),
        patch(
            "claude_mpm.services.monitor.server.socketio.AsyncServer",
            side_effect=capture_sio_kwargs,
        ),
        patch.object(UnifiedMonitorServer, "_cleanup_async", new_callable=AsyncMock),
    ):
        srv = UnifiedMonitorServer(port=PORT)
        srv.logger = MagicMock()

        with pytest.raises(RuntimeError, match="test-stop-after-capture"):
            await srv._start_async_server()

    assert "cors_allowed_origins" in captured, (
        "cors_allowed_origins kwarg was not passed"
    )
    cors = captured["cors_allowed_origins"]
    assert cors != "*", "cors_allowed_origins must not be wildcard"
    assert isinstance(cors, list), "cors_allowed_origins must be a list"
    assert f"http://localhost:{PORT}" in cors, (
        f"http://localhost:{PORT} must be in cors_allowed_origins"
    )


# ---------------------------------------------------------------------------
# Test: SocketIOServerCore adds host-guard to web.Application
# ---------------------------------------------------------------------------


async def test_socketio_core_host_guard():
    """SocketIOServerCore._start_server must pass a host-guard middleware to web.Application."""
    captured_middlewares: list = []

    def capturing_app(**kwargs):
        captured_middlewares.extend(kwargs.get("middlewares", []))
        raise RuntimeError("test-stop-host-guard")

    with (
        patch(
            "claude_mpm.services.socketio.server.core.socketio.AsyncServer"
        ) as mock_sio_cls,
        patch(
            "claude_mpm.services.socketio.server.core.web.Application",
            side_effect=capturing_app,
        ),
    ):
        mock_sio_cls.return_value = MagicMock()
        srv = SocketIOServerCore(port=PORT)
        srv.logger = MagicMock()

        with pytest.raises(RuntimeError, match="test-stop-host-guard"):
            await srv._start_server()

    assert captured_middlewares, (
        "web.Application must receive at least one middleware (host guard)"
    )

    # Verify the first middleware behaves as a host guard
    host_guard = captured_middlewares[0]

    # Evil host → 403
    mock_request = MagicMock()
    mock_request.headers = {"Host": "evil.example.com"}
    mock_handler = AsyncMock()
    response = await host_guard(mock_request, mock_handler)
    assert response.status == 403, "Evil host must be rejected with 403"
    mock_handler.assert_not_called()

    # Localhost → pass through
    mock_request2 = MagicMock()
    mock_request2.headers = {"Host": f"localhost:{PORT}"}
    ok_response = web.Response(status=200)
    mock_handler2 = AsyncMock(return_value=ok_response)
    response2 = await host_guard(mock_request2, mock_handler2)
    assert response2.status == 200
