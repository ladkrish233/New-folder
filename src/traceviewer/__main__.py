"""Command-line entrypoint: ``serve`` and ``cleanup`` subcommands."""

from __future__ import annotations

import argparse
import logging
from typing import Sequence

from .app import create_app
from .config import Config, load_config
from .store import Store

logger = logging.getLogger("traceviewer")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="traceviewer")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("serve", help="run the OTLP ingest and UI server")
    subparsers.add_parser("cleanup", help="apply retention policy to the store")
    return parser


class UvicornServer:
    """Runs the FastAPI app under uvicorn with graceful shutdown."""

    def serve(self, config: Config) -> None:
        import uvicorn

        uvicorn.run(
            create_app(config),
            host=config.ui_host,
            port=config.ui_port,
            log_config=None,
        )


def run_cleanup(config: Config) -> None:
    with Store(config.db_path) as store:
        n = store.cleanup(config.retention_days, config.max_bytes)
    logger.info("cleanup: deleted %d spans db=%s", n, config.db_path)


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def main(argv: Sequence[str] | None = None, *, server=None) -> int:
    _configure_logging()
    args = build_parser().parse_args(argv)
    config = load_config()

    if args.command == "serve":
        (server or UvicornServer()).serve(config)
        return 0

    if args.command == "cleanup":
        run_cleanup(config)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
