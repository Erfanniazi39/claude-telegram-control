"""Entry point: `python -m ctc`."""

import argparse
import sys

from ctc import __version__
from ctc.config import ConfigError, load_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ctc", description="Claude Telegram Control")
    parser.add_argument("--version", action="version", version=f"ctc {__version__}")
    parser.parse_args(argv)

    try:
        load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2

    # The bot itself arrives in a later task.
    print(f"ctc {__version__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
