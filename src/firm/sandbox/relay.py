"""A byte relay between a TCP port and a Unix socket (docs/CERTO.md).

On Linux, bubblewrap can unshare the network but can't open one port, so
Certo's sandbox has no network at all, only its own loopback. Two relays
connect it to the model server and nothing else:

    Certo -> 127.0.0.1:<model port> (inside) -> <tmp>/model.sock -> model server (outside)

The socket lives in Certo's private temporary folder, the only path both
sides see. The relay forwards bytes, both ways, one connection at a time per
client; it reads nothing and adds nothing.

    python -m firm.sandbox.relay --listen tcp:127.0.0.1:11434 --to unix:/path/model.sock
    python -m firm.sandbox.relay --listen ... --to ... -- <command...>

With a command after `--`, the port is bound first, the relay goes on in a
child process, and this process becomes the command: it starts only once
the relay is listening.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import socket
from typing import Any

Address = tuple[Any, ...]  # ("tcp", host, port) | ("unix", path)


def parse_address(text: str) -> Address:
    kind, _, rest = text.partition(":")
    if kind == "unix" and rest:
        return ("unix", rest)
    if kind == "tcp":
        host, _, port = rest.rpartition(":")
        if host and port.isdigit():
            return ("tcp", host, int(port))
    raise ValueError(f"not an address: {text!r} (tcp:HOST:PORT or unix:PATH)")


async def _open(target: Address) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if target[0] == "unix":
        return await asyncio.open_unix_connection(target[1])
    return await asyncio.open_connection(target[1], target[2])


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, OSError):
        pass


async def relay(listen: Address, target: Address) -> asyncio.Server:
    """Start relaying; returns the listening server (close it to stop)."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            up_reader, up_writer = await _open(target)
        except OSError:
            writer.close()
            return
        await asyncio.gather(_pump(reader, up_writer), _pump(up_reader, writer))
        for w in (writer, up_writer):
            w.close()
            with contextlib.suppress(ConnectionError, OSError):
                await w.wait_closed()

    if listen[0] == "sock":  # an already listening socket
        if listen[1].family == socket.AF_UNIX:
            return await asyncio.start_unix_server(handle, sock=listen[1])
        return await asyncio.start_server(handle, sock=listen[1])
    if listen[0] == "unix":
        return await asyncio.start_unix_server(handle, listen[1])
    return await asyncio.start_server(handle, listen[1], listen[2])


async def _serve(listen: Address, target: Address, sock: socket.socket | None = None) -> None:
    if sock is None:
        server = await relay(listen, target)
    else:
        server = await relay(("sock", sock), target)
    async with server:
        await server.serve_forever()


def _bind(listen: Address) -> socket.socket:
    if listen[0] == "unix":
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(listen[1])
    else:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((listen[1], listen[2]))
    s.listen(64)
    return s


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "--" in args:
        i = args.index("--")
        args, command = args[:i], args[i + 1 :]
    p = argparse.ArgumentParser(prog="python -m firm.sandbox.relay")
    p.add_argument("--listen", required=True, type=parse_address)
    p.add_argument("--to", required=True, type=parse_address)
    a = p.parse_args(args)
    if not command:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(_serve(a.listen, a.to))
        return 0
    sock = _bind(a.listen)  # listening before the command starts
    if os.fork() == 0:  # the relay: off the command's stdio (MCP speaks there)
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(_serve(a.listen, a.to, sock))
        os._exit(0)
    sock.close()
    os.execvp(command[0], command)  # never returns


if __name__ == "__main__":
    raise SystemExit(main())
