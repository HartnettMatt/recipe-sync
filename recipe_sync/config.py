"""Settings, read from environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


class ConfigError(Exception):
    pass


# Remotes recipe-sync will talk to. GitHub over SSH is the normal case; a local
# path is for tests and for a repository on the same machine.
GITHUB_SSH = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|ssh://git@ssh\.github\.com:443/)"
    r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(?:\.git)?/?$"
)
BRANCH = re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)(?!.*@\{)[A-Za-z0-9._/-]+(?<![./])$")


@dataclass(frozen=True)
class Config:
    repo_url: str
    branch: str = "main"
    poll_seconds: float = 60.0
    quiet_seconds: float = 60.0
    alert_url: str | None = None
    recipes_dir: Path = Path("/recipes")
    state_dir: Path = Path("/state")
    ssh_key: Path = Path("/ssh/id_ed25519")
    known_hosts: Path = Path("/etc/recipe-sync/github_known_hosts")
    # Fixed by the design; fields only so the tests can see them.
    busy_limit_seconds: float = 600.0       # snapshot anyway after 10 minutes of activity
    max_backoff_seconds: float = 900.0      # retry GitHub at least every 15 minutes
    stale_cycle_seconds: float = 300.0      # unhealthy if no cycle completed in 5 minutes
    unreachable_alarm_seconds: float = 3600.0  # unhealthy after an hour without GitHub
    alert_repeat_seconds: float = 6 * 3600.0

    @property
    def uses_ssh(self) -> bool:
        return not self.is_local_remote

    @property
    def is_local_remote(self) -> bool:
        return self.repo_url.startswith("/") or self.repo_url.startswith("file:///")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        repo_url = env.get("REPO_URL", "").strip()
        if not repo_url:
            raise ConfigError("REPO_URL is not set. Use the SSH address, e.g. git@github.com:you/recipes.git")
        if not (GITHUB_SSH.match(repo_url) or repo_url.startswith("/") or repo_url.startswith("file:///")):
            raise ConfigError(
                "REPO_URL must be a GitHub SSH address such as git@github.com:you/recipes.git "
                "(HTTPS is not supported: the deploy key only works over SSH)"
            )
        branch = env.get("BRANCH", "").strip() or "main"
        if not BRANCH.match(branch) or branch.endswith(".lock"):
            raise ConfigError(f"BRANCH {branch!r} is not a valid branch name")
        alert_url = env.get("ALERT_URL", "").strip() or None
        if alert_url and not re.match(r"^https?://[^\s/]+/\S+$", alert_url):
            raise ConfigError("ALERT_URL must be an ntfy topic address such as https://ntfy.sh/your-topic")
        return cls(
            repo_url=repo_url,
            branch=branch,
            poll_seconds=_seconds(env, "POLL_SECONDS", 60.0, minimum=0.1),
            quiet_seconds=_seconds(env, "QUIET_SECONDS", 60.0, minimum=0.0),
            alert_url=alert_url,
            # Paths are fixed in the container; the variables exist for tests.
            recipes_dir=Path(env.get("RECIPES_DIR", "/recipes")),
            state_dir=Path(env.get("STATE_DIR", "/state")),
            ssh_key=Path(env.get("SSH_KEY", "/ssh/id_ed25519")),
            known_hosts=Path(env.get("KNOWN_HOSTS", "/etc/recipe-sync/github_known_hosts")),
        )


def _seconds(env: Mapping[str, str], name: str, default: float, minimum: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number of seconds, not {raw!r}") from None
    if not value >= minimum or value > 86400:
        raise ConfigError(f"{name} must be between {minimum:g} and 86400 seconds")
    return value
