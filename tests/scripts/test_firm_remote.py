"""`scripts/firm-remote`: the `firm` CLI on the machine that holds the firm.

A stub stands in for ssh (no network): it runs the remote command line in a
local shell, so the test sees exactly what the far side would run.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "firm-remote"


def fake_ssh(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    # ssh -o BatchMode=yes HOST COMMAND: record the host, run COMMAND in sh
    ssh.write_text('#!/bin/sh\nshift 2\necho "host=$1" >&2\nshift\nexec sh -c "$1"\n')
    ssh.chmod(0o755)
    uv = bin_dir / "uv"  # `uv run firm ARGS` on the far side: print the args, one per line
    uv.write_text('#!/bin/sh\nshift 2\nprintf "%s\\n" "$@"\n')
    uv.chmod(0o755)
    return bin_dir


def run(tmp_path: Path, settings: str, *args: str) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / "firm-host.env"
    env_file.write_text(settings)
    env = {
        "PATH": f"{fake_ssh(tmp_path)}:{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "FIRM_HOST_SETTINGS": str(env_file),
    }
    return subprocess.run([str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30)


def test_it_is_an_executable_posix_script() -> None:
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    assert SCRIPT.read_text().startswith("#!/bin/sh\n")
    assert subprocess.run(["sh", "-n", str(SCRIPT)]).returncode == 0


def test_without_settings_it_says_what_is_missing(tmp_path) -> None:
    r = run(tmp_path, "", "paper", "status")
    assert r.returncode != 0 and "FIRM_SSH" in r.stderr


def test_it_runs_firm_in_the_remote_folder_with_every_argument_intact(tmp_path) -> None:
    remote = tmp_path / "far"
    remote.mkdir()
    args = ("research", "brief", 'it\'s a "test" with $HOME and spaces', "--json")
    r = run(tmp_path, f"FIRM_SSH=dgx\nFIRM_REMOTE_DIR={remote}\n", *args)
    assert r.returncode == 0, r.stderr
    assert "host=dgx" in r.stderr
    assert r.stdout.splitlines() == list(args)
