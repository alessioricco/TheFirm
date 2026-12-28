"""The OS sandbox Certo's MCP server runs in (owner, 2026-11-19; docs/CERTO.md).

Certo is a guard rail, not a sandbox: its agent runs commands as the user.
So the firm starts `scripts/certo-mcp` inside the operating system's
sandbox, with these rules (found by running Certo in it, and kept as tight
as Certo allows):

- **Network**: out only to the model server's port (the DGX's Ollama),
  plus name lookup. No other internet: no PyPI, no web. (Seatbelt filters
  by port, not by host.)
- **Writes**: only the Certo workspace, a private temporary folder, the
  terminal devices Certo's agent opens, and `~/.openhands` (the state of
  the agent engine Certo uses).
- **Reads**: the home folder, the repository and the stores are hidden,
  except what Certo needs to run: the workspace, Certo's install and its
  settings (`~/.config/certo`), the launcher and its settings file, the
  firm's Python packages (each project's environment reuses them, so
  nothing is downloaded), and the names (not the contents) of the folders
  above the workspace, which Certo looks up.

macOS: Seatbelt (`sandbox-exec`), which filters by port. Linux:
bubblewrap, which can't open one port, so Certo gets no network at all (its
own loopback only) and reaches the model server through two relays
(`firm.sandbox.relay`): one inside, listening on 127.0.0.1:<model port>, one
outside, from a Unix socket in Certo's temporary folder to the model server.
The launcher points Certo at the inside one (`FIRM_CERTO_MODEL_URL`).
Anywhere else, or where the sandbox doesn't work, Certo is not started.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path


class CertoSandboxError(RuntimeError):
    """Certo can't be sandboxed here: nothing is started."""


@dataclass(frozen=True)
class CertoSandbox:
    workspace: Path  # Certo's projects folder and root
    tmp: Path  # its private temporary folder
    model_port: int  # the model server's port (Ollama: 11434)
    hidden: tuple[Path, ...]  # the repo, the data store, the state: unreadable
    readable: tuple[Path, ...]  # Certo's install, the firm's packages, the launcher, ...
    writable: tuple[Path, ...] = field(default_factory=tuple)  # extra writable folders
    model_host: str = "127.0.0.1"  # Linux: where the outside relay reaches the model server
    # more model servers, (host, port) each, e.g. the fast server next to Ollama
    # (owner, 2026-12-18): one more open port (macOS) or relay pair (Linux) each
    extra_models: tuple[tuple[str, int], ...] = ()

    def servers(self) -> tuple[tuple[str, int], ...]:
        return ((self.model_host, int(self.model_port)), *self.extra_models)


EXTRA_MODELS = "FIRM_CERTO_EXTRA_MODEL_URLS"


def extra_model_servers(settings: Mapping[str, str]) -> tuple[tuple[str, int], ...]:
    """The extra model servers Certo may reach, from one explicit setting (a comma
    list of URLs, each with its port): never inferred from Certo's own models
    file, which may list cloud servers."""
    from urllib.parse import urlparse

    out = []
    for raw in (settings.get(EXTRA_MODELS) or "").split(","):
        url = raw.strip()
        if not url:
            continue
        try:
            parsed = urlparse(url)
            port = parsed.port
        except ValueError:
            port = None
        if parsed.scheme != "http" or not parsed.hostname or port is None:
            raise ValueError(f"{EXTRA_MODELS}: {url!r} needs http://<host>:<port>")
        out.append((parsed.hostname, port))
    return tuple(out)


