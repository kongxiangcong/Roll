"""Keep ordinary test runs local, including workbench background threads."""
import ipaddress
import socket

import pytest


@pytest.fixture(autouse=True)
def offline_host(monkeypatch):
    monkeypatch.setenv("ROLL_ENV", "test")
    monkeypatch.setenv("PYTHONUTF8", "1")
    original_lookup = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    attempts = []

    def require_local(host):
        if isinstance(host, bytes):
            host = host.decode("ascii")
        if host in (None, "", "localhost"):
            return
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            attempts.append(host)
            raise AssertionError(f"测试禁止出站网络访问：{host}")

    def lookup(host, *args, **kwargs):
        require_local(host)
        return original_lookup(host, *args, **kwargs)

    def guard(method):
        def checked(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                require_local(address[0])
            return method(sock, address)
        return checked

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", guard(original_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(original_connect_ex))
    return attempts
