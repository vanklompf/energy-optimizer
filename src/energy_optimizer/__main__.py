"""Entrypoint: run the app with a single Uvicorn worker (avoids duplicate scheduler jobs)."""

from __future__ import annotations

import logging

import uvicorn

from .config import get_settings
from .web import create_app

QUIET_LOGGERS = ("httpx", "apscheduler.executors.default", "uvicorn.access")


def configure_logging(level: str) -> None:
    """Configure application logging while suppressing repetitive success-path noise."""
    resolved_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=resolved_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    for logger_name in QUIET_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.WARNING)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.http_host,
        port=settings.http_port,
        workers=1,
        log_level=settings.log_level.lower(),
        access_log=False,
    )


if __name__ == "__main__":
    main()
