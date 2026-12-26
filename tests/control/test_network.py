"""The dashboard on the home network: who is answered, before any login."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from firm.control import network
from firm.control.api import COOKIE, create_app, load_or_create_token
from firm.control.cli import main
from verify_helpers import REPO


@pytest.fixture(autouse=True)
def named(monkeypatch):
    monkeypatch.setattr(network.socket, "gethostname", lambda: "Firmbox")


@pytest.fixture
def app(tmp_path):
    return create_app(
        config_root=REPO / "config",
        data_root=tmp_path / "data",
        state_root=tmp_path / "state",
        poll_seconds=0.05,
    )


def _get(app, client: str, host: str) -> int:
    c = TestClient(network.HomeNetworkOnly(app), client=(client, 1))
    return c.get("/api/paper", headers={"host": host}).status_code


@pytest.mark.parametrize(
    ("client", "host", "status"),
    [
        ("192.168.1.20", "firmbox.local:8765", 401),  # answered: now log in
        ("10.0.0.5", "FIRMBOX.local", 401),
        ("127.0.0.1", "localhost:8765", 401),
        ("192.168.1.20", "192.168.1.2:8765", 401),
        ("8.8.8.8", "firmbox.local:8765", 403),  # from the internet
        ("2a02::1", "firmbox.local:8765", 403),
        ("192.168.1.20", "evil.example:8765", 403),  # DNS rebinding
        ("192.168.1.20", "8.8.8.8:8765", 403),
        ("192.168.1.20", "", 403),
    ],
)
def test_only_the_home_network_is_answered(app, client, host, status) -> None:
    assert _get(app, client, host) == status


def test_the_login_works_under_the_machines_name(app, tmp_path) -> None:
    key = load_or_create_token(tmp_path / "state")
    c = TestClient(
        network.HomeNetworkOnly(app),
        client=("192.168.1.20", 1),
        base_url="http://firmbox.local:8765",
    )
    assert c.get("/").status_code == 401
    assert c.get("/login", params={"token": key}).status_code == 200
    assert c.get("/api/paper").status_code == 200


def test_a_page_on_another_port_cannot_listen_in(app, tmp_path) -> None:
    key = load_or_create_token(tmp_path / "state")
    c = TestClient(network.HomeNetworkOnly(app), client=("192.168.1.20", 1))
    base = {"host": "firmbox.local:8765", "cookie": f"{COOKIE}={key}"}
    with c.websocket_connect("/api/live", headers=base | {"origin": "http://firmbox.local:8765"}):
        pass  # the dashboard's own page
    other = base | {"origin": "http://firmbox.local:8791"}
    with pytest.raises(WebSocketDisconnect), c.websocket_connect("/api/live", headers=other):
        pass
    outside = TestClient(network.HomeNetworkOnly(app), client=("8.8.8.8", 1))
    with pytest.raises(WebSocketDisconnect), outside.websocket_connect("/api/live", headers=base):
        pass


def test_serve_opens_up_only_when_asked(tmp_path, monkeypatch, capsys) -> None:
    import uvicorn

    ran = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: ran.update(kw, app=app))
    base = ["dashboard", "serve", "--config", str(REPO / "config"), "--state-root", str(tmp_path)]
    base += ["--root", str(tmp_path / "data"), "--port", "8765"]
    assert main(base) == 0 and ran["host"] == "127.0.0.1"
    assert not isinstance(ran["app"], network.HomeNetworkOnly)
    assert main([*base, "--home-network"]) == 0
    assert ran["host"] == "0.0.0.0" and isinstance(ran["app"], network.HomeNetworkOnly)
    assert ran["proxy_headers"] is False  # a header can't claim another address
    assert "firmbox.local:8765" in capsys.readouterr().out


def test_the_link_for_other_machines(tmp_path, capsys) -> None:
    argv = ["dashboard", "url", "--state-root", str(tmp_path), "--port", "8765", "--home-network"]
    assert main(argv) == 0
    out = capsys.readouterr().out.strip()
    assert out == f"http://firmbox.local:8765/login?token={load_or_create_token(tmp_path)}"
