"""One sync cycle, and the loop that runs it.

Refs in the private repository in /state/git:

  refs/heads/<branch>            what GitHub should hold: our commits on top of GitHub's
  refs/remotes/origin/<branch>   the newest GitHub commit we have seen or pushed
  refs/sync/base                 a commit whose tree is what the recipe folder holds, as
                                 far as we know: the "snapshot" every change is measured
                                 against, and checked before any file is written
  refs/sync/backup/*, kept/*     copies kept by the overrides and by crash recovery

A cycle: look at the folder; commit the website's changes once it has been
quiet; fetch; merge GitHub's changes in Git only; push; and only then bring
the folder up to date, one checked file at a time.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Callable

from .config import Config
from .crash import crashpoint
from .files import (ALREADY, CHANGED, DONE, MAX_FILE_BYTES, Folder, FolderMissing, FolderUnreadable, Scan,
                    ScanRace, is_synced, shown, synced)
from .gitrepo import Entry, Git, PushRejected, RemoteError, ssh_command
from .state import Alerts, Lock, Status, ntfy_sender

log = logging.getLogger(__name__)

BASE = "refs/sync/base"
FETCHED = "refs/sync/fetched"
MAX_PUSH_ATTEMPTS = 5
MASS_DELETE_COUNT = 5
MASS_DELETE_SHARE = 0.20

GITHUB_PROBLEMS = {
    "hostkey": "GitHub's SSH host key did not match the keys GitHub publishes. This can mean someone is "
               "intercepting the connection. Nothing was sent.",
    "auth": "GitHub refused the deploy key. Check that the key is added to the repository as a deploy key "
            "with write access.",
    "declined": "GitHub refused the push (often a branch protection rule). Let the deploy key push to the branch.",
    "invalid": "GitHub sent data that failed Git's integrity checks. Nothing was stored.",
    "unreachable": "GitHub could not be reached.",
}

CLEARED = {
    "recipes-missing": "the recipe folder is back",
    "recipes-unreadable": "the recipe folder can be read again",
    "recipes-empty": "the recipe folder has recipes again",
    "mass-delete-web": "the website no longer wants to delete many recipes at once",
    "mass-delete-github": "GitHub no longer wants to delete many recipes at once",
    "history-rewritten": "GitHub's history is consistent again",
    "merge-unsure": "the merge went through",
    "ssh-setup": "the SSH files are readable",
}


class Stop(Exception):
    """Stop syncing: something looks wrong and a person should look."""

    def __init__(self, kind: str, message: str, token: str | None = None):
        self.kind, self.message, self.token = kind, message, token
        super().__init__(message)


class EndCycle(Exception):
    """Nothing is wrong; end this cycle early."""


def sha(entry: Entry | None) -> str | None:
    return entry.sha if entry else None


def three_way(base: dict[str, Entry], web: dict[str, Entry],
              github: dict[str, Entry]) -> tuple[dict[str, Entry], list[str]]:
    """Merge file by file. A file changed on both sides (to different
    results) is a conflict: the website's whole file wins, unless the website
    deleted it, in which case GitHub's edited file is kept."""
    result, conflicts = {}, []
    for path in sorted(set(base) | set(web) | set(github)):
        b, w, g = base.get(path), web.get(path), github.get(path)
        if w == g:
            r = w
        elif w == b:
            r = g
        elif g == b:
            r = w
        else:
            conflicts.append(path)
            r = w if w is not None else g
        if r is not None:
            result[path] = r
    return result, conflicts


