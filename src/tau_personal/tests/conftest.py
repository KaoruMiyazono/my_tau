"""All personal frontend tests are offline and use disposable state roots."""

import socket

import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def deny_external_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Live network is forbidden in personal frontend tests")

    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
