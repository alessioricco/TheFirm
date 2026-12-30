"""`firm data list | fetch | update`: what the store holds, first downloads,
and bringing every downloaded series up to date (firm.data.update).

`fetch` and `update` use the network (public market-data endpoints, no
keys; owner-run, never by tests). Every response is stored exactly as
received; by default each fetched series is then normalised into a new
dataset version, so it is ready for `firm verify`.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EXIT_ERROR = 3


def _now() -> datetime:
    return datetime.now(UTC)


def _fetcher(root: Path):  # type: ignore[no-untyped-def]
    """The real fetcher (network). Tests replace this function."""
    from firm.data.fetch import Fetcher

    return Fetcher(root)


def _day(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s).replace(tzinfo=UTC) if s else None


def _fmt(ts: datetime | None, *, day: bool = False) -> str:
    if ts is None:
        return "-"
    return ts.strftime("%Y-%m-%d" if day else "%Y-%m-%d %H:%M")


def _quality(config: str):  # type: ignore[no-untyped-def]
    from firm.core.config import load_data_quality

    return load_data_quality(Path(config))


def _knowledge(config: str):  # type: ignore[no-untyped-def]
    from firm.core.config import load_knowledge

    return load_knowledge(Path(config))


def _source(config: str):  # type: ignore[no-untyped-def]
    from firm.core.config import load_bar_source

    return load_bar_source(Path(config))


def refresher(root: Path, warehouse: str | None = None):  # type: ignore[no-untyped-def]
    """Import one stored warehouse series again; True if it changed."""
    from firm.data.warehouse import open_warehouse, reimport

    def refresh(series: Any) -> bool:
        wh = open_warehouse(warehouse)
        return reimport(root, wh, provider_symbol=series.symbol, tf=series.tf, clock=_now).new

    return refresh


def _build(root: Path, series: Any, config: str) -> str:
    from firm.data.update import build_summary

    return build_summary(root, series, _quality(config), _knowledge(config))


def _cmd_list(args: argparse.Namespace) -> int:
    from firm.data.store import data_root
    from firm.data.update import age, series_view, stored_series

    root = data_root(args.root)
    now = _now()
    rows = stored_series(root, provider=args.provider, symbol=args.symbol, tf=args.tf)
    if args.json:
        out = [series_view(s, now, _source(args.config)) for s in rows]
        print(json.dumps(out, indent=2))
        return 0
    if not rows:
        print(f"no bar series in {root}/raw; get one with `firm data import` or `fetch`")
        return 0
    print(
        f"{'SERIES':<28} {'INSTRUMENT':<22} {'CAPTURED':<14} {'N':>4}  "
        f"{'FROM':<10}  {'LAST CLOSE (UTC)':<16}  AGE"
    )
    for s in rows:
        inst = f"{s.venue}:{s.instrument}" if s.instrument else "(no record)"
        print(
            f"{s.key:<28} {inst:<22} {'/'.join(s.methods):<14} {s.captures:>4}  "
            f"{_fmt(s.first_open, day=True):<10}  {_fmt(s.last_close):<16}  "
            f"{age(s.last_close, now)}"
        )
    which = "imported" if _source(args.config) == "warehouse" else "downloaded"
    print(f"bring the {which} series up to date with `firm data update` (others are skipped)")
    return 0


def _cmd_fetch(args: argparse.Namespace) -> int:
    from firm.data.fetch import plan
    from firm.data.store import data_root
    from firm.data.update import fetch_series, stored_series

    if _source(args.config) == "warehouse":
        from firm.data.warehouse import refuse_download

        why = refuse_download(args.provider, args.symbol, args.tf, args.instrument)
        print(f"error: {why}", file=sys.stderr)
        return EXIT_ERROR
    start, end = _day(args.since), _day(args.until) or _now()
    if args.dry_run:
        for req in plan(args.provider, args.symbol, args.tf, start=start, end=end):
            print("GET", req.url)
        return 0
    root = data_root(args.root)
    n = fetch_series(
        _fetcher(root),
        provider=args.provider,
        symbol=args.symbol,
        instrument=args.instrument,
        tf=args.tf,
        start=start,
        end=end,
        venue=args.venue,
        asset_class=args.asset_class,
        quote=args.quote,
        listed_at=_day(args.listed_at),
        trades_pages=args.trades_pages,
    )
    print(f"{args.provider}:{args.symbol}:{args.tf}: {n} request(s) stored")
    if not args.no_build:
        (series,) = stored_series(root, provider=args.provider, symbol=args.symbol, tf=args.tf)
        print(f"  dataset {_build(root, series, args.config)}")
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    from firm.data.store import data_root
    from firm.data.update import plan_update, run_update, stored_series

    root = data_root(args.root)
    now = _now()
    todo = stored_series(root, provider=args.provider, symbol=args.symbol, tf=args.tf)
    if not todo:
        print("no matching bar series in the store; get one with `firm data import` or `fetch`")
        return 0
    if args.dry_run:
        for s in todo:
            p = plan_update(s, now, _source(args.config))
            print(f"{s.key:<28} {p.note}")
            for req in p.requests:
                print("  GET", req.url)
        return 0
    failed = run_update(
        root,
        _fetcher(root),
        todo,
        now,
        _quality(args.config),
        source_of_bars=_source(args.config),
        refresh=refresher(root, args.warehouse),
        knowledge=_knowledge(args.config),
        build=not args.no_build,
        err=lambda m: print(m, file=sys.stderr),
    )
    if failed:
        print(
            f"{failed} series failed; rerun `firm data update` (it is safe to repeat)",
            file=sys.stderr,
        )
        return EXIT_ERROR
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    from firm.data.store import data_root
    from firm.data.update import stored_series
    from firm.data.warehouse import import_series, open_warehouse

    parts = args.series.split(":")
    if len(parts) != 3 or not all(parts):
        print(f"error: expected SOURCE:SYMBOL:TF, got {args.series!r}", file=sys.stderr)
        return EXIT_ERROR
    source, symbol, tf = parts
    root = data_root(args.root)
    done = import_series(
        root,
        open_warehouse(args.warehouse),
        source=source,
        symbol=symbol,
        tf=tf,
        instrument=args.instrument,
        venue=args.venue,
        asset_class=args.asset_class,
        quote=args.quote,
        listed_at=_day(args.listed_at),
        clock=_now,
    )
    what = "stored" if done.new else "unchanged since the last import, nothing stored"
    print(f"{done.key}: {done.rows} bars {what}")
    if done.last_status not in (None, "ok"):
        print(f"  warehouse: last sync {done.last_status}")
    for f in done.failed_checks:
        print(f"  warehouse check: {f.get('check')} ({f.get('severity')}) {f.get('message', '')}")
    if not args.no_build:
        (series,) = stored_series(
            root, provider="financialdata", symbol=done.provider_symbol, tf=tf
        )
        print(f"  dataset {_build(root, series, args.config)}")
    return 0


def _cmd_compress(args: argparse.Namespace) -> int:
    from firm.data.compact import compress_captures
    from firm.data.store import data_root

    root = data_root(args.root)
    kind = None if args.kind == "all" else args.kind
    r = compress_captures(root, kind=kind, provider=args.provider, dry_run=args.dry_run)
    mb = 1_000_000
    if args.dry_run:
        print(f"would compress {r.compressed} capture(s), {r.bytes_before / mb:.1f} MB as received")
    else:
        print(
            f"compressed {r.compressed} capture(s): {r.bytes_before / mb:.1f} MB -> "
            f"{r.bytes_after / mb:.1f} MB (each checked against its checksum)"
        )
    if r.leftovers_removed:
        print(f"removed {r.leftovers_removed} uncompressed file(s) left by an interrupted run")
    for why in r.damaged + r.refused:
        print(f"left alone: {why}")
    return 1 if r.refused else 0  # an unreadable sidecar can't be repaired: reported, not failed


def _cmd_purge(args: argparse.Namespace) -> int:
    from datetime import UTC, datetime

    from firm.core.config import load_retention
    from firm.data.retention import purge_live_trades
    from firm.data.store import data_root

    rule = load_retention(Path(args.config))
    r = purge_live_trades(
        data_root(args.root), rule, now=datetime.now(UTC), dry_run=not args.confirm
    )
    keep = f"older than {rule.live_trades_keep_days} days (config/data/retention.yaml)"
    if not args.confirm:
        size = sum(c.path.stat().st_size for c in r.purged) / 1_000_000
        print(
            f"would delete {len(r.purged)} live trade capture(s) {keep}, {size:.1f} MB; "
            "add --confirm"
        )
    else:
        print(
            f"deleted {len(r.purged)} live trade capture(s) {keep}, "
            f"{r.bytes_freed / 1_000_000:.1f} MB freed"
        )
        if r.log is not None:
            print(f"listed in {r.log}")
    if r.kept_cited:
        print(f"kept {r.kept_cited} old capture(s) a dataset version cites")
    for why in r.damaged:
        print(f"left alone: {why}")
    return 0


def _downloadable() -> list[str]:
    from firm.data import providers

    return [n for n in providers.available() if providers.get(n).downloadable]


def add_data_store_parsers(data: Any) -> None:
    """Add `list`, `fetch`, `update`, `compress-captures` under `firm data`."""
    cc = data.add_parser(
        "compress-captures",
        help="store raw captures zstd-compressed, losslessly (checked one by one)",
    )
    cc.add_argument("--root", help="data store (default $FIRM_DATA_ROOT or ./data)")
    cc.add_argument("--kind", default="trades", help="kind of capture (default trades; all: every)")
    cc.add_argument("--provider", help="only this provider (e.g. coinbase_ws)")
    cc.add_argument("--dry-run", action="store_true", help="count only, change nothing")
    cc.set_defaults(func=_cmd_compress)

    pu = data.add_parser(
        "purge",
        help="delete old live trade captures per config/data/retention.yaml (dry run by default)",
    )
    pu.add_argument("--confirm", action="store_true", help="delete (without it: dry run)")
    pu.add_argument("--config", default="config", help="config root (data/retention.yaml)")
    pu.add_argument("--root", help="data store (default $FIRM_DATA_ROOT or ./data)")
    pu.set_defaults(func=_cmd_purge)

    lst = data.add_parser("list", help="the bar series in the store, and how recent each is")
    lst.add_argument("--root", help="data store (default $FIRM_DATA_ROOT or ./data)")
    lst.add_argument("--provider")
    lst.add_argument("--symbol", help="as the provider spells it")
    lst.add_argument("--tf")
    lst.add_argument("--config", default="config", help="config root (where bars come from)")
    lst.add_argument("--json", action="store_true", help="machine-readable output")
    lst.set_defaults(func=_cmd_list)

    im = data.add_parser(
        "import", help="a series from the FinancialData warehouse (read-only, no network)"
    )
    im.add_argument("series", metavar="SOURCE:SYMBOL:TF", help="e.g. binance:BTCUSDT:1h")
    im.add_argument(
        "--instrument", required=True, help="firm ID: BTC-USD (crypto), NVDA.XNAS (shares)"
    )
    im.add_argument("--venue", help="where it trades (default: the source; shares: e.g. xnas)")
    im.add_argument("--asset-class", choices=["crypto", "equity"], default="crypto")
    im.add_argument("--quote", help="quote currency for shares (e.g. USD)")
    im.add_argument("--listed-at", help="listing date YYYY-MM-DD (default: the first bar)")
    im.add_argument("--warehouse", help="warehouse root (default $FD_DATA_ROOT)")
    im.add_argument("--no-build", action="store_true", help="don't build a dataset version")
    im.add_argument("--config", default="config", help="config root (data quality, knowledge)")
    im.add_argument("--root", help="data store (default $FIRM_DATA_ROOT or ./data)")
    im.set_defaults(func=_cmd_import)

    fe = data.add_parser("fetch", help="download a series (only with `bars: download`) - network")
    fe.add_argument("--provider", required=True, help=f"one of: {', '.join(_downloadable())}")
    fe.add_argument(
        "--symbol", required=True, help="as the provider spells it: BTCUSDT, BTC-USD, NVDA"
    )
    fe.add_argument(
        "--instrument", required=True, help="firm ID: BTC-USD (crypto), NVDA.XNAS (shares)"
    )
    fe.add_argument("--tf", default="1d")
    fe.add_argument("--venue", help="where it trades (default: the provider; shares: e.g. xnas)")
    fe.add_argument("--asset-class", choices=["crypto", "equity"], default="crypto")
    fe.add_argument("--quote", help="quote currency for shares (e.g. USD)")
    fe.add_argument("--since", help="first day YYYY-MM-DD (default: the provider's latest page)")
    fe.add_argument("--until", help="last day YYYY-MM-DD (default: now)")
    fe.add_argument("--listed-at", help="listing date YYYY-MM-DD, needed the first time")
    fe.add_argument("--trades-pages", type=int, default=0, help="also fetch N pages of trades")
    fe.add_argument("--no-build", action="store_true", help="don't build a dataset version")
    fe.add_argument("--config", default="config", help="config root (data quality, knowledge)")
    fe.add_argument("--root", help="data store (default $FIRM_DATA_ROOT or ./data)")
    fe.add_argument("--dry-run", action="store_true", help="print the requests, download nothing")
    fe.set_defaults(func=_cmd_fetch)

    up = data.add_parser(
        "update", help="bring every series up to date, from the warehouse or its provider"
    )
    up.add_argument("--provider", help="only this provider")
    up.add_argument("--symbol", help="only this provider symbol")
    up.add_argument("--tf", help="only this timeframe")
    up.add_argument("--warehouse", help="warehouse root (default $FD_DATA_ROOT)")
    up.add_argument("--no-build", action="store_true", help="don't build dataset versions")
    up.add_argument("--config", default="config", help="config root (data quality, knowledge)")
    up.add_argument("--root", help="data store (default $FIRM_DATA_ROOT or ./data)")
    up.add_argument("--dry-run", action="store_true", help="show what would be fetched")
    up.set_defaults(func=_cmd_update)
