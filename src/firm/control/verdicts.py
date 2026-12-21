"""Each verdict's metrics, read-only (`firm verdicts`).

What the verifier judged a candidate on: every check's status, its numeric
metrics and the thresholds it was held to, the failed checks, the trial count
it was deflated for, the period and whether the hidden period was opened.
Built for readers outside the firm (Cimento, owner 2026-12-21), so it carries
no strategy code, parameters, trial IDs or check details (a detail can name
a parameter): numbers, statuses and IDs only.

Thresholds come from the verifier config whose sha256 the report recorded:
the current file if it still matches, else the version in the config's git
history that does, else `unknown` (never today's values for an old verdict).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

SCHEMA = "firm.verdicts/1"

# check name -> the verifier config section that holds its thresholds
_SECTION = {
    "lookahead_truncation": "lookahead",
    "hidden_out_of_sample": "oos",
    "parameter_sensitivity": "sensitivity",
    "cost_realism": "costs",
    "trial_count": "trials",
    "buy_and_hold": "benchmark",
}


def _git_versions(path: Path) -> list[tuple[str, bytes]]:
    """Every committed version of `path`, newest first; empty without git."""
    try:
        top = subprocess.run(
            ["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
        rel = path.resolve().relative_to(Path(top).resolve()).as_posix()
        commits = subprocess.run(
            ["git", "-C", top, "log", "--format=%H", "--", rel],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.split()
        out = []
        for c in commits:
            blob = subprocess.run(
                ["git", "-C", top, "show", f"{c}:{rel}"], capture_output=True, timeout=10
            )
            if blob.returncode == 0:
                out.append((c, blob.stdout))
        return out
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


class _Thresholds:
    """Verifier configs by sha256, looked up lazily (git only when needed)."""

    def __init__(self, config_root: Path) -> None:
        self.root = config_root
        self._cache: dict[tuple[str, str], tuple[str, dict[str, Any] | None]] = {}
        self._history: dict[str, list[tuple[str, bytes]]] = {}

    def find(self, name: str, sha: str | None) -> tuple[str, dict[str, Any] | None]:
        if not sha:
            return "unknown", None
        key = (name, sha)
        if key not in self._cache:
            self._cache[key] = self._find(name, sha)
        return self._cache[key]

    def _find(self, name: str, sha: str) -> tuple[str, dict[str, Any] | None]:
        path = self.root / "verify" / f"{name}.yaml"
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha:
            return "current_config", yaml.safe_load(path.read_bytes())
        if name not in self._history:
            self._history[name] = _git_versions(path)
        for commit, blob in self._history[name]:
            if hashlib.sha256(blob).hexdigest() == sha:
                return f"git:{commit[:12]}", yaml.safe_load(blob)
        return "unknown", None


def _metric(checks: dict[str, dict[str, Any]], check: str, key: str) -> float | None:
    v = checks.get(check, {}).get("metrics", {}).get(key)
    return float(v) if isinstance(v, int | float) else None


def summarise(body: dict[str, Any], thresholds: _Thresholds, written: datetime) -> dict[str, Any]:
    verifier = body.get("verifier", {})
    source, cfg = thresholds.find(verifier.get("name", "default"), verifier.get("config_sha256"))
    data = body.get("data", {})
    checks = []
    for c in body.get("checks", []):
        section = _SECTION.get(c["name"])
        th = cfg.get(section) if cfg is not None and section else None
        checks.append(
            {
                "name": c["name"],
                "status": c["status"],
                "metrics": {
                    k: v for k, v in c.get("metrics", {}).items() if isinstance(v, int | float)
                },
                "thresholds": th if isinstance(th, dict) else None,
            }
        )
    by_name = {c["name"]: c for c in checks}
    oos = by_name.get("hidden_out_of_sample")
    m = lambda check, key: _metric(by_name, check, key)  # noqa: E731
    n_trials = m("trial_count", "n_trials")
    return {
        "verdict_id": body.get("verdict_id"),
        "strategy_id": body.get("candidate", {}).get("strategy_id"),
        "outcome": body.get("outcome"),
        "dataset_version": data.get("dataset_version"),
        "venue": data.get("venue"),
        "instruments": data.get("instruments"),
        "timeframe": data.get("timeframe"),
        "report_written_at": written.isoformat(),
        "period": {
            "window": data.get("window"),
            "hidden_from": data.get("hidden_from"),
            "bars_in_sample": data.get("bars_in_sample"),
            "bars_hidden": data.get("bars_hidden"),
        },
        "headline": {
            "net_sharpe": m("cost_realism", "net_sharpe"),
            "gross_sharpe": m("cost_realism", "gross_sharpe"),
            "stressed_net_sharpe": m("cost_realism", "stressed_net_sharpe"),
            "total_return": m("buy_and_hold", "total_return"),
            "max_drawdown": m("buy_and_hold", "max_drawdown"),
            "turnover": m("cost_realism", "turnover"),
            "excess_sharpe_vs_hold": m("buy_and_hold", "excess_sharpe"),
            "deflated_sharpe": m("trial_count", "dsr"),
            "oos_sharpe": m("hidden_out_of_sample", "sharpe"),
            "oos_total_return": m("hidden_out_of_sample", "total_return"),
            "oos_max_drawdown": m("hidden_out_of_sample", "max_drawdown"),
            "trades": None,  # reports don't record a trade count: unknown, never zero
        },
        "checks": checks,
        "failed_checks": [c["name"] for c in checks if c["status"] == "failed"],
        "not_run_checks": [c["name"] for c in checks if c["status"] == "not_run"],
        "trials": {
            # with effective trials on, near-identical trials count as one cluster
            "deflated_for": int(n_trials) if n_trials is not None else None,
            "recorded": int(raw) if (raw := m("trial_count", "n_trials_raw") or n_trials) else None,
        },
        "hidden_data_used": bool(oos and oos["status"] != "not_run" and oos["metrics"]),
        "sizing_position_pct": body.get("sizing", {}).get("position_pct"),
        "verifier": verifier.get("name"),
        "config_sha256": verifier.get("config_sha256"),
        "thresholds_source": source,
        "untrusted_text": ["strategy_id"],  # written by research agents
    }


def verdict_summaries(state_root: Path, config_root: Path) -> list[dict[str, Any]]:
    reports = state_root / "reports"
    if not reports.is_dir():
        return []
    th = _Thresholds(config_root)
    rows = []
    for path in sorted(reports.glob("v-*.json")):
        written = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        rows.append(summarise(json.loads(path.read_text()), th, written))
    return rows
