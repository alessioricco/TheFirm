"""`firm data list | fetch | update` wiring, with a fake network."""

import json
import urllib.error
from datetime import timedelta
from pathlib import Path

import pytest

from firm.control import data_cli
from firm.control.cli import main
from firm.data.fetch import Fetcher
from market_fakes import DAY, START, Market, download_config
from warehouse_fakes import FakeWarehouse, bars

REPO_CONFIG = str(Path(__file__).resolve().parents[2] / "config")  # bars: warehouse


@pytest.fixture(scope="module")
def cfg(tmp_path_factory) -> str:
    return str(download_config(tmp_path_factory.mktemp("cfg")))


@pytest.fixture
def market(monkeypatch):
    m = Market(START + 100 * DAY + timedelta(hours=5))

    def fetcher(root):
        return Fetcher(
            root, transport=m, clock=lambda: m.now, sleep=lambda s: None, log=lambda x: None
        )

    monkeypatch.setattr(data_cli, "_fetcher", fetcher)
    monkeypatch.setattr(data_cli, "_now", lambda: m.now)
    return m


def _fetch(root, config: str, *extra: str) -> int:
    return main(
        [
            "data", "fetch", "--root", str(root), "--config", config,
            "--provider", "binance", "--symbol", "BTCUSDT", "--instrument", "BTC-USDT",
            "--since", "2020-01-01", "--listed-at", "2020-01-01", *extra,
        ]
    )  # fmt: skip


def test_fetch_stores_and_builds_a_dataset(tmp_path, market, cfg, capsys) -> None:
    assert _fetch(tmp_path, cfg) == 0
    out = capsys.readouterr().out
    assert "binance:BTCUSDT:1d: 1 request(s) stored" in out
    assert "dataset ds-" in out and "100 bars" in out and "gaps=0" in out


def test_list_shows_series_and_json(tmp_path, market, cfg, capsys) -> None:
    assert main(["data", "list", "--config", cfg, "--root", str(tmp_path)]) == 0
    assert "no bar series" in capsys.readouterr().out
    _fetch(tmp_path, cfg, "--no-build")
    capsys.readouterr()
    assert main(["data", "list", "--config", cfg, "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "binance:BTCUSDT:1d" in out and "binance:BTC-USDT" in out and "api" in out
    assert main(["data", "list", "--config", cfg, "--root", str(tmp_path), "--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["series"] == "binance:BTCUSDT:1d" and row["updatable"] is True
    assert row["last_close"].startswith("2020-04-10")


def test_update_dry_run_then_real(tmp_path, market, cfg, capsys) -> None:
    _fetch(tmp_path, cfg, "--no-build")
    market.now += 10 * DAY
    market.urls.clear()
    capsys.readouterr()
    assert main(["data", "update", "--root", str(tmp_path), "--config", cfg, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "~10 new bar(s)" in out and out.count("GET ") == 1
    assert market.urls == []  # dry run: no request
    assert main(["data", "update", "--root", str(tmp_path), "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "last close 2020-04-20 00:00" in out and "110 bars" in out
    assert main(["data", "update", "--root", str(tmp_path), "--config", cfg]) == 0
    assert "up to date" in capsys.readouterr().out


def test_update_reports_a_failed_series_and_exits_3(tmp_path, market, cfg, capsys) -> None:
    _fetch(tmp_path, cfg, "--no-build")
    market.now += 10 * DAY

    def down(url):
        raise urllib.error.URLError("offline")

    market.__class__ = type("Down", (Market,), {"__call__": lambda self, url: down(url)})
    assert main(["data", "update", "--root", str(tmp_path), "--config", cfg]) == 3
    err = capsys.readouterr().err
    assert "binance:BTCUSDT:1d" in err and "FAILED" in err and "safe to repeat" in err


WH = ["--config", REPO_CONFIG]


@pytest.fixture
def warehouse(monkeypatch):
    import firm.data.warehouse as module

    wh = FakeWarehouse()
    monkeypatch.setattr(module, "open_warehouse", lambda root=None: wh)
    return wh


def test_with_the_warehouse_fetch_downloads_nothing_and_says_what_to_run(
    tmp_path, market, capsys
) -> None:
    for extra in ((), ("--dry-run",)):
        assert _fetch(tmp_path, REPO_CONFIG, *extra) == 3
        err = capsys.readouterr().err
        assert "firm data import binance:BTCUSDT:1d --instrument BTC-USDT" in err
    assert market.urls == [] and not (tmp_path / "raw").exists()


def test_with_the_warehouse_update_imports_again_and_never_downloads(
    tmp_path, market, warehouse, cfg, capsys
) -> None:
    _fetch(tmp_path, cfg, "--no-build")  # a series from before the switch
    market.urls.clear()
    key = ("coinbase", "BTC-USD", "1d")
    warehouse.put(key, bars(30, start=START))
    root = ["--root", str(tmp_path)]
    line = ["data", "import", "coinbase:BTC-USD:1d", "--instrument", "BTC-USD"]
    assert main([*line, *root, *WH]) == 0
    capsys.readouterr()

    assert main(["data", "update", *root, *WH]) == 0
    out = capsys.readouterr().out
    assert "unchanged in the warehouse" in out and "ds-" not in out
    assert "not updated: bars come from the warehouse now" in out

    warehouse.put(key, bars(40, start=START))
    assert main(["data", "update", *root, *WH, "--dry-run"]) == 0
    assert "import again (warehouse)" in capsys.readouterr().out
    assert main(["data", "update", *root, *WH]) == 0
    out = capsys.readouterr().out
    assert "imported again" in out and "40 bars" in out and "last close 2020-02-10" in out

    warehouse.series.clear()  # gone from the warehouse: reported, never downloaded
    assert main(["data", "update", *root, *WH]) == 3
    assert "FAILED" in capsys.readouterr().err
    assert market.urls == []
