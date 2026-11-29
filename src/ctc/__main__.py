"""Entry point: `python -m ctc`."""

import argparse
import fcntl
import logging
import os
import sys
from pathlib import Path

from telegram.error import InvalidToken

from ctc import __version__
from ctc.bot import build_application
from ctc.config import ConfigError, Settings, load_settings
from ctc.notifier import RedactingFormatter, Redactor

LOCK_FILE = "ctc.lock"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(redactor: Redactor) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(redactor, LOG_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # httpx logs every request URL at INFO, and Telegram URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def lock_instance(data_dir: Path) -> int | None:
    """Take the one-bot-per-data-directory lock. Returns the open file descriptor (the lock
    lasts as long as it stays open), or None if another bot holds it.

    Without it a second bot would "recover" the first one's running job at startup and kill its
    claude process."""
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    data_dir.chmod(0o700)  # holds the database and the permission socket
    fd = os.open(data_dir / LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def run_bot(settings: Settings) -> int:
    redactor = Redactor(settings.telegram_bot_token.get_secret_value(), settings.allowed_user_id)
    setup_logging(redactor)
    log = logging.getLogger("ctc")
    lock = lock_instance(settings.ctc_data_dir)
    if lock is None:
        print(
            f"Another ctc is already running with data directory {settings.ctc_data_dir}.",
            file=sys.stderr,
        )
        return 2
    try:
        app, _ = build_application(settings, redactor)
        log.info("ctc %s polling (messages sent while offline are dropped)", __version__)
        # drop_pending_updates: an old `run` must not start hours later, when the PC comes back.
        app.run_polling(
            allowed_updates=["message", "callback_query"],
            drop_pending_updates=True,
            bootstrap_retries=-1,
        )
    except InvalidToken:
        print("Configuration error: Telegram rejected TELEGRAM_BOT_TOKEN.", file=sys.stderr)
        return 2
    except Exception:  # through the redacting formatter, not Python's raw traceback printer
        log.exception("ctc crashed")
        return 1
    finally:
        os.close(lock)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ctc", description="Claude Telegram Control")
    parser.add_argument("--version", action="version", version=f"ctc {__version__}")
    parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2

    return run_bot(settings)


if __name__ == "__main__":
    sys.exit(main())
