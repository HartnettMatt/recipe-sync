"""Command line: recipe-sync [run | once | health | status | allow-once TOKEN]."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .config import Config, ConfigError
from .files import atomic_write
from .state import AlreadyRunning, health


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="recipe-sync", description="Two-way sync of a recipe folder with GitHub.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="sync forever (the default)")
    sub.add_parser("once", help="run one sync cycle now and exit")
    sub.add_parser("health", help="exit 0 if healthy, 1 if not (used by the Docker HEALTHCHECK)")
    sub.add_parser("status", help="show the status file")
    allow = sub.add_parser("allow-once", help="let one stopped action go ahead (see the README)")
    allow.add_argument("token", help="the token named in the alert or in `recipe-sync status`")
    args = parser.parse_args(argv)
    command = args.command or "run"

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z")
    state_dir = Path(os.environ.get("STATE_DIR", "/state"))

    if command == "health":
        reasons = health(state_dir / "status.json", time.time())
        print("healthy" if not reasons else "unhealthy: " + "; ".join(reasons))
        return 1 if reasons else 0
    if command == "status":
        try:
            print((state_dir / "status.json").read_text(encoding="utf-8"))
        except OSError as e:
            print(f"no status file: {e.strerror}", file=sys.stderr)
            return 1
        return 0
    if command == "allow-once":
        return allow_once(state_dir, args.token)

    try:
        config = Config.from_env()
    except ConfigError as e:
        logging.error("Configuration problem: %s", e)
        return 2

    from .sync import Syncer
    syncer = Syncer(config)
    try:
        syncer.start()
    except AlreadyRunning as e:
        logging.error("%s", e)
        return 3
    try:
        if command == "once":
            return 0 if syncer.cycle() else 1
        stopping = threading.Event()

        def request_stop(signum, _frame):
            logging.info("Received signal %d; stopping after the current cycle", signum)
            stopping.set()

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
        logging.info("recipe-sync %s: polling every %gs, waiting for %gs of quiet",
                     __version__, config.poll_seconds, config.quiet_seconds)
        syncer.run_forever(stopping)
        return 0
    finally:
        syncer.close()


def allow_once(state_dir: Path, token: str) -> int:
    try:
        data = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("No status file: recipe-sync has not run yet.", file=sys.stderr)
        return 1
    for kind, stop in (data.get("stops") or {}).items():
        if stop.get("token") == token:
            atomic_write(state_dir / "allow-once", (token + "\n").encode())
            print(f"Allowed once: {stop.get('message')}")
            print("It will happen in the next sync cycle. Any other or later problem stops syncing again.")
            return 0
    print(f"No current safety stop has the token {token!r}. Current stops:", file=sys.stderr)
    for kind, stop in (data.get("stops") or {}).items():
        print(f"  {kind}: token {stop.get('token') or '(cannot be overridden)'}: {stop.get('message')}",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
