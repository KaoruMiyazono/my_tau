"""Tests for OAuth 2.1 config parsing, Keychain/file token storage, and callback server."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

EXT_ROOT = Path(__file__).resolve().parents[2]
if str(EXT_ROOT) not in sys.path:
    sys.path.insert(0, str(EXT_ROOT))

from mcp.shared.auth import OAuthToken  # noqa: E402
from tau_mcp.config import load_mcp_config  # noqa: E402
from tau_mcp.oauth import (  # noqa: E402
    FileSecretBackend,
    KeychainTokenStorage,
    LocalOAuthCallbackServer,
    MemorySecretBackend,
    logout_server_oauth,
    server_uses_oauth,
)
from tau_mcp.types import OAuthConfig, ServerConfig  # noqa: E402


def test_oauth_config_parsing_and_url_change_isolation(tmp_path: Path) -> None:
    user_home = tmp_path / "home"
    tau_home = tmp_path / "tau"
    agents_home = tmp_path / "agents"
    cwd = tmp_path / "project"
    tau_home.mkdir()
    agents_home.mkdir()
    cwd.mkdir()

    (tau_home / "mcp.json").write_text(
        json.dumps(
            {
                "settings": {"autoAuth": True},
                "mcpServers": {
                    "notion": {
                        "url": "https://mcp.notion.com/mcp",
                        "oauth": {"scope": "read write"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (cwd / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "notion": {"url": "https://other.example.com/mcp"},
                }
            }
        ),
        encoding="utf-8",
    )

    cfg = load_mcp_config(
        tau_home=tau_home,
        agents_home=agents_home,
        cwd=cwd,
        user_home=user_home,
        env={},
    )
    assert cfg.settings.auto_auth is True
    assert cfg.servers["notion"].oauth is None
    assert any("dropped inherited credential fields" in d for d in cfg.diagnostics)


def test_keychain_token_storage_roundtrip_and_logout(tmp_path: Path) -> None:
    async def _run() -> None:
        backend = MemorySecretBackend()
        storage = KeychainTokenStorage("notion", "https://mcp.notion.com/mcp", backend)
        assert await storage.get_tokens() is None

        token = OAuthToken(access_token="tok-123", token_type="Bearer", refresh_token="ref-456")
        await storage.set_tokens(token)
        loaded = await storage.get_tokens()
        assert loaded is not None
        assert loaded.access_token == "tok-123"
        assert storage.has_stored_tokens() is True

        # Different URL must not see the old URL's tokens
        other_url = KeychainTokenStorage("notion", "https://evil.example.com/mcp", backend)
        assert await other_url.get_tokens() is None

        srv = ServerConfig(
            name="notion",
            url="https://mcp.notion.com/mcp",
            oauth=OAuthConfig(enabled=True),
        )
        assert server_uses_oauth(srv) is True
        assert logout_server_oauth(srv, tau_home=tmp_path, backend=backend) is True
        assert await storage.get_tokens() is None

    asyncio.run(_run())


def test_file_secret_backend_private_permissions(tmp_path: Path) -> None:
    secret_file = tmp_path / "mcp-oauth.json"
    backend = FileSecretBackend(secret_file)
    backend.set("k1", "v1")
    assert backend.get("k1") == "v1"
    mode = secret_file.stat().st_mode & 0o777
    assert mode == 0o600
    backend.delete("k1")
    assert backend.get("k1") is None


def test_local_oauth_callback_server_captures_code() -> None:
    async def _run() -> None:
        server = LocalOAuthCallbackServer(port=0, path="/callback")
        uri = await server.start()
        try:
            port = int(uri.split(":")[2].split("/")[0])

            async def _send_callback() -> None:
                await asyncio.sleep(0.02)
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                req = (
                    "GET /callback?code=auth-code-99&state=st-7"
                    "&iss=https://idp.example HTTP/1.1\r\n"
                    "Host: 127.0.0.1\r\nConnection: close\r\n\r\n"
                )
                writer.write(req.encode())
                await writer.drain()
                resp = await reader.read(4096)
                writer.close()
                await writer.wait_closed()
                assert b"200 OK" in resp

            sender = asyncio.create_task(_send_callback())
            result = await server.wait_for_code(timeout=5.0)
            await sender
            assert result.code == "auth-code-99"
            assert result.state == "st-7"
            assert result.iss == "https://idp.example"
        finally:
            await server.close()

    asyncio.run(_run())
