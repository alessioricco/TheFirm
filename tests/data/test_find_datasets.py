"""Which dataset versions hold bars for an instrument and timeframe (researchers pick one)."""

from firm.data.dataset import find_datasets


def test_finds_the_synthetic_series(dataset) -> None:
    root, version = dataset
    found = find_datasets(root, "BTC-USD", "1d")
    assert (version, "kraken", 2000) in found
    assert find_datasets(root, "BTC-USD", "1h") == []
    assert find_datasets(root, "ETH-USD", "1d") == []


def _manifest(root, version, *files) -> None:
    import json

    (root / "datasets").mkdir(parents=True, exist_ok=True)
    body = {
        "dataset_version": version,
        "normalizer_version": "n-test",
        "files": [
            {
                "path": f"normalized/{version}/{i}.parquet",
                "sha256": "0" * 64,
                "rows": rows,
                "kind": "bars",
                "venue": venue,
                "instrument": "BTC-USD",
                "tf": "1d",
                "quality_rule": rule,
            }
            for i, (venue, rows, rule) in enumerate(files)
        ],
        "reference": [],
    }
    (root / "datasets" / f"{version}.json").write_text(json.dumps(body))


def test_clean_versions_come_first_then_the_longest_history(tmp_path) -> None:
    # an older version without the data-quality rule may still hold a bad bar
    _manifest(tmp_path, "ds-old-no-rule", ("coinbase", 5000, None))
    _manifest(tmp_path, "ds-clean-4000", ("coinbase", 4000, "q-v1-ratio20"))
    _manifest(tmp_path, "ds-clean-4100", ("coinbase", 4100, "q-v1-ratio20"))
    # a series is clean only if every one of its files is
    _manifest(tmp_path, "ds-half-clean", ("kraken", 3000, "q-v1-ratio20"), ("kraken", 3000, None))
    assert find_datasets(tmp_path, "BTC-USD", "1d") == [
        ("ds-clean-4100", "coinbase", 4100),
        ("ds-clean-4000", "coinbase", 4000),
        ("ds-half-clean", "kraken", 6000),
        ("ds-old-no-rule", "coinbase", 5000),
    ]
