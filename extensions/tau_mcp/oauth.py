"""OAuth 2.1 client flow, local callback server, and OS Keychain token storage for tau_mcp."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

from .types import ServerConfig

KEYRING_SERVICE = "tau-mcp-oauth"
DEFAULT_CALLBACK_TIMEOUT_SECONDS = 180.0


class SecretBackend(Protocol):
    """Pluggable secret storage backend (OS Keychain, private file, or in-memory)."""

    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str) -> None: ...

    def delete(self, key: str) -> None: ...


class MemorySecretBackend:
    """In-memory secret backend for deterministic offline tests."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> None:
        self._data[key] = value

    def delete(self, key: str) -> None:
        self._data.pop(key, None)


class FileSecretBackend:
    """Fallback private JSON file (0o600) when OS keyring is unavailable."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def _read_all(self) -> dict[str, str]:
        if not self._path.is_file():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}

    def _write_all(self, data: dict[str, str]) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2, sort_keys=True))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)

    def get(self, key: str) -> str | None:
        return self._read_all().get(key)

    def set(self, key: str, value: str) -> None:
        data = self._read_all()
        data[key] = value
        self._write_all(data)

    def delete(self, key: str) -> None:
        data = self._read_all()
        if key in data:
            del data[key]
            self._write_all(data)


class KeyringSecretBackend:
    """OS Keychain storage backed by ``keyring`` with graceful private-file fallback."""

    def __init__(self, fallback_path: Path, service: str = KEYRING_SERVICE) -> None:
        self._service = service
        self._fallback = FileSecretBackend(fallback_path)

    def _use_keyring(self) -> Any | None:
        try:
            import keyring

            return keyring
        except Exception:
            return None

    def get(self, key: str) -> str | None:
        kr = self._use_keyring()
        if kr is not None:
            try:
                value = kr.get_password(self._service, key)
                if isinstance(value, str):
                    return value
            except Exception:
                pass
        return self._fallback.get(key)

    def set(self, key: str, value: str) -> None:
        kr = self._use_keyring()
        if kr is not None:
            try:
                kr.set_password(self._service, key, value)
                return
            except Exception:
                pass
        self._fallback.set(key, value)

    def delete(self, key: str) -> None:
        kr = self._use_keyring()
        if kr is not None:
            with contextlib.suppress(Exception):
                kr.delete_password(self._service, key)
        self._fallback.delete(key)


def _server_storage_key(server_name: str, server_url: str, suffix: str) -> str:
    digest = hashlib.sha256(f"{server_name}\0{server_url}".encode()).hexdigest()[:24]
    return f"{server_name}:{digest}:{suffix}"


class KeychainTokenStorage:
    """Implements ``mcp.client.auth.TokenStorage`` on top of OS Keychain."""

    def __init__(
        self,
        server_name: str,
        server_url: str,
        backend: SecretBackend,
    ) -> None:
        self._tokens_key = _server_storage_key(server_name, server_url, "tokens")
        self._client_key = _server_storage_key(server_name, server_url, "client")
        self._backend = backend

    async def get_tokens(self) -> Any:
        from mcp.shared.auth import OAuthToken

        raw = self._backend.get(self._tokens_key)
        if not raw:
            return None
        try:
            return OAuthToken.model_validate_json(raw)
        except Exception:
            return None

    async def set_tokens(self, tokens: Any) -> None:
        self._backend.set(self._tokens_key, tokens.model_dump_json())

    async def get_client_info(self) -> Any:
        from mcp.shared.auth import OAuthClientInformationFull

        raw = self._backend.get(self._client_key)
        if not raw:
            return None
        try:
            return OAuthClientInformationFull.model_validate_json(raw)
        except Exception:
            return None

    async def set_client_info(self, client_info: Any) -> None:
        self._backend.set(self._client_key, client_info.model_dump_json())

    def has_stored_tokens(self) -> bool:
        return bool(self._backend.get(self._tokens_key))

    def clear(self) -> None:
        self._backend.delete(self._tokens_key)
        self._backend.delete(self._client_key)


class LocalOAuthCallbackServer:
    """Ephemeral 127.0.0.1 HTTP server that captures one OAuth 2.1 redirect callback."""

    def __init__(self, *, port: int = 0, path: str = "/callback") -> None:
        self._requested_port = port
        self._path = path if path.startswith("/") else f"/{path}"
        self._server: asyncio.AbstractServer | None = None
        self._future: asyncio.Future[tuple[str, str | None, str | None]] | None = None
        self._bound_port: int = port

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self._bound_port}{self._path}"

    async def start(self) -> str:
        loop = asyncio.get_running_loop()
        self._future = loop.create_future()
        self._server = await asyncio.start_server(
            self._handle_client,
            host="127.0.0.1",
            port=self._requested_port,
        )
        sockets = self._server.sockets
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        return self.redirect_uri

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            parts = request_line.decode("utf-8", errors="replace").split()
            target = parts[1] if len(parts) >= 2 else "/"
            parsed = urlparse(target)
            query = parse_qs(parsed.query)

            if parsed.path != self._path:
                body = b"Not Found"
                writer.write(
                    b"HTTP/1.1 404 Not Found\r\nContent-Type: text/plain\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
                return

            def _first(key: str) -> str | None:
                vals = query.get(key)
                return vals[0] if vals else None

            error = _first("error")
            code = _first("code")
            state = _first("state")
            iss = _first("iss")

            if error:
                desc = _first("error_description") or error
                body = f"<html><body><h3>OAuth failed: {desc}</h3></body></html>".encode()
                if self._future is not None and not self._future.done():
                    self._future.set_exception(RuntimeError(f"OAuth authorization error: {desc}"))
            elif code:
                body = (
                    b"<html><body><h3>Authorization complete.</h3>"
                    b"<p>You can close this tab and return to Tau.</p></body></html>"
                )
                if self._future is not None and not self._future.done():
                    self._future.set_result((code, state, iss))
            else:
                body = b"<html><body><h3>Missing authorization code.</h3></body></html>"

            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def wait_for_code(
        self,
        *,
        timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS,
    ) -> Any:
        from mcp.client.auth import AuthorizationCodeResult

        if self._future is None:
            raise RuntimeError("Callback server has not been started")
        code, state, iss = await asyncio.wait_for(self._future, timeout=timeout)
        return AuthorizationCodeResult(code=code, state=state, iss=iss)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None


def default_secret_backend(tau_home: Path) -> SecretBackend:
    """Return the default OS Keychain backend with private-file fallback."""
    return KeyringSecretBackend(tau_home / "mcp-oauth.json")


def server_uses_oauth(server: ServerConfig) -> bool:
    """Return True when ``server`` is configured for OAuth 2.1."""
    return bool(server.url and server.oauth is not None and server.oauth.enabled)


def build_oauth_provider(
    server: ServerConfig,
    *,
    tau_home: Path,
    backend: SecretBackend | None = None,
    interactive: bool = True,
    open_browser: Callable[[str], Any] = webbrowser.open,
    notify_fn: Callable[[str], None] | None = None,
    callback_timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS,
) -> tuple[Any, KeychainTokenStorage]:
    """Construct an ``mcp.client.auth.OAuthClientProvider`` backed by OS Keychain."""
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientMetadata

    if not server.url:
        raise ValueError(f"OAuth requires an HTTP/SSE URL on server '{server.name}'")

    effective_backend = backend or default_secret_backend(tau_home)
    storage = KeychainTokenStorage(server.name, server.url, effective_backend)

    # Parse optional explicit redirect URI port/path; default to ephemeral localhost callback.
    port = 0
    path = "/callback"
    if server.oauth and server.oauth.redirect_uri:
        parsed = urlparse(server.oauth.redirect_uri)
        if parsed.port:
            port = parsed.port
        if parsed.path:
            path = parsed.path

    callback_server = LocalOAuthCallbackServer(port=port, path=path)
    redirect_uri_holder: list[str] = [
        server.oauth.redirect_uri
        if server.oauth and server.oauth.redirect_uri
        else f"http://127.0.0.1:{port or 33418}{path}"
    ]

    async def _redirect_handler(auth_url: str) -> None:
        if not interactive:
            raise PermissionError(
                f"MCP server '{server.name}' requires OAuth sign-in. "
                f"Run `/mcp-auth {server.name}` in an interactive session."
            )
        await callback_server.start()
        if notify_fn is not None:
            notify_fn(f"Opening browser for MCP '{server.name}' OAuth sign-in...")
        with contextlib.suppress(Exception):
            open_browser(auth_url)

    async def _callback_handler() -> Any:
        try:
            return await callback_server.wait_for_code(timeout=callback_timeout)
        finally:
            await callback_server.close()

    # Pre-bind port if ephemeral so client_metadata redirect_uris matches actual listener port.
    # For explicit redirect_uri, use it verbatim; otherwise use default localhost callback port.
    if port == 0:
        callback_server = LocalOAuthCallbackServer(port=33418, path=path)
        redirect_uri_holder[0] = f"http://127.0.0.1:33418{path}"

    metadata = OAuthClientMetadata(
        client_name="Tau MCP Adapter",
        redirect_uris=[redirect_uri_holder[0]],  # type: ignore[list-item]
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope=server.oauth.scope if server.oauth else None,
    )
    provider = OAuthClientProvider(
        server_url=server.url,
        client_metadata=metadata,
        storage=storage,
        redirect_handler=_redirect_handler,
        callback_handler=_callback_handler,
    )
    return provider, storage


def logout_server_oauth(
    server: ServerConfig,
    *,
    tau_home: Path,
    backend: SecretBackend | None = None,
) -> bool:
    """Clear stored OAuth tokens and client registration for ``server``."""
    if not server.url:
        return False
    effective_backend = backend or default_secret_backend(tau_home)
    storage = KeychainTokenStorage(server.name, server.url, effective_backend)
    had_tokens = storage.has_stored_tokens()
    storage.clear()
    return had_tokens