def _real(p: Path | str) -> str:
    return os.path.realpath(p)


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def seatbelt_profile(box: CertoSandbox, home: Path | None = None) -> str:
    home_dir = _real(home or Path.home())
    ws, tmp = _real(box.workspace), _real(box.tmp)
    hidden = sorted({home_dir, *(_real(p) for p in box.hidden)})
    readable = sorted({ws, tmp, *(_real(p) for p in box.readable)})
    writable = sorted({ws, tmp, *(_real(p) for p in box.writable)})
    # the folders above the workspace, up to the home folder: names only
    above, d = [], ws
    while True:
        d = os.path.dirname(d)
        above.append(d)
        if d in (home_dir, "/") or not d.startswith(home_dir):
            break

    def subpaths(ps: Sequence[str]) -> str:
        return " ".join(f"(subpath {_q(p)})" for p in ps)

    mdns = '(remote unix-socket (path-literal "/private/var/run/mDNSResponder"))'
    devices = '(literal "/dev/null") (literal "/dev/tty") (subpath "/dev/fd")'
    ptys = '(literal "/dev/ptmx") (regex #"^/dev/ttys[0-9]+$")'
    names_only = " ".join(f"(literal {_q(a)})" for a in above)
    return "\n".join(
        [
            "(version 1)",
            "(allow default)",
            "(deny network*)",
            *(f'(allow network-outbound (remote ip "*:{int(p)}"))' for _h, p in box.servers()),
            f"(allow network-outbound {mdns})",
            f"(allow network* (remote unix-socket (subpath {_q(tmp)})))",
            f"(allow network* (local unix-socket (subpath {_q(tmp)})))",
            "(deny file-write*)",
            f"(allow file-write* {subpaths(writable)} {devices})",
            f"(allow file-read* file-write* file-ioctl {ptys})",
            f"(deny file-read-data {subpaths(hidden)})",
            f"(allow file-read-data {subpaths(readable)})",
            f"(allow file-read-data {names_only})",
            "",
        ]
    )


SOCKET = "model.sock"  # in the box's temporary folder: the relays' meeting point


def _links(path: str) -> list[tuple[str, str]]:
    """Every symlink met while resolving `path`, component by component:
    (link, its target as written). uv's interpreters sit behind such chains."""
    out: list[tuple[str, str]] = []
    todo, done = [os.path.abspath(path)], set()
    while todo and len(done) < 64:
        p = todo.pop()
        parts = Path(p).parts
        cur = parts[0]
        for i, part in enumerate(parts[1:], start=1):
            nxt = os.path.join(cur, part)
            if os.path.islink(nxt) and nxt not in done:
                done.add(nxt)
                target = os.readlink(nxt)
                out.append((nxt, target))
                rest = os.path.join(os.path.dirname(nxt), target, *parts[i + 1 :])
                todo.append(os.path.normpath(rest))
                break
            cur = nxt
    return out


def _interpreters(box: CertoSandbox) -> list[str]:
    found = [sys.executable]
    for r in box.readable:
        for name in ("bin/python", "bin/python3"):
            if os.path.lexists(Path(r) / name):
                found.append(str(Path(r) / name))
    return found


def bubblewrap_args(box: CertoSandbox, home: Path | None = None) -> list[str]:
    """bubblewrap with every namespace unshared (no network but loopback):
    home and the hidden folders are empty, the readable ones come back read-only,
    the workspace, the temporary folder and the extra writable ones read-write."""
    home_dir = _real(home or Path.home())
    hidden = sorted({home_dir, *(_real(p) for p in box.hidden)}, key=len)
    ws, tmp = _real(box.workspace), _real(box.tmp)
    args = ["bwrap", "--die-with-parent", "--new-session", "--unshare-all"]
    args += ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    args += ["--tmpfs", "/tmp", "--tmpfs", "/run"]  # /run: the host's runtime files
    for h in hidden:
        args += ["--tmpfs", h]
    for r in sorted({_real(p) for p in box.readable}):
        if os.path.exists(r):
            args += ["--ro-bind", r, r]
    for w in sorted({_real(p) for p in box.writable}):
        if os.path.exists(w):
            args += ["--bind", w, w]
    args += ["--bind", ws, ws, "--bind", tmp, tmp]
    # symlinks on the way to an interpreter that a hidden folder took away
    shown = [_real(p) for p in (*box.readable, *box.writable)] + [ws, tmp]

    def under(p: str, roots: Sequence[str]) -> bool:
        return any(p == r or p.startswith(r.rstrip("/") + "/") for r in roots)

    seen: set[str] = set()
    for exe in _interpreters(box):
        for link, target in _links(exe):
            if link in seen or under(link, shown) or not under(link, hidden):
                continue
            seen.add(link)
            args += ["--symlink", target, link]
    for h in hidden:  # empty and read-only, once everything above is mounted
        args += ["--remount-ro", h]
    args += ["--chdir", ws, "--setenv", "TMPDIR", tmp + "/"]
    return args


def _box_json(box: CertoSandbox) -> str:
    def paths(ps: Sequence[Path]) -> list[str]:
        return [str(p) for p in ps]

    return json.dumps(
        {
            "workspace": str(box.workspace),
            "tmp": str(box.tmp),
            "model_port": box.model_port,
            "hidden": paths(box.hidden),
            "readable": paths(box.readable),
            "writable": paths(box.writable),
            "model_host": box.model_host,
            "extra_models": [list(m) for m in box.extra_models],
        }
    )


