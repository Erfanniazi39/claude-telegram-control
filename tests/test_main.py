"""Startup guards in `python -m ctc`, and file permissions."""

import logging
import os
import stat

import pytest

from ctc import __main__ as main_module
from ctc.config import Settings
from ctc.db import DB_FILE, Store

TOKEN = "123456:" + "x" * 35


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        telegram_bot_token=TOKEN,
        allowed_user_id=4242424,
        ctc_data_dir=tmp_path / "data",
    )


@pytest.fixture(autouse=True)
def _restore_logging():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def test_database_files_are_owner_only(tmp_path):
    old = os.umask(0o022)
    try:
        store = Store(tmp_path / "data" / DB_FILE)
        store.set_kv("k", 1)
        names = sorted(p.name for p in (tmp_path / "data").iterdir())
        assert names == [DB_FILE, f"{DB_FILE}-shm", f"{DB_FILE}-wal"]
        assert {mode(tmp_path / "data" / n) for n in names} == {0o600}
        assert mode(tmp_path / "data") == 0o700
        store.close()
    finally:
        os.umask(old)


def test_a_world_readable_database_from_before_is_tightened(tmp_path):
    path = tmp_path / DB_FILE
    Store(path).close()
    os.chmod(path, 0o644)
    Store(path).close()
    assert mode(path) == 0o600


def test_second_instance_refuses_to_start(settings, monkeypatch, capsys):
    """Regression: a second bot would recover (and kill) the first one's running job."""
    built = []
    monkeypatch.setattr(main_module, "build_application", lambda *a: built.append(a))
    first = main_module.lock_instance(settings.ctc_data_dir)
    assert first is not None
    assert main_module.run_bot(settings) == 2
    assert built == []
    assert "already running" in capsys.readouterr().err
    os.close(first)
    again = main_module.lock_instance(settings.ctc_data_dir)
    assert again is not None
    os.close(again)


def test_a_crash_is_logged_without_the_token(settings, monkeypatch, capsys):
    def explode(*_args):
        raise RuntimeError(f"request to https://api.telegram.org/bot{TOKEN}/getMe failed")

    monkeypatch.setattr(main_module, "build_application", explode)
    assert main_module.run_bot(settings) == 1
    err = capsys.readouterr().err
    assert "ctc crashed" in err and "RuntimeError" in err
    assert TOKEN not in err
    lock = main_module.lock_instance(settings.ctc_data_dir)  # released again
    assert lock is not None
    os.close(lock)
