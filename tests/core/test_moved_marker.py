"""A store that moved to another machine refuses every write (one writer).

`firm.core.moved`: a `FIRM_MOVED` file in a state or data root (owner,
2026-12-21: the firm moved to another machine) makes the ledger, the verifier's state
and the data store refuse to write there, so a stray run on the old machine
can't fork the ledger. Reads still work, to compare the two copies.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from firm.core.domain import LedgerEventType
from firm.core.moved import MOVED_FILE, StoreMovedError, mark_moved, moved_to
from firm.data.store import write_once
from firm.ledger.store import Ledger
from firm.verify.state import OosVault

AT = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)


def test_a_moved_state_root_refuses_ledger_appends_but_still_reads(tmp_path) -> None:
    ledger = Ledger(tmp_path / "ledger.sqlite")
    ledger.append(LedgerEventType.OWNER_COMMAND, "before the move", {"n": 1})
    mark_moved(tmp_path, to="otherhost:/srv/firm/state", at=AT)
    assert moved_to(tmp_path / "ledger.sqlite") == "otherhost:/srv/firm/state"
    with pytest.raises(StoreMovedError, match="otherhost"):
        ledger.append(LedgerEventType.OWNER_COMMAND, "after the move", {"n": 2})
    assert [e.reason for e in ledger.read()] == ["before the move"]
    ledger.close()
    reopened = Ledger(tmp_path / "ledger.sqlite")  # opening to read is fine
    assert reopened.count() == 1
    reopened.close()


def test_a_moved_state_root_refuses_verifier_state_writes(tmp_path) -> None:
    mark_moved(tmp_path, to="otherhost", at=AT)
    with pytest.raises(StoreMovedError):
        OosVault(tmp_path).seal(
            strategy_id="s", scope="s|X|1d", candidate_key="k", result_sha256="0" * 64, at=AT
        )
    assert OosVault(tmp_path).events() == []


def test_a_moved_data_root_refuses_writes_anywhere_below_it(tmp_path) -> None:
    mark_moved(tmp_path, to="otherhost", at=AT)
    deep = tmp_path / "raw" / "provider=coinbase" / "kind=bars" / "x.json"
    with pytest.raises(StoreMovedError):
        write_once(deep, b"{}")
    assert not deep.exists()


def test_an_unmarked_root_writes_as_before(tmp_path) -> None:
    assert moved_to(tmp_path / "a" / "b") is None
    assert write_once(tmp_path / "a" / "b", b"x")
    assert not (tmp_path / MOVED_FILE).exists()


def test_the_marker_is_written_once(tmp_path) -> None:
    mark_moved(tmp_path, to="otherhost", at=AT)
    with pytest.raises(StoreMovedError, match="already"):
        mark_moved(tmp_path, to="elsewhere", at=AT)


def test_firm_state_mark_moved_is_a_dry_run_until_confirmed(tmp_path, capsys) -> None:
    from firm.control.cli import main

    data, state = tmp_path / "data", tmp_path / "state"
    data.mkdir()
    state.mkdir()
    args = ["state", "mark-moved", "--to", "otherhost:/srv/firm", "--root", str(data)]
    args += ["--state-root", str(state)]
    assert main(args) == 0
    assert moved_to(state) is None and moved_to(data) is None
    assert main([*args, "--confirm"]) == 0
    assert moved_to(state) == moved_to(data) == "otherhost:/srv/firm"
    assert "read-only" in capsys.readouterr().out
