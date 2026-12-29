"""A bare Git repository in /state, driven with plumbing commands only.

There is no work tree: recipe-sync never runs a Git command that reads or
writes /recipes, so nothing in that folder can influence Git, and Git never
writes a .git there.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import NamedTuple, Sequence

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ZERO = "0" * 40
SITE_NAME = "Recipe site"
SITE_EMAIL = "recipe-site@localhost"

# Settings forced on every Git command through the environment, which takes
# precedence over any config file. Hooks are switched off, every write is
# fsynced so a power cut cannot leave half-written objects or refs, and
# everything fetched from GitHub is checked before it is stored.
FORCED_CONFIG = {
    "core.hooksPath": "/dev/null",
    "core.fsmonitor": "false",
    "core.attributesFile": "/dev/null",
    "core.fsync": "all",
    "core.fsyncMethod": "fsync",
    "gc.auto": "0",
    "maintenance.auto": "false",
    "fetch.fsckObjects": "true",
    "transfer.fsckObjects": "true",
    "protocol.ext.allow": "never",
    "commit.gpgSign": "false",
    "credential.helper": "",
    "advice.detachedHead": "false",
}


class Entry(NamedTuple):
    """One file in a Git tree."""

    mode: str   # 100644, 100755, 120000 (symlink) or 160000 (submodule)
    sha: str
    size: int   # -1 when Git does not report one (submodules)


class GitError(Exception):
    def __init__(self, args: Sequence[str], code: int, stdout: str, stderr: str):
        self.code, self.stdout, self.stderr = code, stdout, stderr
        super().__init__(f"git {args[0] if args else ''} failed with exit code {code}: {summarize(stderr)}")


class RemoteError(Exception):
    """GitHub could not be reached, or refused what we asked.

    kind is one of: unreachable, hostkey, auth, declined, invalid.
    """

    def __init__(self, kind: str, detail: str):
        self.kind, self.detail = kind, detail
        super().__init__(f"{kind}: {detail}")


class PushRejected(Exception):
    """The push was refused because GitHub has commits we have not merged."""


def summarize(text: str, limit: int = 400) -> str:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return " | ".join(lines[-4:])[:limit] or "(no message)"


def ssh_command(key: Path, known_hosts: Path) -> str:
    """The ssh command Git uses: this key only, GitHub's published host keys only."""
    options = [
        "-F", "/dev/null",                     # ignore any ssh_config
        "-i", str(key),
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "StrictHostKeyChecking=yes",     # never accept an unknown host key
        "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "UpdateHostKeys=no",
        "-o", "CheckHostIP=no",
        "-o", "BatchMode=yes",
        "-o", "PasswordAuthentication=no",
        "-o", "KbdInteractiveAuthentication=no",
        "-o", "ConnectTimeout=30",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "-o", "LogLevel=ERROR",
    ]
    return shlex.join(["ssh", *options])


def classify(stderr: str) -> RemoteError:
    text = stderr.lower()
    if "host key verification failed" in text or "remote host identification has changed" in text:
        kind = "hostkey"
    elif ("permission denied" in text or "repository not found" in text or "access denied" in text
          # GitHub, for a read-only deploy key or a key without access to this repository:
          #   "ERROR: The key you are authenticating with has been marked as read only."
          #   "ERROR: Permission to owner/repo.git denied to deploy key"
          or "marked as read only" in text or re.search(r"permission to \S+ denied to", text)):
        kind = "auth"
    elif "fsck" in text or "did not send all necessary objects" in text or "bad object" in text:
        kind = "invalid"
    else:
        kind = "unreachable"
    return RemoteError(kind, summarize(stderr))


