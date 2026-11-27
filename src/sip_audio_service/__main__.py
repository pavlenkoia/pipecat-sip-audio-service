"""Run the SIP audio service."""

import argparse
import asyncio
import logging
import signal
import sys

from .config import load_settings
from .sip import serve


def main() -> int:
    parser = argparse.ArgumentParser(description="Pipecat SIP record-and-replay service")
    parser.add_argument("--config", required=True, help="YAML configuration file")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = load_settings(args.config)
        asyncio.run(_run(settings))
    except (OSError, ValueError) as exc:
        print(f"Startup error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


async def _run(settings) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await serve(settings, stop)


if __name__ == "__main__":
    raise SystemExit(main())