def _box_from_json(text: str) -> CertoSandbox:
    d = json.loads(text)
    return CertoSandbox(
        workspace=Path(d["workspace"]),
        tmp=Path(d["tmp"]),
        model_port=int(d["model_port"]),
        hidden=tuple(Path(p) for p in d["hidden"]),
        readable=tuple(Path(p) for p in d["readable"]),
        writable=tuple(Path(p) for p in d["writable"]),
        model_host=d["model_host"],
        extra_models=tuple((str(h), int(p)) for h, p in d.get("extra_models", [])),
    )


def certo_command(box: CertoSandbox, launcher: Sequence[str]) -> list[str]:
    """The argv that starts the launcher inside the sandbox (writes the profile)."""
    from firm.sandbox.policy import detect

    backend = detect()
    if sys.platform == "darwin" and backend == "seatbelt":
        Path(box.tmp).mkdir(parents=True, exist_ok=True)
        profile = Path(box.tmp) / "certo.sb"
        profile.write_text(seatbelt_profile(box))
        return ["sandbox-exec", "-f", str(profile), "env", f"TMPDIR={_real(box.tmp)}/", *launcher]
    if sys.platform.startswith("linux") and backend == "bubblewrap":
        Path(box.tmp).mkdir(parents=True, exist_ok=True)
        longest = max((_socket(box, p) for _h, p in box.servers()), key=lambda q: len(str(q)))
        if len(str(longest).encode()) > 100:  # AF_UNIX paths are short
            raise CertoSandboxError(f"Certo's temporary folder path is too long: {box.tmp}")
        spec = Path(box.tmp) / "certo-box.json"
        spec.write_text(_box_json(box))
        return [sys.executable, "-m", "firm.sandbox.certo", str(spec), "--", *launcher]
    raise CertoSandboxError(
        "no working OS sandbox for Certo here (macOS sandbox-exec or Linux bubblewrap): "
        "refusing to start Certo unsandboxed (docs/CERTO.md)"
    )


def _socket(box: CertoSandbox, port: int) -> Path:
    """The relays' meeting point for one model server, in the box's temporary folder."""
    name = SOCKET if port == int(box.model_port) else f"model-{port}.sock"
    return Path(_real(box.tmp)) / name


def _outside_relay(box: CertoSandbox, ready: threading.Event) -> None:
    import asyncio

    from firm.sandbox.relay import relay

    async def serve() -> None:
        servers = []
        for host, port in box.servers():
            sock = _socket(box, port)
            sock.unlink(missing_ok=True)
            servers.append(await relay(("unix", str(sock)), ("tcp", host, port)))
        ready.set()
        await asyncio.gather(*(s.serve_forever() for s in servers))

    asyncio.run(serve())


def inside_relays(box: CertoSandbox, launcher: Sequence[str]) -> list[str]:
    """The command run inside bubblewrap: one relay per model server, each on
    127.0.0.1:<its port> to its socket, chained, then the launcher."""
    cmd = list(launcher)
    for _host, port in reversed(box.servers()):
        cmd = [
            sys.executable, "-I", "-m", "firm.sandbox.relay",
            "--listen", f"tcp:127.0.0.1:{port}", "--to", f"unix:{_socket(box, port)}", "--", *cmd,
        ]  # fmt: skip
    return cmd


def main(argv: Sequence[str] | None = None) -> int:
    """Linux: `python -m firm.sandbox.certo <box.json> -- <launcher...>`. Starts the
    outside relay, then the launcher in bubblewrap behind the inside relay; stdio
    passes straight through (MCP)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3 or args[1] != "--":
        print("usage: python -m firm.sandbox.certo <box.json> -- <launcher...>", file=sys.stderr)
        return 2
    box = _box_from_json(Path(args[0]).read_text())
    launcher = args[2:]
    for w in box.writable:
        Path(w).mkdir(parents=True, exist_ok=True)
    ready = threading.Event()
    threading.Thread(target=_outside_relay, args=(box, ready), daemon=True).start()
    if not ready.wait(10):
        print("firm.sandbox.certo: the model relay didn't start", file=sys.stderr)
        return 1
    port = int(box.model_port)
    env = os.environ | {"FIRM_CERTO_MODEL_URL": f"http://127.0.0.1:{port}"}
    cmd = [*bubblewrap_args(box), "--", *inside_relays(box, launcher)]
    return subprocess.run(cmd, env=env).returncode


if __name__ == "__main__":
    raise SystemExit(main())
