import pytest

from ctc.__main__ import main
from ctc.config import load_settings

FAKE_TOKEN = "123456:fake-test-value"
VARS = ("TELEGRAM_BOT_TOKEN", "ALLOWED_USER_ID", "CTC_DATA_DIR", "CTC_PROJECTS_FILE", "CLAUDE_BIN")


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    for name in VARS:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / ".env"
    monkeypatch.setenv("CTC_ENV_FILE", str(path))
    return path


def test_loads_from_env_file_and_masks_token(env_file):
    env_file.write_text(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\nALLOWED_USER_ID=42\n")

    settings = load_settings()

    assert settings.telegram_bot_token.get_secret_value() == FAKE_TOKEN
    assert settings.allowed_user_id == 42
    assert settings.claude_bin == "claude"
    assert "~" not in str(settings.ctc_data_dir)
    assert "~" not in str(settings.ctc_projects_file)
    assert FAKE_TOKEN not in repr(settings)
    assert FAKE_TOKEN not in str(settings.model_dump())


def test_environment_overrides_env_file(env_file, monkeypatch):
    env_file.write_text(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\nALLOWED_USER_ID=42\n")
    monkeypatch.setenv("ALLOWED_USER_ID", "7")

    assert load_settings().allowed_user_id == 7


def test_missing_settings_exit_2(env_file, capsys):
    assert main([]) == 2
    err = capsys.readouterr().err
    assert "TELEGRAM_BOT_TOKEN (missing)" in err
    assert "ALLOWED_USER_ID (missing)" in err


def test_invalid_value_is_not_echoed(env_file, capsys):
    env_file.write_text(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\nALLOWED_USER_ID=not-a-number\n")

    assert main([]) == 2
    err = capsys.readouterr().err
    assert "ALLOWED_USER_ID (invalid)" in err
    assert "not-a-number" not in err
    assert FAKE_TOKEN not in err


def test_retry_settings_are_configurable_and_checked(env_file, monkeypatch, capsys):
    from ctc.retry import RetryPolicy

    env_file.write_text(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\nALLOWED_USER_ID=42\n")
    policy = RetryPolicy.from_settings(load_settings())
    assert (policy.backoff_s, policy.limit_probe_s) == ((120, 600, 1800), 1800)

    monkeypatch.setenv("CTC_RETRY_BACKOFF_MINUTES", "1,5")
    monkeypatch.setenv("CTC_LIMIT_PROBE_MINUTES", "15")
    policy = RetryPolicy.from_settings(load_settings())
    assert (policy.backoff_s, policy.max_retries, policy.limit_probe_s) == ((60, 300), 2, 900)

    monkeypatch.setenv("CTC_RETRY_BACKOFF_MINUTES", "soon")
    assert main([]) == 2
    assert "CTC_RETRY_BACKOFF_MINUTES (invalid)" in capsys.readouterr().err
