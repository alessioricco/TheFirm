"""Who may reach the dashboard when it is served on the home network.

`firm dashboard serve --home-network` listens on every IPv4 address of the
machine (never IPv6: home machines often have public IPv6 addresses). This
wrapper then answers only

- clients on a private or loopback address, so a port forwarded by mistake on
  the router stays shut;
- requests made to this machine's own name (`<host>`, `<host>.local`,
  `localhost`) or to a private IP address, so a website can't point its own
  name at this machine (DNS rebinding).

It comes before the login token, never instead of it.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any


def local_name() -> str:
    """This machine's name on the home network (mDNS), e.g. `myhost.local`."""
    return socket.gethostname().split(".")[0].lower() + ".local"


def _private(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.version == 4 and (ip.is_private or ip.is_loopback) and not ip.is_unspecified


def host_allowed(header: str) -> bool:
    name = header.rsplit(":", 1)[0].lower() if ":" in header else header.lower()
    mine = local_name()
    return name in {"localhost", mine, mine.removesuffix(".local")} or _private(name)


def same_origin(origin: str | None, host: str | None) -> bool:
    """Browsers send Origin with a WebSocket and the cookie doesn't depend on the
    port: without this, a page on another port of this machine could listen in."""
    return origin is None or origin.split("://", 1)[-1].lower() == (host or "").lower()


class HomeNetworkOnly:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            client = (scope.get("client") or ("",))[0]
            hosts = [v.decode("latin-1") for k, v in scope["headers"] if k == b"host"]
            if not (_private(client) and len(hosts) == 1 and host_allowed(hosts[0])):
                await self._refuse(scope["type"], send)
                return
        await self.app(scope, receive, send)

    async def _refuse(self, kind: str, send: Any) -> None:
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 4403})
            return
        headers = [(b"content-type", b"text/plain"), (b"content-length", b"9")]
        await send({"type": "http.response.start", "status": 403, "headers": headers})
        await send({"type": "http.response.body", "body": b"forbidden"})
