"""Run from the repository root with python -m backend.scheduler.worker --run."""
import argparse
import logging
import time

from .commitments import configured_rpc, poll


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true", required=True)
    parser.parse_args()
    rpc = configured_rpc()
    logging.basicConfig(level=logging.INFO)
    while True:
        start = time.monotonic()
        try:
            count = poll(rpc)
            if count:
                logging.info("Queued %d follow-up event(s)", count)
        except Exception as exc:
            # Never log transport payloads, headers, keys or exception messages.
            logging.error("Scheduler poll failed (%s)", type(exc).__name__)
        time.sleep(max(0, 10 - (time.monotonic() - start)))


if __name__ == "__main__":
    main()
