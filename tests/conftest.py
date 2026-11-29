import pytest


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """No test may open the real ~/.local/share/ctc/ctc.db (Settings reads CTC_DATA_DIR)."""
    monkeypatch.setenv("CTC_DATA_DIR", str(tmp_path / "ctc-data"))
