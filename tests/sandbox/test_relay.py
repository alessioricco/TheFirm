"""The relay that lets sandboxed Certo reach the model server on Linux
(firm.sandbox.relay): inside the sandbox Certo has no network, only its own
loopback; a relay there listens on the model's port and forwards to a Unix
socket in Certo's temporary folder, and a relay outside forwards that socket
to the real model server.

Run in a subprocess, on loopback only: the test suite's socket guard forbids
connections in the test process itself.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

from firm.sandbox.relay import parse_address

CHAIN = textwrap.dedent(
    """
    import asyncio, sys
    from firm.sandbox.relay import relay

    async def main(sock):
        async def model(reader, writer):  # stands in for Ollama: echoes, upper-cased
            while data := await reader.read(65536):
                writer.write(data.upper()); await writer.drain()
            writer.close()
        server = await asyncio.start_server(model, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        outside = await relay(("unix", sock), ("tcp", "127.0.0.1", port))   # socket -> model
        inside = await relay(("tcp", "127.0.0.1", 0), ("unix", sock))       # Certo's port -> socket
        inside_port = inside.sockets[0].getsockname()[1]
        payload = b"x" * 200_000 + b"end"
        for _ in range(3):  # several connections, each relayed both ways
            r, w = await asyncio.open_connection("127.0.0.1", inside_port)
            w.write(payload); await w.drain(); w.write_eof()
            got = await r.read()
            assert got == payload.upper(), len(got)
            w.close()
        print("ok")

    asyncio.run(asyncio.wait_for(main(sys.argv[1]), 30))
    """
)


def test_a_request_crosses_both_relays_and_comes_back() -> None:
    short = Path(tempfile.mkdtemp(dir="/tmp", prefix="relay-"))  # Unix socket paths are short
    sock = short / "model.sock"
    r = subprocess.run(
        [sys.executable, "-c", CHAIN, str(sock)], capture_output=True, text=True, timeout=60
    )
    shutil.rmtree(short, ignore_errors=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "ok"


def test_addresses() -> None:
    assert parse_address("tcp:127.0.0.1:11434") == ("tcp", "127.0.0.1", 11434)
    assert parse_address("unix:/tmp/x/model.sock") == ("unix", "/tmp/x/model.sock")
    for bad in ("127.0.0.1:11434", "tcp:host", "tcp:host:port", "unix:", "udp:1.2.3.4:5"):
        with pytest.raises(ValueError):
            parse_address(bad)