def label(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return shown(name[:-5] if name.endswith(".cook") else name)


def change_lists(old: dict[str, Entry], new: dict[str, Entry]) -> tuple[list[str], list[str], list[str]]:
    old, new = synced(old), synced(new)
    added = sorted(p for p in new if p not in old)
    changed = sorted(p for p in new if p in old and old[p].sha != new[p].sha)
    removed = sorted(p for p in old if p not in new)
    return added, changed, removed


def snapshot_message(old: dict[str, Entry], new: dict[str, Entry], subject_prefix: str = "Recipe site") -> str:
    added, changed, removed = change_lists(old, new)
    bits = [f"{verb} {', '.join(label(p) for p in items)}"
            for verb, items in (("add", added), ("change", changed), ("remove", removed)) if items]
    subject = f"{subject_prefix}: {'; '.join(bits)}"
    if len(subject) > 72:
        counts = [f"{len(items)} {word}" for items, word in
                  ((added, "added"), (changed, "changed"), (removed, "removed")) if items]
        subject = f"{subject_prefix}: {', '.join(counts)}"
    body = []
    for heading, items in (("Added", added), ("Changed", changed), ("Removed", removed)):
        if items:
            body.append(f"{heading}:")
            body += [f"  {shown(p)}" for p in items]
    return subject + "\n\n" + "\n".join(body) + "\n"


def deletion_token(direction: str, paths: list[str]) -> str:
    digest = hashlib.sha256("\0".join(sorted(paths)).encode("utf-8", "surrogateescape")).hexdigest()
    return f"delete-{direction}-{digest[:12]}"


class Syncer:
    def __init__(self, config: Config, clock: Callable[[], float] = time.time,
                 sender: Callable[[str, str], None] | None = None):
        self.cfg = config
        state = config.state_dir
        self.git = Git(state / "git", index_file=state / "index",
                       ssh=ssh_command(config.ssh_key, config.known_hosts) if config.uses_ssh else None)
        self.folder = Folder(config.recipes_dir, journal=state / "apply-journal.json")
        self.clock = clock
        self.sender = sender if sender is not None else (ntfy_sender(config.alert_url) if config.alert_url else None)
        self.lock = Lock(state / "lock")
        self.main_ref = f"refs/heads/{config.branch}"
        self.origin_ref = f"refs/remotes/origin/{config.branch}"
        self.override_path = state / "allow-once"
        self.status: Status
        self.alerts: Alerts
        self._approved: set[str] = set()
        self._last_sig: tuple | None = None
        self._last_change = 0.0
        self._pending_since: float | None = None
        self._prev_skipped: dict[str, str] = {}
        self._logged: set[tuple[str, str]] = set()
        self._damaged: str | None = None

    # ------------------------------------------------------------------
    # Starting and stopping

    def start(self, lock_wait: float = 60.0) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.lock.acquire(lock_wait)
        try:
            self.git.pass_fds = (self.lock.fd,)
            self.status = Status(self.cfg.state_dir / "status.json")
            self.alerts = Alerts(self.status, self.clock, self.sender, self.cfg.alert_repeat_seconds)
            self._remove_stale_git_locks()
            self.git.init(self.cfg.branch)
            self._damaged = self.git.fsck()
            if self._damaged:
                log.error("The Git data in /state is damaged: %s", self._damaged)
        except BaseException:
            self.lock.release()
            raise
        log.info("recipe-sync started: %s (branch %s) <-> %s", "GitHub" if self.cfg.uses_ssh else "local repository",
                 self.cfg.branch, self.cfg.recipes_dir)

    def close(self) -> None:
        self.lock.release()

    def _remove_stale_git_locks(self) -> None:
        """Git leaves *.lock files behind when it is killed. We hold the lock,
        and every git we started holds it too, so none of them is running."""
        stale = [self.cfg.state_dir / "index.lock"]
        for dirpath, dirnames, filenames in os.walk(self.git.git_dir):
            if os.path.basename(dirpath) == "objects":
                dirnames[:] = []
            stale += [os.path.join(dirpath, f) for f in filenames if f.endswith(".lock")]
        for path in stale:
            try:
                os.unlink(path)
                log.warning("Removed a lock file left by an interrupted git: %s", os.path.basename(path))
            except FileNotFoundError:
                pass

    def run_forever(self, stopping: threading.Event) -> None:
        while not stopping.is_set():
            try:
                self.cycle()
            except Exception as e:  # noqa: BLE001 - log, alert and keep going
                log.exception("A sync cycle failed")
                self.status["last_error"] = f"{type(e).__name__}: {e}"[:500]
                self.alerts.problem("cycle-error", "Recipe sync: error",
                                    f"A sync cycle failed and will be retried: {type(e).__name__}: {e}"[:600])
                self.alerts.flush()
                self.status.save()
            stopping.wait(self.cfg.poll_seconds)

    # ------------------------------------------------------------------
    # The cycle

    def cycle(self) -> bool:
        """Run one cycle. False if syncing is stopped for safety."""
        now = self.clock()
        self._approved = set()
        try:
            if self._damaged:
                raise Stop("state-damaged", f"The Git data in {self.cfg.state_dir}/git is damaged "
                           f"({self._damaged}). See Recovery in the README.")
            self._check_ssh_setup()
            self._check_folder()
            if self.folder.recover(self._preserve, self.git.has_object):
                self._last_sig = None
            scan = self._scan()
            self._log_skips(scan)
            first_run = self.git.rev(BASE) is None
            if "history-rewritten" in self.status["stops"]:
                self._fetch_checked(now)  # stays stopped until it is resolved
            self._check_empty(scan, first_run)
            if self._time_to_snapshot(scan, now, first_run):
                self.snapshot(scan, first_run)
                self._pending_since = None
            if self.sync_github(now):
                self.apply()
                self._clear("merge-unsure")
            self._completed(now)
            return True
        except Stop as stop:
            self._stopped(stop, now)
            return False
        except ScanRace as e:
            log.info("A file changed while it was being read (%s); looking again next cycle", shown(str(e)))
            self._completed(now)
            return True
        except EndCycle:
            self._completed(now)
            return True
        finally:
            self.alerts.forget_old()
            self.alerts.flush()
            self.status.save()

    def _completed(self, now: float) -> None:
        self.status["last_cycle_completed"] = now
        self.status["last_error"] = None
        self.alerts.resolved("cycle-error", "Sync cycles are completing again.")

    # ------------------------------------------------------------------
    # Safety stops and the one-time override

    def _stopped(self, stop: Stop, now: float) -> None:
        stops = self.status["stops"]
        known = stops.get(stop.kind)
        if not known or known.get("token") != stop.token or known.get("message") != stop.message:
            stops[stop.kind] = {"message": stop.message, "token": stop.token, "since": now}
            log.error("Syncing stopped (%s): %s", stop.kind, stop.message)
        text = stop.message
        if stop.token:
            text += (f" If this is really what you want, allow it once with: "
                     f"docker exec recipe-sync recipe-sync allow-once {stop.token}")
        self.alerts.problem(f"stop:{stop.kind}", "Recipe sync stopped for safety", text)

    def _clear(self, kind: str) -> None:
        if self.status["stops"].pop(kind, None) is not None:
            log.info("Safety stop cleared (%s)", kind)
        self.alerts.resolved(f"stop:{kind}", f"Recipe sync resumed: {CLEARED.get(kind, kind)}.")

    def _guard(self, kind: str, message: str, token: str) -> None:
        """Stop with this token unless the one-time override allows exactly it."""
        if token in self._approved:
            return
        try:
            allowed = self.override_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            allowed = None
        if allowed == token:
            os.unlink(self.override_path)
            self._approved.add(token)
            log.warning("One-time override %s used: going ahead with: %s", token, message)
            self._clear(kind)
            return
        raise Stop(kind, message, token)

    def _check_deletions(self, kind: str, direction: str, doomed: list[str], total: int) -> None:
        if len(doomed) > MASS_DELETE_COUNT and len(doomed) > MASS_DELETE_SHARE * total:
            side = "The website" if direction == "web" else "GitHub"
            examples = ", ".join(shown(p) for p in sorted(doomed)[:3])
            self._guard(kind, f"{side} would delete {len(doomed)} of {total} recipe files in one go "
                              f"(for example {examples}). Nothing was deleted.",
                        deletion_token(direction, doomed))
        else:
            self._clear(kind)

    # ------------------------------------------------------------------
    # Looking at the folder

    def _check_ssh_setup(self) -> None:
        if not self.cfg.uses_ssh:
            return
        key, hosts = self.cfg.ssh_key, self.cfg.known_hosts
        problem = None
        try:
            st = os.stat(key)
            if st.st_uid == os.getuid() and st.st_mode & 0o077:
                problem = (f"The deploy key {key} can be read by other users (mode {oct(st.st_mode & 0o777)}), "
                           f"so ssh refuses to use it. Make it chmod 600.")
            elif not os.access(key, os.R_OK):
                problem = f"The deploy key {key} cannot be read by user {os.getuid()}."
        except OSError as e:
            problem = f"The deploy key {key} cannot be read: {e.strerror}."
        if problem is None and not os.access(hosts, os.R_OK):
            problem = f"GitHub's host keys ({hosts}) are missing from the image."
        if problem:
            raise Stop("ssh-setup", problem)
        self._clear("ssh-setup")

    def _check_folder(self) -> None:
        try:
            self.folder.check()
        except FolderMissing as e:
            raise Stop("recipes-missing", f"{e}. Nothing was changed.") from None
        except FolderUnreadable as e:
            raise Stop("recipes-unreadable", f"The recipe folder cannot be read ({e}). Nothing was changed.") from None

    def _scan(self) -> Scan:
        try:
            scan = self.folder.scan()
        except FolderMissing as e:
            raise Stop("recipes-missing", f"{e}. Nothing was changed.") from None
        except FolderUnreadable as e:
            raise Stop("recipes-unreadable", f"Part of the recipe folder cannot be read ({e}). "
                                             f"Nothing was changed.") from None
        self._clear("recipes-missing")
        self._clear("recipes-unreadable")
        return scan

    def _log_skips(self, scan: Scan) -> None:
        # Log each skipped file once, and only once it has been there for two
        # scans in a row, so the website's short-lived temp files are not logged.
        for path, why in sorted(scan.skipped.items()):
            if self._prev_skipped.get(path) == why and (path, why) not in self._logged:
                log.info("Not syncing %s: %s", shown(path), why)
                self._logged.add((path, why))
        self._logged = {item for item in self._logged if scan.skipped.get(item[0]) == item[1]}
        self._prev_skipped = scan.skipped

    def _check_empty(self, scan: Scan, first_run: bool) -> None:
        if first_run or scan.files or scan.present or scan.shadowed:
            self._clear("recipes-empty")
            return
        base = synced(self.git.entries(BASE))
        head = synced(self.git.entries(self.git.rev(self.main_ref)))
        doomed = sorted(p for p in base if p in head and head[p].sha == base[p].sha)
        if not doomed:
            self._clear("recipes-empty")
            return
        self._guard("recipes-empty",
                    f"The recipe folder {self.cfg.recipes_dir} is empty, but Git has {len(head)} recipe files. "
                    f"Is the share mounted? Nothing was deleted.",
                    deletion_token("web", doomed))

    def _time_to_snapshot(self, scan: Scan, now: float, first_run: bool) -> bool:
        sig = scan.signature()
        if sig != self._last_sig:
            self._last_sig, self._last_change = sig, now
            if self._pending_since is None:
                self._pending_since = now
        if first_run and self._pending_since is None:
            self._pending_since = now
        if self._approved or any(kind in self.status["stops"] for kind in ("mass-delete-web", "recipes-empty")):
            # Look again now, so a stop holds or clears at once, and an
            # override is used in the cycle that consumed it.
            return True
        if self._pending_since is None:
            return False
        if now - self._last_change >= self.cfg.quiet_seconds:
            return True
        if now - self._pending_since >= self.cfg.busy_limit_seconds:
            log.info("Recipes have been changing for 10 minutes without a pause; saving them anyway")
            return True
        return False

    # ------------------------------------------------------------------
    # Website -> Git

    def snapshot(self, scan: Scan, first_run: bool) -> None:
        disk = self.folder.hash_files(scan, self.git.hash_blob)
        main = self.git.rev(self.main_ref)
        head = self.git.entries(main)
        if first_run:
            self._first_snapshot(disk, main, head)
            new_base = dict(disk)
        else:
            base = synced(self.git.entries(BASE))
            self._snapshot(scan, disk, base, main, head)
            # A synced name that exists but was skipped (a symlink, too large)
            # is not a deletion: remember it as it was.
            new_base = dict(disk)
            new_base.update({p: e for p, e in base.items() if p not in disk and scan.still_there(p)})
        self._write_base(new_base)

    def _snapshot(self, scan: Scan, disk: dict[str, Entry], base: dict[str, Entry],
                  main: str | None, head: dict[str, Entry]) -> None:
        deleted = [p for p in base if p not in disk and not scan.still_there(p)]
        doomed = sorted(p for p in deleted if p in head and head[p].sha == base[p].sha)
        self._check_deletions("mass-delete-web", "web", doomed, len(base))

        changes: dict[str, Entry | None] = {p: e for p, e in disk.items() if sha(base.get(p)) != e.sha}
        changes.update({p: None for p in deleted})
        new = dict(head)
        conflicts = []
        for path, entry in sorted(changes.items()):
            h, b = head.get(path), base.get(path)
            if sha(h) == sha(entry):
                continue  # Git already has it (an earlier cycle got this far)
            if sha(h) != sha(b):
                # Git moved on since the folder was last brought up to date
                # (GitHub's change is waiting to be written here): both changed.
                conflicts.append((path, entry, h))
            if entry is None:
                if sha(h) == sha(b):
                    del new[path]
                # else: the website deleted it but GitHub changed it: keep GitHub's.
            else:
                mode = h.mode if h is not None and h.mode in ("100644", "100755") else "100644"
                new[path] = Entry(mode, entry.sha, entry.size)
        if new == head:
            return
        commit = self.git.commit_tree(self.git.write_tree(new), [main] if main else [],
                                      snapshot_message(head, new))
        crashpoint("snapshot-committed")
        self.git.update_ref(self.main_ref, commit, main or "")
        crashpoint("snapshot-main-updated")
        log.info("Committed website changes: %s", snapshot_message(head, new).splitlines()[0])
        for path, web_entry, github_entry in conflicts:
            self._announce(path, web_entry, github_entry, self.git.last_change(main, path) if main else None)

    def _first_snapshot(self, disk: dict[str, Entry], main: str | None, head: dict[str, Entry]) -> None:
        """First run: record the folder exactly as found, as its own commit,
        and merge it with what Git has. A file missing from the folder is
        "not downloaded yet", never a deletion."""
        differing = sorted(p for p, e in disk.items() if sha(head.get(p)) != e.sha)
        if not differing:
            return
        found = self.git.commit_tree(self.git.write_tree(disk), [],
                                     snapshot_message({}, disk, "Recipe site (first sync)"))
        conflicts: list[tuple[str, Entry | None, Entry | None, str | None]] = []
        if main is None:
            new_main = found
        else:
            new_main, conflicts = self._merge(web=found, github=main, parents=[main, found],
                                              title="Merge the recipes found in the website folder",
                                              unrelated_ok=True)
        crashpoint("snapshot-committed")
        self.git.update_ref(self.main_ref, new_main, main or "")
        crashpoint("snapshot-main-updated")
        log.info("First sync: committed %d file(s) found in the website folder", len(differing))
        for conflict in conflicts:
            self._announce(*conflict)

    def _write_base(self, entries: dict[str, Entry]) -> None:
        commit = self.git.commit_tree(self.git.write_tree(entries), [], "recipe-sync: what the recipe folder holds")
        self.git.update_ref(BASE, commit)

    # ------------------------------------------------------------------
    # Merging

    def _merge(self, web: str, github: str, parents: list[str], title: str,
               unrelated_ok: bool) -> tuple[str, list[tuple[str, Entry | None, Entry | None, str | None]]]:
        bases = self.git.merge_bases(web, github)
        if len(bases) > 1:
            raise Stop("merge-unsure", "The website's and GitHub's histories have more than one common "
                                       "ancestor, so the merge cannot be checked file by file. Nothing was changed.")
        if not bases and not unrelated_ok:
            raise Stop("merge-unsure", "The website's and GitHub's histories have nothing in common. "
                                       "Nothing was changed.")
        base = self.git.entries(bases[0]) if bases else {}
        web_files, github_files = self.git.entries(web), self.git.entries(github)
        expected, conflicted = three_way(base, web_files, github_files)

        tree, git_conflicts = self.git.merge_tree(web, github, unrelated=not bases)
        result = self.git.entries(tree)
        for path in conflicted:
            if path in expected:
                result[path] = expected[path]
            else:
                result.pop(path, None)
        odd = sorted({p for p in conflicted if not is_synced(p)} | (set(git_conflicts) - set(conflicted)) |
                     {p for p in set(result) | set(expected) if result.get(p) != expected.get(p)})
        if odd:
            raise Stop("merge-unsure", f"Git's merge did not come out as expected for "
                                       f"{', '.join(shown(p) for p in odd[:5])}. Nothing was changed.")

        lines = [title, ""]
        conflicts = []
        for path in conflicted:
            w, g = web_files.get(path), github_files.get(path)
            other = self.git.last_change(github if w is not None else web, path)
            conflicts.append((path, w, g, other))
        if conflicts:
            lines.append("Changed on both sides; the website's whole file was kept unless the")
            lines.append("website deleted it. The other version is in the commit named:")
            lines += [f"  {shown(p)}: kept {'website' if w is not None else 'GitHub'}; other version in "
                      f"{(other or 'none')[:12]}" for p, w, g, other in conflicts]
        else:
            lines.append("No file was changed on both sides.")
        merged = self.git.commit_tree(self.git.write_tree(result), parents, "\n".join(lines) + "\n")
        return merged, conflicts

    def _announce(self, path: str, web: Entry | None, github: Entry | None, other: str | None) -> None:
        commit = (other or "unknown")[:12]
        if web is not None and github is not None:
            text = (f"Both the website and GitHub changed {shown(path)}. The website's version was kept. "
                    f"GitHub's version is in commit {commit}.")
        elif web is not None:
            text = (f"GitHub deleted {shown(path)} but the website changed it, so the website's version was "
                    f"kept. The deletion is in commit {commit}.")
        else:
            text = (f"The website deleted {shown(path)} but GitHub changed it, so GitHub's version was kept "
                    f"and will be put back on the website. That version is in commit {commit}.")
        self.alerts.event(f"conflict:{path}:{other}", "Recipe sync: conflicting edits", text)

    # ------------------------------------------------------------------
    # Git <-> GitHub

    def sync_github(self, now: float) -> bool:
        """Fetch, merge, push. True once GitHub holds our branch (so the
        folder may be updated); False if that is not known to be true."""
        if now < self.status["next_network_attempt"]:
            return False
        try:
            for _ in range(MAX_PUSH_ATTEMPTS):
                remote = self._fetch_checked(now)
                main = self.git.rev(self.main_ref)
                if main is None:
                    if remote is not None:
                        self.git.update_ref(self.main_ref, remote, "")
                    self._github_ok()
                    return True
                if remote is not None and self.git.is_ancestor(main, remote):
                    if main != remote:
                        self.git.update_ref(self.main_ref, remote, main)
                        log.info("Fetched GitHub changes up to %s", remote[:12])
                    self._github_ok()
                    return True
                if remote is not None and not self.git.is_ancestor(remote, main):
                    merged, conflicts = self._merge(
                        web=main, github=remote, parents=[main, remote],
                        title="Merge GitHub changes into the recipe site",
                        # Unrelated histories happen only after a first run that
                        # committed the folder before GitHub was reached: a
                        # rewrite on GitHub is caught by _fetch_checked first.
                        # With no common ancestor every file is merged as
                        # "added on both sides", so nothing is ever deleted.
                        unrelated_ok=True,
                    )
                    crashpoint("merge-committed")
                    self.git.update_ref(self.main_ref, merged, main)
                    crashpoint("merge-main-updated")
                    log.info("Merged GitHub changes (%s) into %s", remote[:12], merged[:12])
                    for conflict in conflicts:
                        self._announce(*conflict)
                    main = merged
                try:
                    self.git.push(self.cfg.repo_url, main, self.cfg.branch)
                except PushRejected:
                    log.info("GitHub changed while we were pushing; fetching and merging again")
                    continue
                crashpoint("pushed")
                self.git.update_ref(self.origin_ref, main)
                log.info("Pushed %s to GitHub", main[:12])
                self._github_ok()
                return True
            log.warning("GitHub kept changing during %d pushes in a row; trying again next cycle", MAX_PUSH_ATTEMPTS)
            self._github_ok()
            return False
        except RemoteError as e:
            self._github_failed(now, e)
            return False

    def _fetch_checked(self, now: float) -> str | None:
        known = self.git.rev(self.origin_ref)
        remote = self.git.fetch(self.cfg.repo_url, self.cfg.branch, FETCHED)
        if known and (remote is None or not self.git.is_ancestor(known, remote)):
            what = "deleted the branch" if remote is None else "replaced the branch's history"
            self._guard("history-rewritten",
                        f"GitHub {what} {self.cfg.branch!r}: commit {known[:12]}, which was already synced, is no "
                        f"longer part of it. Nothing was changed.",
                        f"history-{(remote or 'deleted')[:12]}")
            self._readopt(now, remote)
            raise EndCycle
        self._clear("history-rewritten")
        if remote is not None and remote != known:
            self.git.update_ref(self.origin_ref, remote)
        return remote

    def _readopt(self, now: float, remote: str | None) -> None:
        """The override for rewritten history: take GitHub's new history as
        it is and treat the next cycle as a first run, so nothing in the
        folder is deleted and the website's versions are committed again."""
        main = self.git.rev(self.main_ref)
        if main:
            backup = f"refs/sync/backup/{int(now)}"
            self.git.update_ref(backup, main)
            log.warning("Kept the old history as %s", backup)
        if remote:
            self.git.update_ref(self.origin_ref, remote)
            self.git.update_ref(self.main_ref, remote)
        else:
            for ref in (self.origin_ref, self.main_ref):
                if self.git.rev(ref):
                    self.git.delete_ref(ref)
        if self.git.rev(BASE):
            self.git.delete_ref(BASE)
        self._pending_since = now

    def _github_ok(self) -> None:
        st = self.status
        if st["unreachable_since"] is not None:
            log.info("GitHub is reachable again")
        st["unreachable_since"], st["backoff_seconds"], st["next_network_attempt"] = None, 0, 0
        for kind in GITHUB_PROBLEMS:
            self.alerts.resolved(f"github-{kind}", "GitHub is reachable and accepting changes again.")

    def _github_failed(self, now: float, e: RemoteError) -> None:
        st = self.status
        if st["unreachable_since"] is None:
            st["unreachable_since"] = now
        backoff = min(max(st["backoff_seconds"] * 2, self.cfg.poll_seconds), self.cfg.max_backoff_seconds)
        st["backoff_seconds"], st["next_network_attempt"] = backoff, now + backoff
        log.warning("GitHub problem (%s): %s. Local changes are kept; next try in %d s", e.kind, e.detail, backoff)
        if e.kind != "unreachable":
            self.alerts.problem(f"github-{e.kind}", "Recipe sync: GitHub problem",
                                f"{GITHUB_PROBLEMS[e.kind]} ({e.detail})")
        if now - st["unreachable_since"] >= self.cfg.unreachable_alarm_seconds:
            since = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(st["unreachable_since"]))
            self.alerts.problem("github-unreachable", "Recipe sync: GitHub unreachable",
                                f"GitHub has been unreachable since {since}. Website changes are kept and "
                                f"will be sent when it is back.")

    # ------------------------------------------------------------------
    # Git -> website

    def apply(self) -> None:
        """Bring the folder up to the branch, one checked file at a time."""
        if self.git.rev(BASE) is None:
            return  # no snapshot yet: we do not know what the folder holds
        target = self.git.rev(self.main_ref)
        if target is None:
            return
        base = synced(self.git.entries(BASE))
        wanted, refused = {}, set()
        for path, entry in synced(self.git.entries(target)).items():
            if entry.mode not in ("100644", "100755"):
                why = "it is a symlink" if entry.mode == "120000" else "it is not a file"
            elif entry.size > MAX_FILE_BYTES:
                why = "it is larger than 10 MB"
            else:
                wanted[path] = entry
                continue
            refused.add(path)
            if ("github", path) not in self._logged:
                log.warning("Not writing %s from GitHub: %s", shown(path), why)
                self._logged.add(("github", path))

        ops = [(p, base.get(p), wanted.get(p)) for p in sorted(set(base) | set(wanted))
               if p not in refused and sha(base.get(p)) != sha(wanted.get(p))]
        self._check_deletions("mass-delete-github", "github", [p for p, _, t in ops if t is None], len(base))

        changed = False
        for path, old, new in ops:
            result = self.folder.replace(path, sha(old), sha(new), self.git.read_blob, self._preserve)
            if result in (DONE, ALREADY):
                if new is None:
                    base.pop(path, None)
                else:
                    base[path] = new
                changed = True
                if result == DONE:
                    verb = "Removed" if new is None else ("Updated" if old is not None else "Added")
                    log.info("%s %s from GitHub", verb, shown(path))
            elif result == CHANGED:
                log.info("Left %s alone: it changed on the website since the last snapshot", shown(path))
            else:
                self.alerts.event(f"blocked:{path}", "Recipe sync: file not written",
                                  f"Could not write {shown(path)} from GitHub: something that is not a plain "
                                  f"file (such as a symlink) is in the way.")
        crashpoint("apply-before-base")
        if changed:
            self._write_base(base)
            # We changed the folder without a scan seeing it. Forget the last
            # signature so the next scan counts as a change: otherwise a folder
            # that returns to an earlier look (say, empty) would go unnoticed.
            self._last_sig = None

    def _preserve(self, path: str, data: bytes) -> None:
        """Keep a copy of a version the website replaced mid-update."""
        blob = self.git.hash_blob(data)
        tree = self.git.write_tree({path: Entry("100644", blob, len(data))})
        commit = self.git.commit_tree(tree, [], f"recipe-sync: kept a version of {shown(path)}\n")
        ref = f"refs/sync/kept/{int(self.clock())}-{blob[:12]}"
        self.git.update_ref(ref, commit)
        self.alerts.event(f"kept:{blob}", "Recipe sync: kept an extra copy",
                          f"An in-between version of {shown(path)} was saved in Git as {ref}. "
                          f"See Recovery in the README to get it back.")
