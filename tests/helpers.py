"""Real Git repositories in temporary folders, standing in for GitHub and
the CookCLI web server."""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from recipe_sync.config import Config  # noqa: E402
from recipe_sync.files import TEMP_PREFIX, is_synced  # noqa: E402
from recipe_sync.sync import Syncer  # noqa: E402

GITHUB_USER = ("GitHub User", "user@example.com")


def git_env(index: Path | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": tempfile.gettempdir(),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": GITHUB_USER[0], "GIT_AUTHOR_EMAIL": GITHUB_USER[1],
        "GIT_COMMITTER_NAME": GITHUB_USER[0], "GIT_COMMITTER_EMAIL": GITHUB_USER[1],
    }
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    return env


class GitHub:
    """A bare repository edited the way the GitHub web editor would: each
    edit is a new commit on main, made without a work tree."""

    def __init__(self, path: Path):
        self.path = path
        subprocess.run(["git", "init", "--quiet", "--bare", "--template=", "--initial-branch=main", str(path)],
                       check=True, env=git_env())

    def git(self, *args: str, input: bytes | None = None, index: Path | None = None, check: bool = True) -> bytes:
        proc = subprocess.run(["git", f"--git-dir={self.path}", *args], input=input, capture_output=True,
                              env=git_env(index))
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {args} failed: {proc.stderr.decode(errors='replace')}")
        return proc.stdout

    def head(self) -> str | None:
        out = self.git("rev-parse", "--verify", "--quiet", "refs/heads/main^{commit}", check=False)
        return out.decode().strip() or None

    def commit(self, changes: dict[str, bytes | str | None], message: str = "Edit on GitHub",
               mode: str = "100644", parent: str | None | bool = True, force: bool = False) -> str:
        """Commit changes on top of main (None deletes a file). force=True
        replaces the branch whatever it holds, like a force push."""
        if parent is True:
            parent = self.head()
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "index"
            if parent:
                self.git("read-tree", parent, index=index)
            else:
                self.git("read-tree", "--empty", index=index)
            for path, data in changes.items():
                if data is None:
                    self.git("update-index", "-z", "--index-info", index=index,
                             input=b"0 " + b"0" * 40 + b"\t" + path.encode() + b"\0")
                else:
                    if isinstance(data, str):
                        data = data.encode()
                    sha = self.git("hash-object", "-w", "--stdin", input=data).decode().strip()
                    self.git("update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}", index=index)
            tree = self.git("write-tree", index=index).decode().strip()
        args = ["commit-tree", tree, "-m", message]
        if parent:
            args += ["-p", parent]
        commit = self.git(*args).decode().strip()
        # Like a push to GitHub: only if main is still where this edit started.
        if force:
            self.git("update-ref", "refs/heads/main", commit)
        else:
            self.git("update-ref", "refs/heads/main", commit, parent or "0" * 40)
        return commit

    def files(self, ref: str = "refs/heads/main") -> dict[str, bytes]:
        if self.head() is None:
            return {}
        out = self.git("ls-tree", "-r", "-z", "--full-tree", ref)
        result = {}
        for record in out.split(b"\0"):
            if record:
                meta, path = record.split(b"\t", 1)
                result[path.decode("utf-8", "surrogateescape")] = self.git("cat-file", "blob", meta.split()[2].decode())
        return result

    def synced(self) -> dict[str, bytes]:
        return {p: d for p, d in self.files().items() if is_synced(p)}

    def show(self, commit: str, path: str) -> bytes:
        return self.git("show", f"{commit}:{path}")

    def blobs_in_history(self) -> set[str]:
        if self.head() is None:
            return set()
        out = self.git("rev-list", "--objects", "refs/heads/main").decode()
        return {line.split()[0] for line in out.splitlines() if line}

    def is_ancestor(self, older: str, newer: str | None = None) -> bool:
        newer = newer or self.head()
        return subprocess.run(["git", f"--git-dir={self.path}", "merge-base", "--is-ancestor", older, newer],
                              env=git_env()).returncode == 0

    def log(self) -> list[dict]:
        out = self.git("log", "--format=%H%x00%P%x00%an <%ae>%x00%cn <%ce>%x00%B%x01", "refs/heads/main").decode()
        commits = []
        for record in out.split("\x01"):
            record = record.strip("\n")
            if record:
                sha, parents, author, committer, body = record.split("\x00")
                commits.append({"sha": sha, "parents": parents.split(), "author": author,
                                "committer": committer, "message": body})
        return commits


