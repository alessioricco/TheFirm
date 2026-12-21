"""The dashboard's port: `--port`, else FIRM_DASHBOARD_PORT (.env), else 8765.

On the DGX 8765 is taken by another app (owner, 2026-12-21), so the port is
host configuration, never code."""

from __future__ import annotations

from firm.control.cli import DASHBOARD_PORT, build_parser


def test_the_default_is_8765_unless_the_machine_sets_another(monkeypatch) -> None:
    monkeypatch.delenv("FIRM_DASHBOARD_PORT", raising=False)
    assert build_parser().parse_args(["dashboard", "url"]).port == DASHBOARD_PORT == 8765
    monkeypatch.setenv("FIRM_DASHBOARD_PORT", "8766")
    assert build_parser().parse_args(["dashboard", "serve"]).port == 8766
    assert build_parser().parse_args(["dashboard", "url", "--port", "9000"]).port == 9000
