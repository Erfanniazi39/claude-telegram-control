"""Entry point: `python -m ctc`."""

import argparse
import logging
import sys

from telegram.error import InvalidToken

from ctc import __version__
from ctc.bot import build_application
from ctc.config import ConfigError, Settings, load_settings
from ctc.notifier import RedactingFormatter, Redactor

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(redactor: Redactor) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(redactor, LOG_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # httpx logs every request URL at INFO, and Telegram URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def run_bot(settings: Settings) -> int:
    redactor = Redactor(settings.telegram_bot_token.get_secret_value(), settings.allowed_user_id)
    setup_logging(redactor)
    log = logging.getLogger("ctc")
    try:
        app, _ = build_application(settings, redactor)
        log.info("ctc %s polling (messages sent while offline are dropped)", __version__)
        # drop_pending_updates: an old `run` must not start hours later, when the PC comes back.
        app.run_polling(
            allowed_updates=["message"], drop_pending_updates=True, bootstrap_retries=-1
        )
    except InvalidToken:
        print("Configuration error: Telegram rejected TELEGRAM_BOT_TOKEN.", file=sys.stderr)
        return 2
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
