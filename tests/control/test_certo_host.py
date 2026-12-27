"""Certo on another machine (the DGX), the research floor on this one
(owner, 2026-12-12; docs/CERTO.md "Certo on another machine").

The other machine runs `scripts/certo-host` as an SSH forced command with
three verbs: `serve` (the sandboxed Certo MCP server on stdio), `prepare
<project>` and `fetch <project>` (the project's files as a tar on stdout).
Here `ssh` is replaced by a stub that runs the host entry point locally with
`SSH_ORIGINAL_COMMAND` set, as sshd would: no network.
"""

from __future__ import annotations

import asyncio
import io
import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from firm.control.certo_host import (
    LocalCertoHost,
    SshCertoHost,
    fetch_tar,
    host_main,
)


def settings_file(tmp_path: Path, workspace: Path) -> Path:
    s = tmp_path / "remote.env"
    s.write_text(f"CERTO_LLM_BASE_URL=http://127.0.0.1:11434\nFIRM_CERTO_WORKSPACE={workspace}\n")
    return s


def fake_ssh(tmp_path: Path, settings: Path) -> list[str]:
    """Stands in for `ssh -T host`: the remaining words become SSH_ORIGINAL_COMMAND."""
    stub = tmp_path / "fake-ssh"
    stub.write_text(
        "#!/bin/sh\n"
        f'export FIRM_CERTO_SETTINGS="{settings}"\n'
        'export SSH_ORIGINAL_COMMAND="$*"\n'
        f'exec "{sys.executable}" -m firm.control.certo_host\n'
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return [str(stub)]


def run_host(monkeypatch, settings: Path, command: str) -> tuple[int, bytes, str]:
    monkeypatch.setenv("FIRM_CERTO_SETTINGS", str(settings))
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", command)
    out, err = io.BytesIO(), io.StringIO()
    code = host_main([], stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_prepare_makes_the_project_and_refuses_bad_names(tmp_path, monkeypatch) -> None:
    ws = tmp_path / "remote" / "certo"
    s = settings_file(tmp_path, ws)
    code, _, _ = run_host(monkeypatch, s, "prepare d-001")
    assert code == 0
    assert (ws / "d-001" / ".venv" / "bin" / "python").exists()
    assert (ws / "d-001" / "pytest.ini").is_file()
    for bad in ("prepare ../escape", "prepare", "fetch /etc", "fetch a b", "rm -rf /", "", "shell"):
        code, out, err = run_host(monkeypatch, s, bad)
        assert code == 2 and out == b"", bad
        assert "refused" in err


def test_fetch_sends_the_project_but_not_its_environment(tmp_path, monkeypatch) -> None:
    ws = tmp_path / "remote" / "certo"
    s = settings_file(tmp_path, ws)
    assert run_host(monkeypatch, s, "prepare d-001")[0] == 0
    folder = ws / "d-001"
    (folder / "strategy.py").write_text("class S: ...\n")
    (folder / ".certo" / "reports").mkdir(parents=True)
    (folder / ".certo" / "reports" / "r.md").write_text("report")
    (folder / ".certo" / "checkpoints").mkdir()
    (folder / ".certo" / "checkpoints" / "big").write_text("x")
    (folder / "__pycache__").mkdir()
    (folder / "__pycache__" / "s.pyc").write_bytes(b"x")
    code, out, _ = run_host(monkeypatch, s, "fetch d-001")
    assert code == 0
    with tarfile.open(fileobj=io.BytesIO(out)) as t:
        names = set(t.getnames())
    assert {"strategy.py", "pytest.ini", ".certo/reports/r.md"} <= names
    assert not any(
        n.startswith((".venv", "__pycache__", ".certo/checkpoints")) or "/__pycache__" in n
        for n in names
    )
    assert run_host(monkeypatch, s, "fetch d-404")[0] == 2  # no such project


def test_a_fetched_tar_cannot_write_outside_the_project(tmp_path) -> None:
    evil = io.BytesIO()
    with tarfile.open(fileobj=evil, mode="w") as t:
        data = b"x"
        info = tarfile.TarInfo("../escaped.txt")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    host = SshCertoHost(["unused"], tmp_path / "local")
    with pytest.raises(tarfile.TarError):
        host._extract(evil.getvalue(), tmp_path / "local" / "d-001")
    assert not (tmp_path / "local" / "escaped.txt").exists()


def test_the_floor_prepares_and_collects_over_ssh(tmp_path) -> None:
    remote = tmp_path / "remote" / "certo"
    s = settings_file(tmp_path, remote)
    local = tmp_path / "local" / "certo"
    host = SshCertoHost(fake_ssh(tmp_path, s), local)

    async def go() -> Path:
        folder = await host.prepare("d-001")
        assert (remote / "d-001" / ".venv").is_dir()  # made on the other machine
        (remote / "d-001" / "strategy.py").write_text("v1\n")  # Certo writes there
        await host.collect("d-001")
        (remote / "d-001" / "strategy.py").write_text("v2\n")
        await host.collect("d-001")  # a later task: the newer file wins
        return folder

    folder = asyncio.run(go())
    assert folder == local / "d-001"
    assert (folder / "strategy.py").read_text() == "v2\n"
    assert not (folder / ".venv").exists()  # the environment stays there


def test_a_failing_host_is_an_error(tmp_path) -> None:
    stub = tmp_path / "broken-ssh"
    stub.write_text("#!/bin/sh\necho 'ssh: connect refused' >&2\nexit 255\n")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    host = SshCertoHost([str(stub)], tmp_path / "local")
    with pytest.raises(RuntimeError, match="connect refused"):
        asyncio.run(host.prepare("d-001"))


def test_the_local_host_prepares_in_the_workspace(tmp_path) -> None:
    host = LocalCertoHost(tmp_path)
    folder = asyncio.run(host.prepare("d-001"))
    assert folder == tmp_path / "d-001" and (folder / "pytest.ini").is_file()
    asyncio.run(host.collect("d-001"))  # nothing to copy: already here


def test_fetch_tar_is_deterministic_and_relative(tmp_path) -> None:
    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "a.py").write_text("a")
    one, two = fetch_tar(tmp_path / "p"), fetch_tar(tmp_path / "p")
    assert one == two
    with tarfile.open(fileobj=io.BytesIO(one)) as t:
        assert all(not n.startswith("/") for n in t.getnames())


def test_the_launcher_script_exists_and_is_executable() -> None:
    from verify_helpers import REPO

    script = REPO / "scripts" / "certo-host"
    assert script.is_file() and os.access(script, os.X_OK)
    r = subprocess.run(
        [str(script)],
        env={"PATH": os.environ["PATH"], "SSH_ORIGINAL_COMMAND": "nonsense"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 2 and "refused" in r.stderr


def test_with_an_ssh_host_the_floor_starts_certo_there(tmp_path, monkeypatch) -> None:
    from firm.control.research import certo_server
    from verify_helpers import REPO

    s = tmp_path / "certo-mcp.env"
    s.write_text(
        "CERTO_LLM_BASE_URL=http://dgx.example:11434\n"
        "CERTO_BIN=/nowhere/certo\n"  # not needed here: Certo runs over there
        "FIRM_CERTO_SSH=certo-dgx\n"
    )
    monkeypatch.setenv("FIRM_CERTO_SETTINGS", str(s))
    server = certo_server(
        config_root=REPO / "config", data_root=tmp_path / "data", state_root=tmp_path / "state"
    )
    assert server.command[0] == "ssh" and server.command[-2:] == ["certo-dgx", "serve"]
    assert "BatchMode=yes" in server.command
    assert isinstance(server.host, SshCertoHost)
    assert server.workspace == tmp_path / "data" / "research" / "certo"  # the local copies


def test_without_an_ssh_host_certo_runs_here(tmp_path, monkeypatch) -> None:
    import firm.sandbox.policy as policy
    from firm.control.research import certo_server
    from verify_helpers import REPO

    if policy.detect() is None:
        pytest.skip("UNVERIFIED: no OS sandbox here")
    s = tmp_path / "certo-mcp.env"
    s.write_text("CERTO_LLM_BASE_URL=http://127.0.0.1:11434\n")
    monkeypatch.setenv("FIRM_CERTO_SETTINGS", str(s))
    server = certo_server(
        config_root=REPO / "config", data_root=tmp_path / "data", state_root=tmp_path / "state"
    )
    assert isinstance(server.host, LocalCertoHost)
    assert "ssh" not in server.command


def test_the_floors_certo_names_the_fast_model_then_ollama(tmp_path, monkeypatch) -> None:
    """Owner, 2026-12-18: both models come from the research role; the session
    probes the fast server only where its address is known here."""
    from firm.control.research import certo_server
    from firm.core.config import load_models_config
    from verify_helpers import REPO

    role = load_models_config(REPO / "config").roles["research"]
    s = tmp_path / "certo-mcp.env"
    s.write_text("CERTO_LLM_BASE_URL=http://dgx.example:11434\nFIRM_CERTO_SSH=certo-dgx\n")
    monkeypatch.setenv("FIRM_CERTO_SETTINGS", str(s))
    for name in ("LOCAL_LLM_HOST", "OPENAI_LOCAL_HOST"):
        monkeypatch.delenv(name, raising=False)
    kw = dict(config_root=REPO / "config", data_root=tmp_path / "data", state_root=tmp_path / "st")
    server = certo_server(**kw)
    assert (server.primary.provider, server.primary.certo_name) == (
        role.provider,
        role.certo_model,
    )
    assert server.model == role.certo_model and server.reasoning_effort == role.reasoning_effort
    assert server.fallback.for_task == f"ollama/{role.fallback.model}"
    assert getattr(server, "probe", None) is None  # no address: nothing to probe
    s.write_text(s.read_text() + "LOCAL_LLM_HOST=http://dgx.example:8001/v1\n")
    assert certo_server(**kw).probe is not None


def test_the_gateway_has_the_fast_server_only_where_its_address_is_set(
    tmp_path, monkeypatch
) -> None:
    from firm.control.research import model_gateway
    from firm.ledger.store import Ledger
    from verify_helpers import REPO

    s = tmp_path / "certo-mcp.env"
    s.write_text("CERTO_LLM_BASE_URL=http://dgx.example:11434\n")
    monkeypatch.setenv("FIRM_CERTO_SETTINGS", str(s))
    for name in HOST_NAMES:
        monkeypatch.delenv(name, raising=False)
    ledger = Ledger(tmp_path / "ledger.sqlite")
    try:
        assert set(model_gateway(REPO / "config", ledger).providers) == {"ollama"}
        monkeypatch.setenv("LOCAL_LLM_HOST", "http://dgx.example:8001/v1")
        gw = model_gateway(REPO / "config", ledger)
        assert set(gw.providers) == {"ollama", "openai_local"}
        assert gw.providers["openai_local"].reasoning_effort == "none"
    finally:
        ledger.close()


HOST_NAMES = ("LOCAL_LLM_HOST", "LOCAL_LLM_HOST_BACK", "OPENAI_LOCAL_HOST", "OLLAMA_HOST")


def test_the_host_names_are_local_llm_host_and_its_back_up(tmp_path, monkeypatch) -> None:
    """LOCAL_LLM_HOST is the fast server, LOCAL_LLM_HOST_BACK the Ollama fallback
    (owner, 2026-12-21); each wins over the launcher's settings."""
    from firm.control.research import model_gateway
    from firm.ledger.store import Ledger
    from verify_helpers import REPO

    s = tmp_path / "certo-mcp.env"
    s.write_text("CERTO_LLM_BASE_URL=http://settings.example:11434\n")
    monkeypatch.setenv("FIRM_CERTO_SETTINGS", str(s))
    for name in HOST_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOCAL_LLM_HOST", "http://fast.example:8001/v1")
    monkeypatch.setenv("LOCAL_LLM_HOST_BACK", "http://back.example:11434")
    ledger = Ledger(tmp_path / "ledger.sqlite")
    try:
        gw = model_gateway(REPO / "config", ledger)
        assert gw.providers["ollama"].url == "http://back.example:11434/api/chat"
        assert gw.providers["openai_local"].url == "http://fast.example:8001/v1/chat/completions"
    finally:
        ledger.close()


def test_the_old_host_names_still_work_and_the_new_ones_win(tmp_path, monkeypatch) -> None:
    """OPENAI_LOCAL_HOST and OLLAMA_HOST are read only when the new name is unset,
    so an old .env keeps working until it is updated."""
    from firm.control.research import model_gateway
    from firm.ledger.store import Ledger
    from verify_helpers import REPO

    s = tmp_path / "certo-mcp.env"
    s.write_text("OPENAI_LOCAL_HOST=http://old-fast.example:8001/v1\n")
    monkeypatch.setenv("FIRM_CERTO_SETTINGS", str(s))
    for name in HOST_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OLLAMA_HOST", "http://old-back.example:11434")
    ledger = Ledger(tmp_path / "ledger.sqlite")
    try:
        gw = model_gateway(REPO / "config", ledger)
        assert gw.providers["ollama"].url == "http://old-back.example:11434/api/chat"
        assert (
            gw.providers["openai_local"].url == "http://old-fast.example:8001/v1/chat/completions"
        )
        monkeypatch.setenv("LOCAL_LLM_HOST_BACK", "http://back.example:11434")
        s.write_text("LOCAL_LLM_HOST=http://fast.example:8001/v1\n" + s.read_text())
        gw = model_gateway(REPO / "config", ledger)
        assert gw.providers["ollama"].url == "http://back.example:11434/api/chat"
        assert gw.providers["openai_local"].url == "http://fast.example:8001/v1/chat/completions"
    finally:
        ledger.close()
