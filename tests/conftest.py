import shutil
import tempfile
from pathlib import Path

import pytest
from harness import make_harness  # noqa: F401  (fixture shared by test_bot and e2e)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """No test may open the real ~/.local/share/ctc/ctc.db (Settings reads CTC_DATA_DIR)."""
    monkeypatch.setenv("CTC_DATA_DIR", str(tmp_path / "ctc-data"))


@pytest.fixture
def short_dir():
    """A folder with a short path: a Unix socket path must stay under 108 bytes, and pytest's
    tmp_path can be longer than that."""
    path = Path(tempfile.mkdtemp(prefix="ctc-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)
