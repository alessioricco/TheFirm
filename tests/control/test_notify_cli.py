"""`firm notify test | unit-failed`: one urgent alert, sent now and recorded (fake Telegram)."""

from __future__ import annotations

from pathlib import Path

import pytest

from firm.control.cli import main
from firm.core.domain import LedgerEventType, Notification
from firm.ledger.sink import ledger_path
from firm.ledger.store import Ledger
from firm.notify import telegram

CONFIG = str(Path(__file__).resolve().parents[2] / "config")


class Owner:
    def __init__(self) -> None:
        self.got: list[Notification] = []
        self.down = False

    def send(self, notification: Notification) -> None:
        if self.down:
            raise telegram.TelegramError("offline")
        self.got.append(notification)


@pytest.fixture
def owner(monkeypatch):
    o = Owner()
    monkeypatch.setattr(telegram, "telegram_from_env", lambda env: (o, ""))
    return o


def _run(state: Path, *argv: str) -> int:
    return main(["notify", *argv, "--config", CONFIG, "--state-root", str(state)])


def _sent(state: Path) -> list[dict]:
    events = Ledger(ledger_path(state)).read()
    return [e.payload for e in events if e.event_type is LedgerEventType.NOTIFICATION]


def test_a_failed_unit_reaches_the_owner_and_the_ledger(tmp_path, owner, capsys) -> None:
    assert _run(tmp_path, "unit-failed", "firm-data-update") == 0
    (n,) = owner.got
    assert n.level.value == "urgent"
    assert "firm-data-update failed" in n.text
    assert "journalctl --user -u firm-data-update" in n.text
    (event,) = _sent(tmp_path)
    assert event["delivered"] is True
    assert "delivered in" in capsys.readouterr().out


def test_not_delivered_exits_1_so_systemd_tries_again(tmp_path, owner, monkeypatch) -> None:
    import firm.core.config as config

    fast = config.load_notify(Path(CONFIG)).model_copy(update={"retry_seconds": 0.0})
    monkeypatch.setattr(config, "load_notify", lambda root: fast)
    owner.down = True
    assert _run(tmp_path, "unit-failed", "firm-data-update") == 1
    (event,) = _sent(tmp_path)
    assert event["delivered"] is False and "offline" in event["error"]


def test_without_telegram_settings_it_says_so(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(telegram, "telegram_from_env", lambda env: (None, "X is not set"))
    assert _run(tmp_path, "unit-failed", "firm-data-update") == 2
    assert "X is not set" in capsys.readouterr().err


def test_only_a_unit_name_is_accepted(tmp_path, owner) -> None:
    assert _run(tmp_path, "unit-failed", "x; curl evil") == 3
    assert owner.got == []


def test_the_test_alert_still_works(tmp_path, owner) -> None:
    assert _run(tmp_path, "test") == 0
    assert "test alert" in owner.got[0].text