class Git:
    def __init__(self, git_dir: Path, index_file: Path, ssh: str | None = None):
        self.git_dir = git_dir
        self.index_file = index_file
        self.ssh = ssh
        self.pass_fds: tuple[int, ...] = ()

    # ------------------------------------------------------------------
    # Running git

    def env(self) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": tempfile.gettempdir(),
            "LC_ALL": "C",
            "LANG": "C",
            "GIT_DIR": str(self.git_dir),
            "GIT_INDEX_FILE": str(self.index_file),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_LITERAL_PATHSPECS": "1",
            "GIT_ALLOW_PROTOCOL": "ssh:file",
            "GIT_AUTHOR_NAME": SITE_NAME,
            "GIT_AUTHOR_EMAIL": SITE_EMAIL,
            "GIT_COMMITTER_NAME": SITE_NAME,
            "GIT_COMMITTER_EMAIL": SITE_EMAIL,
            "GIT_CONFIG_COUNT": str(len(FORCED_CONFIG)),
        }
        for i, (key, value) in enumerate(FORCED_CONFIG.items()):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
        if "TZ" in os.environ:
            env["TZ"] = os.environ["TZ"]
        if self.ssh:
            env["GIT_SSH_COMMAND"] = self.ssh
            env["GIT_SSH_VARIANT"] = "ssh"
        return env

    def run(self, *args: str, input: bytes | None = None, ok: Sequence[int] = (0,),
            timeout: float = 300) -> subprocess.CompletedProcess:
        # The lock file descriptor is handed to every git child: if this
        # process is killed while git is still running, the lock stays held
        # until that git exits, so a restarted copy cannot overlap with it.
        proc = subprocess.run(
            ["git", *args], input=input, capture_output=True, env=self.env(),
            cwd=self.git_dir if self.git_dir.is_dir() else None,
            timeout=timeout, pass_fds=self.pass_fds,
        )
        if proc.returncode not in ok:
            raise GitError(args, proc.returncode, proc.stdout.decode(errors="replace"),
                           proc.stderr.decode(errors="replace"))
        return proc

    def out(self, *args: str, **kwargs) -> str:
        return self.run(*args, **kwargs).stdout.decode().strip()

    # ------------------------------------------------------------------
    # Setup

    def init(self, branch: str) -> None:
        if not (self.git_dir / "HEAD").exists():
            self.git_dir.mkdir(parents=True, exist_ok=True)
            # --template= : no sample hooks or other template files at all.
            self.run("init", "--quiet", "--bare", "--template=", f"--initial-branch={branch}")
        fmt = self.out("rev-parse", "--show-object-format")
        if fmt != "sha1":
            raise GitError(["init"], 1, "", f"unexpected object format {fmt}")

    def fsck(self) -> str | None:
        """None if the repository is intact, else Git's complaint."""
        proc = self.run("fsck", "--connectivity-only", "--no-progress", "--no-dangling",
                        ok=range(0, 256), timeout=900)
        return None if proc.returncode == 0 else summarize(proc.stderr.decode(errors="replace") or
                                                           proc.stdout.decode(errors="replace"))

    # ------------------------------------------------------------------
    # Refs and objects

    def rev(self, ref: str) -> str | None:
        proc = self.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", ok=(0, 1))
        return proc.stdout.decode().strip() or None

    def update_ref(self, ref: str, new: str, old: str | None = None) -> None:
        """Move ref to new. If old is given, only if ref is still at old ("" = must not exist)."""
        args = ["update-ref", "-m", "recipe-sync", ref, new]
        if old is not None:
            args.append(old or ZERO)
        self.run(*args)

    def delete_ref(self, ref: str) -> None:
        self.run("update-ref", "-d", ref)

    def entries(self, treeish: str | None) -> dict[str, Entry]:
        """Every file in a commit or tree, by path."""
        if treeish is None:
            return {}
        out = self.run("ls-tree", "-r", "-l", "-z", "--full-tree", treeish).stdout
        result: dict[str, Entry] = {}
        for record in out.split(b"\0"):
            if not record:
                continue
            meta, raw_path = record.split(b"\t", 1)
            mode, _kind, sha, size = meta.decode().split()
            result[raw_path.decode("utf-8", "surrogateescape")] = Entry(mode, sha, -1 if size == "-" else int(size))
        return result

    def write_tree(self, entries: dict[str, Entry]) -> str:
        """Store a tree holding exactly these files; returns its id."""
        self.run("read-tree", "--empty")
        data = b"".join(
            f"{e.mode} {e.sha}\t".encode() + path.encode("utf-8", "surrogateescape") + b"\0"
            for path, e in sorted(entries.items())
        )
        if data:
            self.run("update-index", "-z", "--index-info", input=data)
        return self.out("write-tree")

    def commit_tree(self, tree: str, parents: Sequence[str], message: str) -> str:
        args = ["commit-tree", tree]
        for parent in parents:
            args += ["-p", parent]
        return self.out(*args, input=message.encode("utf-8", "surrogateescape"))

    def hash_blob(self, data: bytes) -> str:
        # --no-filters: store the bytes exactly as the website wrote them.
        return self.out("hash-object", "-w", "--no-filters", "--stdin", input=data)

    def read_blob(self, sha: str) -> bytes:
        return self.run("cat-file", "blob", sha).stdout

    def has_object(self, sha: str) -> bool:
        return self.run("cat-file", "-e", sha, ok=range(0, 256)).returncode == 0

    def is_ancestor(self, older: str, newer: str) -> bool:
        return self.run("merge-base", "--is-ancestor", older, newer, ok=(0, 1)).returncode == 0

    def merge_bases(self, a: str, b: str) -> list[str]:
        return self.out("merge-base", "--all", a, b, ok=(0, 1)).split()

    def last_change(self, ref: str, path: str) -> str | None:
        """The newest commit reachable from ref that changed path."""
        return self.out("rev-list", "-1", ref, "--", path) or None

    def merge_tree(self, ours: str, theirs: str, unrelated: bool) -> tuple[str, list[str]]:
        """Three-way merge in Git's object store only. Returns (tree, conflicted paths)."""
        args = ["merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", "-X", "no-renames"]
        if unrelated:
            args.append("--allow-unrelated-histories")
        out = self.run(*args, ours, theirs, ok=(0, 1)).stdout
        parts = out.split(b"\0")
        return parts[0].decode(), sorted({p.decode("utf-8", "surrogateescape") for p in parts[1:] if p})

    # ------------------------------------------------------------------
    # GitHub

    def fetch(self, url: str, branch: str, into: str) -> str | None:
        """Fetch the branch into a scratch ref. None if GitHub has no such branch."""
        try:
            self.run("update-ref", "-d", into)
            self.run("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                     url, f"+refs/heads/{branch}:{into}", timeout=900)
        except subprocess.TimeoutExpired:
            raise RemoteError("unreachable", "fetch timed out") from None
        except GitError as e:
            if re.search(r"couldn't find remote ref", e.stderr, re.I):
                return None
            raise classify(e.stderr) from None
        return self.rev(into)

    def push(self, url: str, sha: str, branch: str) -> None:
        """Fast-forward GitHub's branch to sha. Never forces."""
        try:
            self.run("push", "--porcelain", "--no-verify", url, f"{sha}:refs/heads/{branch}", timeout=900)
        except subprocess.TimeoutExpired:
            raise RemoteError("unreachable", "push timed out") from None
        except GitError as e:
            text = e.stdout + "\n" + e.stderr
            if "[remote rejected]" in text:
                raise RemoteError("declined", summarize(text)) from None
            if re.search(r"\[rejected\].*(fetch first|non-fast-forward)", text) or "[rejected]" in text:
                raise PushRejected(summarize(text)) from None
            raise classify(e.stderr) from None
