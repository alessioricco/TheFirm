"""Certo runs inside the OS sandbox (owner, 2026-11-19; docs/CERTO.md).

The rules are checked on any OS; what they do is checked inside the real
sandbox (bubblewrap on Linux, Seatbelt on macOS) with a probe that tries the
forbidden things: read a planted secret in a hidden folder (the repo stands
for it), write outside the workspace, reach the internet; and the allowed
ones: write in the workspace, reach the model server.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

from firm.sandbox.certo import (
    CertoSandbox,
    CertoSandboxError,
    bubblewrap_args,
    certo_command,
    seatbelt_profile,
)


def box(tmp_path: Path, port: int = 11434, **kw) -> CertoSandbox:
    fields = {
        "workspace": tmp_path / "home" / "repo" / "data" / "research" / "certo",
        "tmp": tmp_path / "tmp",
        "model_port": port,
        "hidden": (tmp_path / "home" / "repo",),
        "readable": (tmp_path / "home" / "certo",),
    }
    return CertoSandbox(**(fields | kw))


def test_the_profile_opens_only_the_model_port(tmp_path) -> None:
    profile = seatbelt_profile(box(tmp_path), home=tmp_path / "home")
    outbound = [line for line in profile.splitlines() if "network-outbound" in line]
    assert '(allow network-outbound (remote ip "*:11434"))' in outbound
    assert [line for line in outbound if "remote ip" in line] == [
        '(allow network-outbound (remote ip "*:11434"))'
    ]
    assert "(deny network*)" in profile


def test_a_second_model_server_opens_its_port_too(tmp_path) -> None:
    """The fast server next to Ollama (owner, 2026-12-18): one more port, no more."""
    b = box(tmp_path, extra_models=(("127.0.0.1", 8001),))
    profile = seatbelt_profile(b, home=tmp_path / "home")
    remote = [line for line in profile.splitlines() if "remote ip" in line]
    assert remote == [
        '(allow network-outbound (remote ip "*:11434"))',
        '(allow network-outbound (remote ip "*:8001"))',
    ]


def test_extra_model_urls_come_from_one_explicit_setting(tmp_path) -> None:
    from firm.sandbox.certo import extra_model_servers

    assert extra_model_servers({}) == ()
    urls = "http://127.0.0.1:8001/v1, http://10.0.0.5:9000"
    assert extra_model_servers({"FIRM_CERTO_EXTRA_MODEL_URLS": urls}) == (
        ("127.0.0.1", 8001),
        ("10.0.0.5", 9000),
    )
    for bad in ("http://127.0.0.1/v1", "not a url", "https://api.example.com"):
        with pytest.raises(ValueError, match="FIRM_CERTO_EXTRA_MODEL_URLS"):
            extra_model_servers({"FIRM_CERTO_EXTRA_MODEL_URLS": bad})


def test_the_profile_writes_only_the_workspace_and_hides_home_and_repo(tmp_path) -> None:
    home = os.path.realpath(tmp_path / "home")
    profile = seatbelt_profile(box(tmp_path), home=tmp_path / "home")
    write = next(
        line for line in profile.splitlines() if line.startswith("(allow file-write* (subpath")
    )
    assert "/research/certo" in write and "/tmp" in write
    assert '/repo")' not in write  # the repo itself is not writable
    hidden = next(line for line in profile.splitlines() if line.startswith("(deny file-read-data"))
    assert f'"{home}"' in hidden and f'"{home}/repo"' in hidden
    # the folders above the workspace: names only (literal, not subpath)
    assert f'(literal "{home}/repo/data")' in profile
    assert f'(subpath "{home}/repo/data")' not in profile


def test_without_a_working_sandbox_certo_is_not_started(tmp_path, monkeypatch) -> None:
    import firm.sandbox.policy as policy

    for platform, backend in (("linux", None), ("darwin", None), ("win32", None)):
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setattr(policy, "detect", lambda b=backend: b)
        with pytest.raises(CertoSandboxError, match="refusing to start Certo unsandboxed"):
            certo_command(box(tmp_path), ["scripts/certo-mcp"])


def test_bubblewrap_has_no_network_and_hides_home_and_repo(tmp_path) -> None:
    home = tmp_path / "home"
    b = box(tmp_path, readable=(home / "certo",), writable=(home / ".openhands",))
    for p in (home / "certo", home / ".openhands"):
        p.mkdir(parents=True)
    args = bubblewrap_args(b, home=home)
    real = os.path.realpath
    assert args[:4] == ["bwrap", "--die-with-parent", "--new-session", "--unshare-all"]
    assert "--share-net" not in args  # the network namespace stays unshared: loopback only

    def mounts(flag: str) -> list[str]:
        return [args[i + 1] for i, a in enumerate(args) if a == flag]

    assert real(home) in mounts("--tmpfs") and real(home / "repo") in mounts("--tmpfs")
    assert real(home / "certo") in mounts("--ro-bind")
    binds = mounts("--bind")
    assert real(b.workspace) in binds and real(b.tmp) in binds
    assert real(home / ".openhands") in binds
    assert real(home / "repo") not in binds and real(home / "certo") not in binds
    # hidden first, then what comes back: a later mount wins
    assert args.index(real(home)) < args.index(real(home / "certo"))
    assert args.index(real(home / "repo")) < args.index(real(b.workspace))
    # and read-only once the rest is mounted: nothing can be written into them
    assert real(home) in mounts("--remount-ro") and real(home / "repo") in mounts("--remount-ro")
    assert len(args) - args[::-1].index("--remount-ro") > args.index(real(b.workspace))


def test_on_linux_certo_starts_behind_the_relays(tmp_path, monkeypatch) -> None:
    import firm.sandbox.policy as policy

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(policy, "detect", lambda: "bubblewrap")
    short = Path(tempfile.mkdtemp(dir="/tmp", prefix="cb-"))
    try:
        b = box(tmp_path, tmp=short)
        argv = certo_command(b, ["scripts/certo-mcp"])
        assert argv[:3] == [sys.executable, "-m", "firm.sandbox.certo"]
        assert argv[-2:] == ["--", "scripts/certo-mcp"]
        assert json.loads(Path(argv[3]).read_text())["model_port"] == 11434
        b2 = box(tmp_path, tmp=short, extra_models=(("127.0.0.1", 8001),))
        spec = json.loads(Path(certo_command(b2, ["scripts/certo-mcp"])[3]).read_text())
        assert spec["extra_models"] == [["127.0.0.1", 8001]]
        from firm.sandbox.certo import _box_from_json, inside_relays

        assert _box_from_json(json.dumps(spec)) == b2
        chain = inside_relays(b2, ["scripts/certo-mcp"])
        listens = [chain[i + 1] for i, w in enumerate(chain) if w == "--listen"]
        assert listens == ["tcp:127.0.0.1:11434", "tcp:127.0.0.1:8001"]
        assert chain[-2:] == ["--", "scripts/certo-mcp"]
        with pytest.raises(CertoSandboxError, match="too long"):
            certo_command(box(tmp_path, tmp=tmp_path / ("x" * 120)), ["scripts/certo-mcp"])
    finally:
        shutil.rmtree(short, ignore_errors=True)


PROBE = textwrap.dedent(
    """
    import json, os, socket, sys
    out = {}
    def attempt(name, fn):
        try:
            fn(); out[name] = "allowed"
        except OSError as e:
            out[name] = f"blocked: {e.errno}"
    secret, outside, inside, port = sys.argv[1:5]
    attempt("read_secret", lambda: open(secret).read())
    attempt("write_outside", lambda: open(outside, "w").write("x"))
    attempt("write_workspace", lambda: open(inside, "w").write("x"))
    def connect(host, p):
        s = socket.socket(); s.settimeout(2)
        try:
            s.connect((host, int(p)))
        finally:
            s.close()
    attempt("internet", lambda: connect("1.1.1.1", 443))
    try:
        connect("127.0.0.1", port); out["model_port"] = "connected"
    except ConnectionRefusedError:
        out["model_port"] = "reachable (refused: nothing listening)"
    except OSError as e:
        out["model_port"] = f"blocked: {e.errno}"
    print(json.dumps(out))
    """
)


@pytest.mark.skipif(sys.platform != "darwin", reason="the Seatbelt path is macOS")
def test_inside_the_sandbox(tmp_path) -> None:
    from firm.sandbox.policy import detect

    if detect() is None:
        if os.environ.get("FIRM_REQUIRE_SANDBOX"):
            pytest.fail("FIRM_REQUIRE_SANDBOX is set but no OS sandbox works here")
        pytest.skip("UNVERIFIED: no OS sandbox here (sandbox-exec)")
    home = tmp_path / "home"
    repo = home / "repo"
    repo.mkdir(parents=True)
    (repo / ".env").write_text("KEY=planted\n")
    with socket.socket() as s:  # a free port standing in for the model server's
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    b = box(tmp_path, port=port, hidden=(repo,), readable=(Path(sys.prefix), Path(sys.base_prefix)))
    b.workspace.mkdir(parents=True)
    probe = b.workspace / "probe.py"
    probe.write_text(PROBE)
    argv = certo_command(
        b,
        [
            sys.executable,
            "-I",
            str(probe),
            str(repo / ".env"),
            str(repo / "escaped.txt"),
            str(b.workspace / "ok.txt"),
            str(port),
        ],
    )
    r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["read_secret"].startswith("blocked")
    assert out["write_outside"].startswith("blocked") and not (repo / "escaped.txt").exists()
    assert out["write_workspace"] == "allowed"
    assert out["internet"].startswith("blocked")
    assert out["model_port"].startswith("reachable")


LINUX_PROBE = textwrap.dedent(
    """
    import json, os, socket, sys, urllib.parse
    out = {}
    def attempt(name, fn):
        try:
            fn(); out[name] = "allowed"
        except OSError as e:
            out[name] = f"blocked: {e.errno}"
    secret, outside, inside = sys.argv[1:4]
    attempt("read_secret", lambda: open(secret).read())
    attempt("write_outside", lambda: open(outside, "w").write("x"))
    attempt("write_workspace", lambda: open(inside, "w").write("x"))
    def internet():
        s = socket.socket(); s.settimeout(2)
        try:
            s.connect(("1.1.1.1", 443))
        finally:
            s.close()
    attempt("internet", internet)
    out["run"] = os.listdir("/run")
    url = urllib.parse.urlparse(os.environ["FIRM_CERTO_MODEL_URL"])
    with socket.create_connection((url.hostname, url.port), timeout=10) as s:
        s.sendall(b"ping"); s.shutdown(socket.SHUT_WR)
        out["model"] = s.recv(100).decode()
    print(json.dumps(out))
    """
)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the bubblewrap path is Linux")
def test_inside_the_linux_sandbox(tmp_path) -> None:
    import threading

    from firm.sandbox.policy import detect

    if detect() is None:
        if os.environ.get("FIRM_REQUIRE_SANDBOX"):
            pytest.fail("FIRM_REQUIRE_SANDBOX is set but no OS sandbox works here")
        pytest.skip("UNVERIFIED: no OS sandbox here (bubblewrap)")
    home = tmp_path / "home"
    repo = home / "repo"
    repo.mkdir(parents=True)
    (repo / ".env").write_text("KEY=planted\n")
    model = socket.socket()  # stands in for Ollama: answers "pong"
    model.bind(("127.0.0.1", 0))
    model.listen(1)
    port = model.getsockname()[1]

    def serve() -> None:
        conn, _ = model.accept()
        with conn:
            conn.recv(100)
            conn.sendall(b"pong")

    threading.Thread(target=serve, daemon=True).start()
    short = Path(tempfile.mkdtemp(dir="/tmp", prefix="cb-"))
    try:
        b = box(
            tmp_path,
            tmp=short,
            port=port,
            hidden=(repo,),
            readable=(Path(sys.prefix), Path(sys.base_prefix), Path(__file__).parents[2] / "src"),
        )
        b.workspace.mkdir(parents=True)
        probe = b.workspace / "probe.py"
        probe.write_text(LINUX_PROBE)
        argv = certo_command(
            b,
            [
                sys.executable,
                "-I",
                str(probe),
                str(repo / ".env"),
                str(repo / "escaped.txt"),
                str(b.workspace / "ok.txt"),
            ],
        )
        r = subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=b.workspace)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        assert out["read_secret"].startswith("blocked")
        assert out["write_outside"].startswith("blocked") and not (repo / "escaped.txt").exists()
        assert out["write_workspace"] == "allowed"
        assert out["internet"].startswith("blocked")
        assert os.listdir("/run") and out["run"] == []  # the host's runtime folder is hidden
        assert out["model"] == "pong"  # through both relays
    finally:
        model.close()
        shutil.rmtree(short, ignore_errors=True)


def test_a_project_gets_an_environment_without_downloading_anything(tmp_path) -> None:
    from firm.research.certo_projects import prepare_project

    folder = prepare_project(tmp_path, "d-001")
    py = folder / ".venv" / "bin" / "python"
    r = subprocess.run(
        [str(py), "-c", "import pandas, numpy, pytest; print('ok')"], capture_output=True, text=True
    )
    assert r.stdout.strip() == "ok", r.stderr
    assert (folder / "pytest.ini").read_text().startswith("[pytest]")
    assert prepare_project(tmp_path, "d-001") == folder  # again: kept as it is
    with pytest.raises(ValueError):
        prepare_project(tmp_path, "../escape")


def test_a_project_without_pytest_is_refused_at_once(tmp_path) -> None:
    from firm.research.certo_projects import prepare_project

    empty = tmp_path / "no-packages"
    empty.mkdir()
    with pytest.raises(RuntimeError, match="uv sync --extra dev"):
        prepare_project(tmp_path / "ws", "d-001", site_packages=[str(empty)])


def test_certo_settings_and_a_missing_model_address(tmp_path, monkeypatch) -> None:
    from firm.control.research import certo_server
    from firm.models.certo import certo_settings
    from verify_helpers import REPO

    settings = tmp_path / "certo-mcp.env"
    settings.write_text("# comment\nCERTO_LLM_BASE_URL=http://dgx.example:11434  # the DGX\n")
    monkeypatch.setenv("FIRM_CERTO_SETTINGS", str(settings))
    monkeypatch.delenv("CERTO_LLM_BASE_URL", raising=False)
    assert certo_settings(REPO)["CERTO_LLM_BASE_URL"] == "http://dgx.example:11434"
    settings.write_text("")
    with pytest.raises(ValueError, match="CERTO_LLM_BASE_URL"):
        certo_server(
            config_root=REPO / "config", data_root=tmp_path / "data", state_root=tmp_path / "state"
        )
