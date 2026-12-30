"""The systemd unit for the unattended paper run stays in step with the CLI."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from firm.control.cli import EXIT_REFUSED, build_parser

REPO = Path(__file__).resolve().parents[2]
UNIT = (REPO / "deploy/systemd/firm-paper@.service").read_text()
CONF = (REPO / "deploy/paper-run.conf.example").read_text()


def _setting(key: str) -> str:
    return re.search(rf"^{key}=(.*)$", UNIT, re.M).group(1)  # type: ignore[union-attr]


def _conf() -> dict[str, str]:
    lines = [ln for ln in CONF.splitlines() if ln and not ln.startswith("#")]
    return dict(ln.split("=", 1) for ln in lines)


def test_every_variable_the_unit_uses_is_in_the_example() -> None:
    used = set(re.findall(r"\$\{?(FIRM_[A-Z_]+)", _setting("ExecStart")))
    assert used <= set(_conf())
    assert {"FIRM_DATA_ROOT", "FIRM_STATE_ROOT"} <= set(_conf())


def test_the_command_parses_as_a_paper_run() -> None:
    conf = _conf()
    line = re.sub(r"\$\{?(FIRM_[A-Z_]+)\}?", lambda m: conf[m.group(1)], _setting("ExecStart"))
    argv = shlex.split(line)
    assert argv[0] == "@REPO@/.venv/bin/firm"  # not `uv run`: see the unit
    args = build_parser().parse_args(argv[1:])
    assert (args.command, args.paper_cmd) == ("paper", "run")
    assert args.hours is None  # runs until stopped: a restart must not reset a timer


def test_a_refusal_is_never_retried() -> None:
    assert _setting("Restart") == "on-failure"
    assert _setting("RestartPreventExitStatus") == str(EXIT_REFUSED)
    assert _setting("KillSignal") == "SIGTERM"  # the run's graceful stop


def test_the_bus_unit_runs_firm_bus_up_and_the_paper_unit_waits_for_it() -> None:
    bus = (REPO / "deploy" / "systemd" / "firm-bus.service").read_text()
    assert "ExecStart=@REPO@/.venv/bin/firm bus up" in bus
    assert "KillSignal=SIGTERM" in bus
    paper = UNIT
    assert "Wants=firm-bus.service" in paper and "After=firm-bus.service" in paper


def test_the_bus_unit_finds_nats_server_before_anyone_logs_in() -> None:
    """At boot the user manager's PATH has no ~/.local/bin (found on the DGX, 2026-12-26)."""
    bus = (REPO / "deploy" / "systemd" / "firm-bus.service").read_text()
    path = re.search(r"^Environment=PATH=(.*)$", bus, re.M)
    assert path is not None
    folders = path.group(1).split(":")
    assert folders[0] == "%h/.local/bin"
    assert {"/usr/local/bin", "/usr/bin", "/bin"} <= set(folders)


def test_the_example_never_sets_empty_telegram_values() -> None:
    """An empty value in the settings file wins over .env (it is 'set'): alerts off."""
    for line in CONF.splitlines():
        assert not line.startswith("TELEGRAM_"), line


def test_the_units_run_the_checkouts_venv_and_keep_their_hardening() -> None:
    """A snap uv exits at once under NoNewPrivileges (found on the DGX, 2026-12-21)."""
    for name in ("firm-paper@.service", "firm-bus.service"):
        text = (REPO / "deploy" / "systemd" / name).read_text()
        assert "@UV@" not in text and "uv run" not in text.split("ExecStart=")[1]
        assert "NoNewPrivileges=yes" in text


def test_the_retention_timer_purges_then_compresses_daily() -> None:
    service = (REPO / "deploy" / "systemd" / "firm-data-retention.service").read_text()
    starts = [ln for ln in service.splitlines() if ln.startswith("ExecStart=")]
    assert starts == [
        "ExecStart=@REPO@/.venv/bin/firm data purge --confirm",
        "ExecStart=@REPO@/.venv/bin/firm data compress-captures",
    ]
    for line in starts:
        args = build_parser().parse_args(shlex.split(line.split("/.venv/bin/firm ", 1)[1]))
        assert args.command == "data"
    timer = (REPO / "deploy" / "systemd" / "firm-data-retention.timer").read_text()
    assert "OnCalendar=*-*-* 01:30:00 UTC" in timer and "Persistent=true" in timer


def test_the_update_timer_runs_after_the_warehouse_sync() -> None:
    service = (REPO / "deploy" / "systemd" / "firm-data-update.service").read_text()
    (start,) = [ln for ln in service.splitlines() if ln.startswith("ExecStart=")]
    assert start == "ExecStart=@REPO@/.venv/bin/firm data update"
    args = build_parser().parse_args(shlex.split(start.split("/.venv/bin/firm ", 1)[1]))
    assert (args.command, args.dry_run, args.no_build) == ("data", False, False)
    assert "Type=oneshot" in service and "After=fdata-sync.service" in service
    timer = (REPO / "deploy" / "systemd" / "firm-data-update.timer").read_text()
    assert "OnCalendar=*-*-* 06:30:00 Europe/London" in timer and "Persistent=true" in timer


def test_the_installer_writes_every_unit() -> None:
    script = (REPO / "scripts" / "install_paper_service.sh").read_text()
    for unit in (REPO / "deploy" / "systemd").iterdir():
        assert unit.name in script.split("daemon-reload")[0], unit.name


def test_a_failed_daily_job_alerts_the_owner() -> None:
    for name in ("firm-data-update.service", "firm-data-retention.service"):
        job = (REPO / "deploy" / "systemd" / name).read_text()
        assert "OnFailure=firm-alert@%N.service" in job.split("[Service]")[0], name
    alert = (REPO / "deploy" / "systemd" / "firm-alert@.service").read_text()
    (start,) = [ln for ln in alert.splitlines() if ln.startswith("ExecStart=")]
    argv = shlex.split(start.split("/.venv/bin/firm ", 1)[1].replace("%i", "firm-data-update"))
    args = build_parser().parse_args(argv)
    assert (args.command, args.notify_cmd, args.unit) == (
        "notify",
        "unit-failed",
        "firm-data-update",
    )
    assert "OnFailure" not in alert.replace("`OnFailure=", "")  # an alert never alerts on itself
