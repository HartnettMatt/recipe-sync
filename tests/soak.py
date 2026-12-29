#!/usr/bin/env python3
"""Soak test: random edits on both sides while the daemon is killed and
GitHub drops out, then proof that nothing was lost.

    python3 tests/soak.py --minutes 10

Runs the real daemon (`python -m recipe_sync run`) against a bare
repository standing in for GitHub. At the same time:

  * a website editor saves recipes and photos the way CookCLI does (hidden
    temp file, then rename): edits, new recipes, deletions, photo uploads;
  * a GitHub editor commits edits, additions and deletions straight to the
    branch, racing the daemon's pushes;
  * chaos: the daemon is killed with SIGKILL at random moments and
    restarted, and GitHub becomes unreachable for a while.

The website editor behaves like a person who comes back to a recipe later:
it does not touch a file again until its last version has reached GitHub.
(A version replaced within the quiet period is never seen by any sync, by
design, so it could not be expected in history.)

At the end, with the editors stopped, it waits for the sides to settle and
checks that they are identical, that every version either editor ever wrote
is in the history of GitHub's branch, that every GitHub commit is still
there (no force push), and that the daemon is healthy with no leftovers.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from helpers import ROOT, GitHub, Web  # noqa: E402

from recipe_sync.files import TEMP_PREFIX, blob_sha  # noqa: E402
from recipe_sync.state import health  # noqa: E402

FOLDERS = ["Breakfast", "Dinner", "Sides", "Soups", "Desserts", "Basics"]


class Soak:
    def __init__(self, workdir: Path, minutes: float, seed: int):
        self.rng = random.Random(seed)
        self.workdir = workdir
        self.deadline = time.monotonic() + minutes * 60
        self.github = GitHub(workdir / "github.git")
        self.remote_link = workdir / "network" / "github.git"  # what the daemon uses
        self.remote_link.parent.mkdir()
        os.symlink(self.github.path, self.remote_link)
        self.web = Web(workdir / "recipes")
        self.state = workdir / "state"
        self.log_path = workdir / "daemon.log"
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.web_versions: list[tuple[str, str]] = []
        self.github_versions: list[tuple[str, str]] = []
        self.github_commits: list[str] = []
        self.counts = {"web_edits": 0, "web_adds": 0, "web_deletes": 0, "web_photos": 0, "github_commits": 0,
                       "github_push_races": 0, "kills": 0, "outages": 0}
        self.proc: subprocess.Popen | None = None
        self.next_id = 0

    # ------------------------------------------------------------------

    def start_daemon(self) -> None:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(ROOT),
               "PYTHONDONTWRITEBYTECODE": "1", "REPO_URL": str(self.remote_link),
               "RECIPES_DIR": str(self.web.root), "STATE_DIR": str(self.state),
               "POLL_SECONDS": "0.5", "QUIET_SECONDS": "1.5"}
        log = open(self.log_path, "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", "recipe_sync", "run"], env=env, stdout=log,
                                     stderr=subprocess.STDOUT)
        log.close()

    def kill_daemon(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait()

    def name(self, folder: str, ext: str) -> str:
        self.next_id += 1
        return f"{folder}/Recipe {self.next_id:04}{ext}"

    def captured(self, data: bytes) -> bool:
        return subprocess.run(["git", f"--git-dir={self.github.path}", "cat-file", "-e", blob_sha(data)],
                              capture_output=True).returncode == 0

    # ------------------------------------------------------------------
    # Seed

    def seed(self) -> None:
        files: dict[str, bytes] = {"README.md": b"# Recipes\n", "config/aisle.conf": b"[produce]\nonion\n",
                                   "Basics/.gitkeep": b""}
        for i in range(30):
            files[self.name(self.rng.choice(FOLDERS), ".cook")] = f"Recipe {i}\n\nMix @flour{{{i}%g}}.\n".encode()
        for _ in range(6):
            files[self.name(self.rng.choice(FOLDERS), ".jpg")] = self.rng.randbytes(self.rng.randint(1000, 40000))
        self.github_commits.append(self.github.commit(files, "Seed", parent=None))
        self.github_versions += [(p, blob_sha(d)) for p, d in files.items()]

    # ------------------------------------------------------------------
    # The website

    def web_editor(self) -> None:
        while not self.stop.is_set():
            for _ in range(self.rng.randint(1, 3)):
                try:
                    self.web_action()
                except FileNotFoundError:
                    pass  # the file went away (GitHub deleted it) as we chose it
            self.stop.wait(self.rng.uniform(0.2, 5.0))

    def web_action(self) -> None:
        files = self.web.files()
        settled = [p for p, d in files.items() if self.captured(d)]
        roll = self.rng.random()
        if roll < 0.5 and settled:
            path = self.rng.choice(settled)
            if path.endswith(".cook"):
                data = self.web.read(path) + f"Website step {self.rng.randint(0, 10**9)}.\n".encode()
            else:
                data = self.rng.randbytes(self.rng.randint(1000, 40000))
            self.web.write(path, data)
            self.record_web(path, data, "web_edits")
        elif roll < 0.7:
            path = self.name(self.rng.choice(FOLDERS), ".cook")
            data = f"New website recipe {self.next_id}\n\nBoil @water{{1%l}}.\n".encode()
            self.web.write(path, data)
            self.record_web(path, data, "web_adds")
        elif roll < 0.8 and len(settled) > 10:
            path = self.rng.choice(settled)
            self.web.delete(path)
            self.counts["web_deletes"] += 1
        else:
            cooks = [p for p in files if p.endswith(".cook")]
            if cooks:
                path = self.rng.choice(cooks)[:-5] + self.rng.choice([".jpg", ".png", ".webp"])
                if path in files and path not in settled:
                    return
                data = self.rng.randbytes(self.rng.randint(5000, 200000))
                self.web.write(path, data)
                self.record_web(path, data, "web_photos")

    def record_web(self, path: str, data: bytes, kind: str) -> None:
        with self.lock:
            self.web_versions.append((path, blob_sha(data)))
            self.counts[kind] += 1

    # ------------------------------------------------------------------
    # GitHub

    def github_editor(self) -> None:
        while not self.stop.wait(self.rng.uniform(1.0, 6.0)):
            for _attempt in range(10):
                head = self.github.head()
                files = self.github.synced()
                changes: dict[str, bytes | None] = {}
                roll = self.rng.random()
                cooks = [p for p in files if p.endswith(".cook")]
                if roll < 0.55 and cooks:
                    path = self.rng.choice(cooks)
                    changes[path] = files[path] + f"GitHub tweak {self.rng.randint(0, 10**9)}.\n".encode()
                elif roll < 0.8:
                    changes[self.name(self.rng.choice(FOLDERS), ".cook")] = \
                        f"GitHub recipe {self.next_id}\n\nBake @bread{{1}}.\n".encode()
                elif roll < 0.88 and len(cooks) > 15:
                    changes[self.rng.choice(cooks)] = None
                else:
                    changes[self.name(self.rng.choice(FOLDERS), ".png")] = self.rng.randbytes(8000)
                    if self.rng.random() < 0.5:
                        changes["README.md"] = f"# Recipes\n\nUpdated {time.time()}\n".encode()
                try:
                    commit = self.github.commit(changes, "Edit on GitHub", parent=head)
                except RuntimeError:
                    self.counts["github_push_races"] += 1
                    continue  # the daemon pushed in between: start again from the new head
                if not self.github.is_ancestor(head, commit):
                    raise AssertionError("the GitHub editor lost history")
                with self.lock:
                    self.github_commits.append(commit)
                    self.github_versions += [(p, blob_sha(d)) for p, d in changes.items() if d is not None]
                    self.counts["github_commits"] += 1
                break

    # ------------------------------------------------------------------
    # Chaos

    def chaos(self) -> None:
        next_kill = time.monotonic() + self.rng.uniform(20, 60)
        next_outage = time.monotonic() + self.rng.uniform(40, 90)
        while not self.stop.wait(0.2):
            now = time.monotonic()
            if now >= next_kill:
                self.kill_daemon()
                self.counts["kills"] += 1
                self.stop.wait(self.rng.uniform(0, 2))
                self.start_daemon()
                next_kill = now + self.rng.uniform(20, 60)
            if now >= next_outage:
                os.unlink(self.remote_link)
                self.counts["outages"] += 1
                self.stop.wait(self.rng.uniform(5, 25))
                os.symlink(self.github.path, self.remote_link)
                next_outage = time.monotonic() + self.rng.uniform(40, 90)

    # ------------------------------------------------------------------

    def run(self) -> dict:
        self.seed()
        self.start_daemon()
        threads = [threading.Thread(target=t, daemon=True) for t in (self.web_editor, self.github_editor, self.chaos)]
        for t in threads:
            t.start()
        while time.monotonic() < self.deadline:
            time.sleep(1)
            if self.proc and self.proc.poll() is not None and not self.stop.is_set():
                # Exited without being killed by chaos: give chaos a moment, then check.
                time.sleep(3)
                if self.proc.poll() is not None:
                    raise AssertionError(f"the daemon exited by itself with {self.proc.returncode}")
        self.stop.set()
        for t in threads:
            t.join()
        if not os.path.lexists(self.remote_link):
            os.symlink(self.github.path, self.remote_link)
        if self.proc is None or self.proc.poll() is not None:
            self.start_daemon()
        settled_after = self.settle()
        report = self.verify()
        report["settled_after_seconds"] = settled_after
        self.kill_daemon()
        return report

    def settle(self, timeout: float = 300) -> float:
        start = time.monotonic()
        stable_since = None
        while time.monotonic() - start < timeout:
            same = self.web.files() == self.github.synced()
            if same:
                stable_since = stable_since or time.monotonic()
                if time.monotonic() - stable_since >= 10:
                    return round(time.monotonic() - start, 1)
            else:
                stable_since = None
            time.sleep(0.5)
        raise AssertionError("the two sides did not settle within 5 minutes")

    def verify(self) -> dict:
        problems = []
        web, remote = self.web.files(), self.github.synced()
        if web != remote:
            problems.append("the website folder and GitHub differ")
        history = self.github.blobs_in_history()
        lost_web = [(p, s) for p, s in self.web_versions if s not in history]
        lost_github = [(p, s) for p, s in self.github_versions if s not in history]
        if lost_web:
            problems.append(f"{len(lost_web)} website versions are not in history: {lost_web[:5]}")
        if lost_github:
            problems.append(f"{len(lost_github)} GitHub versions are not in history: {lost_github[:5]}")
        dropped = [c for c in self.github_commits if not self.github.is_ancestor(c)]
        if dropped:
            problems.append(f"{len(dropped)} GitHub commits are no longer in the branch (force push?)")
        leftovers = [str(p) for p in self.web.root.rglob(TEMP_PREFIX + "*")]
        if leftovers:
            problems.append(f"temp files left in the folder: {leftovers}")
        if (self.state / "apply-journal.json").exists():
            problems.append("the apply journal was not cleared")
        unhealthy = health(self.state / "status.json", time.time())
        if unhealthy:
            problems.append(f"unhealthy at the end: {unhealthy}")
        log = self.log_path.read_text(errors="replace")
        log_counts = {
            "conflicts_alerted": log.count("Recipe sync: conflicting edits"),
            "kept_in_between_copies": log.count("kept an extra copy"),
            "pushes": log.count("Pushed "),
            "merges": log.count("Merged GitHub changes"),
            "web_commits": log.count("Committed website changes"),
            "push_rejected_and_retried": log.count("GitHub changed while we were pushing"),
            "github_unreachable_events": log.count("GitHub problem (unreachable)"),
            "recovered_after_crash": log.count("Recovered ") + log.count("Removed a lock file"),
            "files_left_for_next_cycle": log.count("Left "),
            "safety_stops": log.count("Syncing stopped"),
            "cycle_errors": log.count("A sync cycle failed"),
            "tracebacks": log.count("Traceback"),
        }
        if log_counts["safety_stops"] or log_counts["cycle_errors"] or log_counts["tracebacks"]:
            problems.append("the daemon log has safety stops, errors or tracebacks")
        commits = self.github.log()
        return {
            "result": "PASS" if not problems else "FAIL",
            "problems": problems,
            "activity": self.counts,
            "daemon": log_counts,
            "final_files_each_side": len(web),
            "commits_on_github": len(commits),
            "merge_commits_on_github": sum(len(c["parents"]) > 1 for c in commits),
            "website_versions_checked": len(self.web_versions),
            "github_versions_checked": len(self.github_versions),
            "github_commits_checked": len(self.github_commits),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--minutes", type=float, default=10)
    parser.add_argument("--seed", type=int, default=int(time.time()))
    parser.add_argument("--workdir", type=Path, help="keep everything here (default: a temp folder, removed on pass)")
    args = parser.parse_args()
    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="recipe-sync-soak-"))
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"Soak test for {args.minutes:g} minutes, random seed {args.seed}, in {workdir}", flush=True)
    soak = Soak(workdir, args.minutes, args.seed)
    try:
        report = soak.run()
    except BaseException:
        soak.kill_daemon()
        raise
    report["seed"] = args.seed
    report["workdir"] = str(workdir)
    print(json.dumps(report, indent=2))
    if report["result"] == "PASS" and not args.workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
