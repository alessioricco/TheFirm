"""Certo on another machine, the research floor on this one (owner, 2026-12-12).

Certo's MCP tools report which files a run changed but can't return their
contents, and the firm reads a dossier's strategy from its project folder.
So when Certo runs elsewhere (the DGX, next to the models), the floor talks to
it over SSH and copies each project back after its task: this machine's
private store stays the copy the firm reads.

**The other machine** runs `scripts/certo-host` as the SSH key's forced
command. It accepts three requests, nothing else (`SSH_ORIGINAL_COMMAND`):

- `serve`: Certo's MCP server on stdio, inside the OS sandbox, one at a time
  (the workspace lock);
- `prepare <project>`: make the project folder and its `.venv`;
- `fetch <project>`: the project's files as a tar on stdout, without its
  environment, caches or Certo's checkpoints.

Its settings come from its own `private/certo-mcp.env` (the model server is
local there: `http://127.0.0.1:11434`); its workspace holds Certo's projects
only: no data store, no state, no ledger, no keys.

**This machine**: `SshCertoHost(["ssh", "-T", ..., host], workspace)` prepares
there and collects here; `LocalCertoHost` is the same interface when Certo
runs on this machine.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import sys
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import IO

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
VERBS = {"serve": 0, "prepare": 1, "fetch": 1}  # verb -> number of arguments
SKIP_DIRS = {".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
SKIP_CERTO = {"checkpoints", "scratch"}  # under .certo: large, and only Certo's own
MAX_FETCH = 64 << 20


# ------------------------------------------------------------- this machine
class LocalCertoHost:
    """Certo on this machine: projects are prepared in its workspace, nothing to copy."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace)

    async def prepare(self, project: str) -> Path:
        from firm.research.certo_projects import prepare_project

        return await asyncio.to_thread(prepare_project, self.workspace, project)

    async def collect(self, project: str) -> None:
        return None


class SshCertoHost:
    """Certo on another machine, reached with `ssh_prefix` (`ssh -T ... host`)."""

    def __init__(self, ssh_prefix: Sequence[str], workspace: Path) -> None:
        self.prefix, self.workspace = list(ssh_prefix), Path(workspace)

    def serve_command(self) -> list[str]:
        return [*self.prefix, "serve"]

    async def _call(self, *words: str) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            *self.prefix,
            *words,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            why = err.decode(errors="replace").strip()[-500:]
            raise RuntimeError(f"Certo host: {' '.join(words)} failed ({proc.returncode}): {why}")
        return out

    async def prepare(self, project: str) -> Path:
        _check_name(project)
        await self._call("prepare", project)
        folder = self.workspace / project
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    async def collect(self, project: str) -> None:
        _check_name(project)
        data = await self._call("fetch", project)
        await asyncio.to_thread(self._extract, data, self.workspace / project)

    @staticmethod
    def _extract(data: bytes, folder: Path) -> None:
        if len(data) > MAX_FETCH:
            raise tarfile.TarError(f"project archive too large ({len(data)} bytes)")
        folder.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as t:
            t.extractall(folder, filter="data")  # no absolute paths, no escapes, no links out


def _check_name(project: str) -> None:
    if not _NAME.match(project):
        raise ValueError(f"invalid project name {project!r}")


