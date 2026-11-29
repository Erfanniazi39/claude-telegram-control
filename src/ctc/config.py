"""Settings loaded from the environment and an optional env file.

Real environment variables win over values in the env file.
"""

import os
from pathlib import Path

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ENV_FILE = "~/.config/ctc/.env"


class ConfigError(Exception):
    """Configuration is missing or invalid. The message never contains values."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_ignore_empty=True, extra="ignore")

    telegram_bot_token: SecretStr
    allowed_user_id: int
    ctc_data_dir: Path = Field(default=Path("~/.local/share/ctc"), validate_default=True)
    ctc_projects_file: Path = Field(
        default=Path("~/.config/ctc/projects.yaml"), validate_default=True
    )
    claude_bin: str = "claude"

    @field_validator("ctc_data_dir", "ctc_projects_file")
    @classmethod
    def _expand_user(cls, value: Path) -> Path:
        return value.expanduser()


def env_file_path() -> Path:
    return Path(os.environ.get("CTC_ENV_FILE") or DEFAULT_ENV_FILE).expanduser()


def load_settings() -> Settings:
    env_file = env_file_path()
    try:
        return Settings(_env_file=env_file)
    except ValidationError as exc:
        # Only field names and error types: input values may be secrets.
        problems = ", ".join(
            f"{str(err['loc'][0]).upper()} ({'missing' if err['type'] == 'missing' else 'invalid'})"
            for err in exc.errors()
        )
        raise ConfigError(
            f"Configuration error: {problems}. Set it in the environment or in {env_file}."
        ) from None
