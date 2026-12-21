"""The hidden-period boundary per asset (owner, 2026-12-21).

A hidden period once opened on an asset stays hidden for every later
dataset of that asset, on any venue and quote currency: a new verification
or research view hides from whichever comes first, its own split or the
earliest boundary recorded for the asset. Synthetic data has its own
boundaries, apart from real ones. A scope already opened keeps its
original split, so its replays still reproduce the sealed result.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pandas as pd
from test_research_backtests import bench

from firm.control.cli import main
from firm.core.events import CollectingSink
from firm.data.dataset import open_dataset
from firm.verify.boundary import asset_of, boundary_keys
from firm.verify.state import OosVault, TrialRegistry
from verify_helpers import NOW, run_verify


def _early(dataset) -> datetime:
    """A boundary well before the window's own split (at 40% of the bars)."""
    bars = _bars(dataset)
    return bars["open_time"].iloc[int(len(bars) * 0.4)].to_pydatetime()


def _body(result) -> dict:
    return json.loads(result.report)


def _bars(dataset) -> pd.DataFrame:
    root, version = dataset
    return open_dataset(root, version).bars("kraken", "BTC-USD", "1d", as_of=NOW)


def test_the_asset_is_the_base_across_venues_and_quotes() -> None:
    assert asset_of("BTC-USD") == asset_of("BTC-USDT") == asset_of("BTC-GBP") == "BTC"
    assert asset_of("ETH-USD") == "ETH"
    assert asset_of("AAPL.XNAS") == "AAPL.XNAS"
    assert boundary_keys(["BTC-USD"], {"api": 10}) == ("BTC",)
    assert boundary_keys(["BTC-USD"], {"synthetic": 10}) == ("synthetic:BTC",)
    # mixed or unknown provenance counts as real: hiding more is the safe side
    assert boundary_keys(["BTC-USD"], {"api": 5, "synthetic": 5}) == ("BTC",)


def test_a_first_opening_records_the_assets_boundary(dataset, tmp_path) -> None:
    r = run_verify(dataset, tmp_path, "ma_crossover.py", "MovingAverageCrossover")
    hidden_from = _body(r)["data"]["hidden_from"]
    assert OosVault(tmp_path).boundaries() == {"synthetic:BTC": datetime.fromisoformat(hidden_from)}
    (b,) = OosVault(tmp_path).boundary_events()
    assert b["scope"] == "ma_crossover|BTC-USD|1d" and b["key"] == "synthetic:BTC"


def test_another_strategy_on_the_asset_hides_from_the_boundary(dataset, tmp_path) -> None:
    early = _early(dataset)
    OosVault(tmp_path).record_boundary(
        "synthetic:BTC", early, strategy_id="other", scope="other|BTC-GBP|1h", at=NOW
    )
    body = _body(run_verify(dataset, tmp_path, "lookahead_ma.py", "LookaheadCrossover"))
    bars = _bars(dataset)
    first_hidden = bars[bars["open_time"] >= early]["open_time"].iloc[0]
    assert body["data"]["hidden_from"] == first_hidden.isoformat()
    assert body["data"]["boundary"] == {"keys": ["synthetic:BTC"], "moved_split": True}
    assert body["data"]["bars_in_sample"] < len(bars) - round(len(bars) * 0.25)


def test_a_later_split_never_moves_the_boundary_later(dataset, tmp_path) -> None:
    early = _early(dataset)
    vault = OosVault(tmp_path)
    vault.record_boundary("synthetic:BTC", early, strategy_id="x", scope="x|BTC-USD|1d", at=NOW)
    assert not vault.record_boundary(
        "synthetic:BTC", NOW, strategy_id="y", scope="y|BTC-USD|1d", at=NOW
    )
    assert vault.boundaries() == {"synthetic:BTC": early}


def test_a_real_boundary_does_not_hide_synthetic_data(dataset, tmp_path) -> None:
    early = _early(dataset)
    OosVault(tmp_path).record_boundary("BTC", early, strategy_id="x", scope="x|BTC-USD|1d", at=NOW)
    body = _body(run_verify(dataset, tmp_path, "lookahead_ma.py", "LookaheadCrossover"))
    bars = _bars(dataset)
    assert body["data"]["bars_in_sample"] == len(bars) - round(len(bars) * 0.25)
    assert body["data"]["boundary"] == {"keys": ["synthetic:BTC"], "moved_split": False}


def test_an_opened_scope_keeps_its_split_and_replays_byte_for_byte(dataset, tmp_path) -> None:
    early = _early(dataset)
    a = run_verify(dataset, tmp_path, "ma_crossover.py", "MovingAverageCrossover")
    OosVault(tmp_path).record_boundary(
        "synthetic:BTC", early, strategy_id="other", scope="other|BTC-USD|1h", at=NOW
    )
    b = run_verify(dataset, tmp_path, "ma_crossover.py", "MovingAverageCrossover")
    assert b.report == a.report  # the boundary moved earlier since; the scope keeps its split


def test_a_scope_opened_under_a_boundary_replays_with_that_split(dataset, tmp_path) -> None:
    early = _early(dataset)
    OosVault(tmp_path).record_boundary(
        "synthetic:BTC", early, strategy_id="other", scope="other|BTC-USD|1h", at=NOW
    )
    a = run_verify(dataset, tmp_path, "ma_crossover.py", "MovingAverageCrossover")
    assert _body(a)["data"]["boundary"]["moved_split"] is True
    b = run_verify(dataset, tmp_path, "ma_crossover.py", "MovingAverageCrossover")
    assert b.report == a.report


def test_the_research_view_hides_from_the_boundary(dataset, tmp_path) -> None:
    early = _early(dataset)
    OosVault(tmp_path).record_boundary(
        "synthetic:BTC", early, strategy_id="x", scope="x|BTC-USD|1d", at=NOW
    )
    with bench(dataset, tmp_path) as b:
        r = b.run({"fast": 10, "slow": 40})
    assert r.hidden_from <= early + timedelta(days=1)
    assert r.last_bar_close <= r.hidden_from


def test_boundaries_go_to_the_ledger(dataset, tmp_path) -> None:
    early = _early(dataset)
    sink = CollectingSink()
    OosVault(tmp_path, sink=sink).record_boundary(
        "BTC", early, strategy_id="x", scope="x|BTC-USD|1d", at=NOW
    )
    assert any(p.get("event") == "boundary" for _t, _r, p, *_ in sink.events)


def test_seed_boundaries_from_existing_reports(dataset, tmp_path, capsys) -> None:
    root, _version = dataset
    run_verify(dataset, tmp_path, "ma_crossover.py", "MovingAverageCrossover")
    vault = OosVault(tmp_path)
    # an older state: the opening happened before boundaries were recorded
    vault.boundary_path.unlink()
    trials = TrialRegistry(tmp_path).count()
    args = ["state", "seed-boundaries", "--state-root", str(tmp_path), "--root", str(root)]
    assert main(args) == 0
    assert "would record synthetic:BTC" in capsys.readouterr().out
    assert vault.boundaries() == {}
    assert main([*args, "--confirm"]) == 0
    assert set(vault.boundaries()) == {"synthetic:BTC"}
    assert main([*args, "--confirm"]) == 0  # again: nothing new
    assert "nothing to record" in capsys.readouterr().out
    assert TrialRegistry(tmp_path).count() == trials  # seeding counts no trial
    assert vault.boundaries()["synthetic:BTC"].tzinfo == UTC