# ------------------------------------------------------------- the launcher
def certo_launch(
    *, repo: Path, data_root: Path, state_root: Path, settings: dict[str, str]
) -> tuple[list[str], Path]:
    """The sandboxed launcher's argv and Certo's workspace on this machine
    (`scripts/certo-mcp` inside firm.sandbox.certo)."""
    import os
    import sys
    import tempfile
    from urllib.parse import urlparse

    from firm.models.certo import CONFIG_DIR, LAUNCHER, WORKSPACE, find_certo
    from firm.sandbox.certo import CertoSandbox, certo_command, extra_model_servers

    url = settings.get("CERTO_LLM_BASE_URL")
    if not url:
        raise ValueError(
            f"CERTO_LLM_BASE_URL isn't set: create {settings['_settings_file']} "
            f"from {LAUNCHER}.env.example (docs/CERTO.md)"
        )
    parsed = urlparse(url)
    certo_bin = find_certo(settings.get("CERTO_BIN"))
    install = Path(os.path.realpath(certo_bin)).parents[2]  # .../<install>/(.venv/)bin/certo
    home = Path.home()
    workspace = Path(settings.get("FIRM_CERTO_WORKSPACE") or Path(data_root) / WORKSPACE)
    workspace.mkdir(parents=True, exist_ok=True)
    box = CertoSandbox(
        workspace=workspace,
        tmp=Path(
            tempfile.mkdtemp(prefix="firm-certo-", dir="/tmp" if sys.platform != "darwin" else None)
        ),
        model_port=parsed.port or 11434,
        hidden=(repo, Path(data_root), Path(state_root)),
        readable=(
            install,
            home / CONFIG_DIR,
            home / ".openhands",
            repo / "scripts",
            Path(settings["_settings_file"]),
            repo / "src",
            Path(sys.prefix),
            Path(sys.base_prefix),
            # Certo's models file, when it isn't in its settings folder (readable above)
            *([Path(settings["CERTO_MODELS_FILE"])] if settings.get("CERTO_MODELS_FILE") else []),
        ),
        writable=(home / ".openhands",),
        model_host=parsed.hostname or "127.0.0.1",
        extra_models=extra_model_servers(settings),
    )
    return certo_command(box, [str(repo / LAUNCHER)]), workspace


# ------------------------------------------------------------ other machine
def fetch_tar(folder: Path) -> bytes:
    """The project's files (sorted, relative, no owners or times): what `fetch` sends."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        for root, dirs, files in os.walk(folder):
            rel_root = os.path.relpath(root, folder)
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in SKIP_DIRS and not (rel_root == ".certo" and d in SKIP_CERTO)
            )
            for name in sorted(files):
                path = Path(root) / name
                if path.is_symlink() or not path.is_file():
                    continue
                arc = os.path.normpath(os.path.join(rel_root, name))
                info = tarfile.TarInfo(arc)
                data = path.read_bytes()
                info.size, info.mode, info.mtime = len(data), 0o644, 0
                t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _request(argv: Sequence[str]) -> list[str] | None:
    words = (os.environ.get("SSH_ORIGINAL_COMMAND") or " ".join(argv)).split()
    if not words or words[0] not in VERBS or len(words) - 1 != VERBS[words[0]]:
        return None
    if len(words) == 2 and not _NAME.match(words[1]):
        return None
    return words


def host_main(
    argv: Sequence[str] | None = None,
    *,
    stdout: IO[bytes] | None = None,
    stderr: IO[str] | None = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout.buffer
    err = stderr if stderr is not None else sys.stderr
    words = _request(sys.argv[1:] if argv is None else argv)
    if words is None:
        print("certo-host: refused (serve | prepare <project> | fetch <project>)", file=err)
        return 2

    from firm.control.research import repo_root
    from firm.models.certo import WORKSPACE, certo_settings

    repo = repo_root()
    settings = certo_settings(repo)
    workspace = Path(settings.get("FIRM_CERTO_WORKSPACE") or repo / "data" / WORKSPACE)
    verb = words[0]
    if verb == "prepare":
        from firm.research.certo_projects import prepare_project

        workspace.mkdir(parents=True, exist_ok=True)
        prepare_project(workspace, words[1])
        return 0
    if verb == "fetch":
        folder = workspace / words[1]
        if not folder.is_dir():
            print(f"certo-host: refused: no project {words[1]}", file=err)
            return 2
        out.write(fetch_tar(folder))
        out.flush()
        return 0
    # serve: the sandboxed launcher, stdio passed through, one server at a time
    from firm.models.certo import serve_stdio

    command, workspace = certo_launch(
        repo=repo, data_root=repo / "data", state_root=repo / "state", settings=settings
    )
    return serve_stdio(command, workspace)


if __name__ == "__main__":
    raise SystemExit(host_main())
