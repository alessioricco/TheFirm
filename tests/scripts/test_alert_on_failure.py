"""scripts/alert_on_failure.sh: one drop-in, nothing else touched (fake systemctl)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "alert_on_failure.sh"


@pytest.fixture
def box(tmp_path):
    units = tmp_path / "config" / "systemd" / "user"
    units.mkdir(parents=True)
    (units / "firm-alert@.service").write_text("[Unit]\n")
    (units / "their-sync.service").write_text("[Unit]\nDescription=theirs\n")
    fake = tmp_path / "bin" / "systemctl"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/calls\n')
    fake.chmod(0o755)
    env = {
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HOME": str(tmp_path),
    }

    def run(unit: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(SCRIPT), unit], env=env, capture_output=True, text=True)

    return units, run, tmp_path / "calls"


def test_a_failing_unit_starts_the_alert(box) -> None:
    units, run, calls = box
    assert run("their-sync").returncode == 0
    assert run("their-sync.service").returncode == 0  # again, spelled in full: same file
    (conf,) = (units / "their-sync.service.d").iterdir()
    lines = [ln for ln in conf.read_text().splitlines() if not ln.startswith("#")]
    assert lines == ["[Unit]", "OnFailure=firm-alert@%N.service"]
    assert (units / "their-sync.service").read_text() == "[Unit]\nDescription=theirs\n"
    assert set(calls.read_text().splitlines()) == {"--user daemon-reload"}  # starts nothing


@pytest.mark.parametrize("unit", ["missing", "../x", "firm-alert@x", "firm-alert"])
def test_anything_else_is_refused(box, unit) -> None:
    units, run, calls = box
    assert run(unit).returncode == 2
    assert not calls.exists() and not list(units.glob("*.d"))
