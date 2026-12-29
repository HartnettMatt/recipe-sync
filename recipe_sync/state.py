"""The status file, the single-copy lock, and alerts."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
import urllib.request
from pathlib import Path
from typing import Callable

from .files import atomic_write

log = logging.getLogger(__name__)

Sender = Callable[[str, str], None]  # (title, message)


class AlreadyRunning(Exception):
    pass


class Lock:
    """An exclusive flock on /state/lock. The kernel drops it when the
    process (and every git child it handed the descriptor to) has exited, so
    a crash never leaves a stale lock behind."""

    def __init__(self, path: Path):
        self.path = path
        self.fd: int | None = None

    def acquire(self, wait_seconds: float = 60.0) -> None:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise AlreadyRunning(
                        f"another copy of recipe-sync is using {self.path.parent}; only one may run") from None
                time.sleep(0.2)
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def default_status() -> dict:
    return {
        "last_cycle_completed": None,  # epoch seconds
        "unreachable_since": None,
        "backoff_seconds": 0,
        "next_network_attempt": 0,
        "stops": {},                   # kind -> {message, token, since}
        "alerts": {},                  # key -> {active, last_sent}
        "outbox": [],                  # alerts not delivered yet
    }


class Status:
    def __init__(self, path: Path):
        self.path = path
        self.data = default_status()
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            log.warning("The status file was unreadable; starting a new one")

    def save(self) -> None:
        atomic_write(self.path, json.dumps(self.data, indent=1, sort_keys=True).encode())

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value


def health(status_path: Path, now: float, stale_after: float = 300, unreachable_after: float = 3600) -> list[str]:
    """Reasons the container is unhealthy; empty when healthy."""
    try:
        with open(status_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ["no status yet"]
    reasons = [f"stopped for safety: {stop.get('message', kind)}" for kind, stop in (data.get("stops") or {}).items()]
    last = data.get("last_cycle_completed")
    if not last or now - last > stale_after:
        reasons.append("no sync cycle has completed in the last 5 minutes")
    since = data.get("unreachable_since")
    if since and now - since >= unreachable_after:
        reasons.append("GitHub has been unreachable for over an hour")
    return reasons


def ntfy_sender(url: str) -> Sender:
    def send(title: str, message: str) -> None:
        request = urllib.request.Request(
            url, data=message.encode("utf-8"), method="POST",
            # Header values must be ASCII; titles are fixed English strings.
            headers={"Title": title.encode("ascii", "replace").decode(), "Tags": "warning", "Priority": "high"},
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    return send


class Alerts:
    """At most one alert per problem per 6 hours, and one message when it clears.

    Alerts wait in an outbox in the status file until they are delivered, so
    an alert raised while the internet is down is sent when it comes back.
    """

    def __init__(self, status: Status, clock: Callable[[], float], sender: Sender | None,
                 repeat_seconds: float = 6 * 3600):
        self.status = status
        self.clock = clock
        self.sender = sender
        self.repeat = repeat_seconds

    def problem(self, key: str, title: str, message: str) -> None:
        """An ongoing problem. Repeats at most every 6 hours while it lasts."""
        now = self.clock()
        known = self.status["alerts"].get(key)
        if known and known.get("active") and now - known.get("last_sent", 0) < self.repeat:
            return
        self.status["alerts"][key] = {"active": True, "last_sent": now}
        self._queue(title, message)

    def event(self, key: str, title: str, message: str) -> None:
        """Something that happened once (such as a conflict). Same 6-hour limit."""
        now = self.clock()
        known = self.status["alerts"].get(key)
        if known and now - known.get("last_sent", 0) < self.repeat:
            return
        self.status["alerts"][key] = {"active": False, "last_sent": now}
        self._queue(title, message)

    def resolved(self, key: str, message: str) -> None:
        known = self.status["alerts"].get(key)
        if known and known.get("active"):
            del self.status["alerts"][key]
            self._queue("Recipe sync: problem cleared", message)

    def _queue(self, title: str, message: str) -> None:
        log.warning("ALERT %s: %s", title, message)
        if self.sender is None:
            return
        outbox = self.status["outbox"]
        outbox.append({"title": title, "message": message, "created": self.clock()})
        del outbox[:-50]  # never let a long outage grow this without limit

    def forget_old(self) -> None:
        now = self.clock()
        alerts = self.status["alerts"]
        for key in [k for k, v in alerts.items() if not v.get("active") and now - v.get("last_sent", 0) > self.repeat]:
            del alerts[key]

    def flush(self) -> None:
        if self.sender is None:
            return
        outbox = self.status["outbox"]
        while outbox:
            item = outbox[0]
            try:
                self.sender(item["title"], item["message"])
            except Exception as e:  # noqa: BLE001 - an alert failure must never stop syncing
                log.warning("Could not send an alert (%s); will retry", type(e).__name__)
                return
            outbox.pop(0)