class Web:
    """The CookCLI web server: saves by writing a hidden temp file and renaming it."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def write(self, path: str, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode()
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".{target.name}.{secrets.token_hex(4)}.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, target)

    def delete(self, path: str) -> None:
        os.unlink(self.root / path)

    def read(self, path: str) -> bytes:
        return (self.root / path).read_bytes()

    def files(self) -> dict[str, bytes]:
        result = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and not os.path.islink(os.path.join(dirpath, d))]
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.root).replace(os.sep, "/")
                if is_synced(rel) and not os.path.islink(full):
                    with open(full, "rb") as f:
                        result[rel] = f.read()
        return result


SEED = {
    "README.md": "# Family recipes\n",
    ".github/workflows/validate.yml": "name: Validate\n",
    "Basics/.gitkeep": "",
    "config/aisle.conf": "[produce]\nonion | onions\n",
    "Dinner/Lemon Chicken.cook": "---\ntitle: Lemon Chicken\n---\n\nRoast @chicken thighs{8} for ~{35%minutes}.\n",
    "Dinner/Lemon Chicken.jpg": bytes(range(256)) * 40,
    "Soups/Tomato Soup.cook": "Simmer @tomatoes{800%g} with @onion{1}.\n",
    "Desserts/Brownies.cook": "Melt @butter{120%g} and @chocolate{200%g}.\n",
}


class SyncTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="recipe-sync-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.github = GitHub(self.tmp / "github.git")
        self.web = Web(self.tmp / "recipes")
        self.state = self.tmp / "state"
        self.now = 1_800_000_000.0
        self.sent: list[tuple[str, str]] = []

    def clock(self) -> float:
        return self.now

    def config(self, **overrides) -> Config:
        values = dict(repo_url=str(self.github.path), recipes_dir=self.web.root, state_dir=self.state,
                      quiet_seconds=0.0, poll_seconds=60.0)
        values.update(overrides)
        return Config(**values)

    def syncer(self, **overrides) -> Syncer:
        s = Syncer(self.config(**overrides), clock=self.clock, sender=lambda t, m: self.sent.append((t, m)))
        s.start(lock_wait=0.5)
        self.addCleanup(s.close)
        return s

    def cycle(self, s: Syncer, times: int = 1, advance: float = 61.0) -> bool:
        ok = True
        for _ in range(times):
            self.now += advance
            ok = s.cycle()
        return ok

    def seed(self, extra: dict | None = None) -> str:
        files = dict(SEED)
        files.update(extra or {})
        return self.github.commit(files, "Seed the collection", parent=None)

    def synced_start(self, **overrides) -> Syncer:
        """A collection on GitHub, downloaded to the folder by a first sync."""
        self.seed()
        s = self.syncer(**overrides)
        # The first cycle only looks; with a quiet period the second one syncs.
        self.assertTrue(self.cycle(s, times=1 if s.cfg.quiet_seconds == 0 else 2,
                                   advance=max(61.0, s.cfg.quiet_seconds + 1)))
        self.assertInSync()
        return s

    def alerts_text(self) -> str:
        return "\n".join(f"{t}: {m}" for t, m in self.sent)

    def assertInSync(self) -> None:
        self.assertEqual(self.web.files(), self.github.synced())

    def assertNoLeftovers(self) -> None:
        leftovers = [str(p) for p in self.web.root.rglob(TEMP_PREFIX + "*")]
        self.assertEqual(leftovers, [])
        self.assertFalse((self.state / "apply-journal.json").exists())
        self.assertFalse((self.web.root / ".git").exists())
