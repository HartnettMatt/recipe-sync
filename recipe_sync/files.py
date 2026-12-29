"""The recipe folder: which files are synced, reading them safely, and
replacing them without ever destroying a version Git does not hold.

Every path below the folder is opened one component at a time with
O_NOFOLLOW, relative to the folder's own descriptor, so a symlink planted by
the web server can never send a read or a write outside the folder.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import secrets
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .crash import crashpoint
from .gitrepo import Entry

log = logging.getLogger(__name__)

SYNCED_EXTENSIONS = frozenset({".cook", ".menu", ".jpg", ".jpeg", ".png", ".webp"})
SYNCED_FILES = frozenset({"config/aisle.conf"})
MAX_FILE_BYTES = 10 * 1024 * 1024
TEMP_PREFIX = ".recipe-sync."

CLOEXEC = getattr(os, "O_CLOEXEC", 0)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | CLOEXEC
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | CLOEXEC

# Result of Folder.replace
DONE, ALREADY, CHANGED, BLOCKED = "done", "already", "changed", "blocked"
OTHER = "other"  # something that is not a readable regular file of at most 10 MB


def path_problem(path: str) -> str | None:
    """Why this repository path is not synced, or None if it is."""
    if not path or path.startswith("/"):
        return "is not a relative path"
    parts = path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            return "would leave the recipe folder"
        if part.startswith("."):
            return "is hidden"
        if any(ord(c) < 32 or ord(c) == 127 for c in part):
            return "contains control characters"
    if path in SYNCED_FILES:
        return None
    if os.path.splitext(parts[-1])[1].lower() not in SYNCED_EXTENSIONS:
        return "is not a synced file type"
    return None


def is_synced(path: str) -> bool:
    return path_problem(path) is None


def synced(entries: dict[str, Entry]) -> dict[str, Entry]:
    return {p: e for p, e in entries.items() if is_synced(p)}


def blob_sha(data: bytes) -> str:
    h = hashlib.sha1(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def shown(path: str) -> str:
    """A path safe to put in a log line or message."""
    return path.encode("utf-8", "backslashreplace").decode("utf-8")


class FolderMissing(Exception):
    pass


class FolderUnreadable(Exception):
    pass


class ScanRace(Exception):
    """Something changed while we were looking; try again next cycle."""


class PathBlocked(Exception):
    pass


class NotSafeFile(Exception):
    pass


@dataclass(frozen=True)
class FileStat:
    size: int
    mtime_ns: int
    ctime_ns: int
    ino: int
    dev: int

    @classmethod
    def of(cls, st: os.stat_result) -> "FileStat":
        return cls(st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_dev)


@dataclass
class Scan:
    files: dict[str, FileStat] = field(default_factory=dict)  # synced files we will read
    skipped: dict[str, str] = field(default_factory=dict)     # path -> why it was not synced
    present: set[str] = field(default_factory=set)            # synced names that exist but were skipped
    shadowed: set[str] = field(default_factory=set)           # "name/" of symlinks and other odd entries

    def signature(self) -> tuple:
        return tuple(sorted((p, s.size, s.mtime_ns, s.ino) for p, s in self.files.items())) + \
            tuple(sorted(self.present)) + tuple(sorted(self.shadowed))

    def still_there(self, path: str) -> bool:
        """True if path exists but was skipped, or sits under a symlink or
        other odd entry we would not look through. Never a deletion."""
        return path in self.present or any(path.startswith(prefix) for prefix in self.shadowed)


class Folder:
    def __init__(self, root: Path, journal: Path):
        self.root = root
        self.journal = journal
        self._hashes: dict[str, tuple[FileStat, str]] = {}

    # ------------------------------------------------------------------
    # Looking

    def check(self) -> None:
        try:
            st = os.stat(self.root)
        except FileNotFoundError:
            raise FolderMissing(f"{self.root} does not exist (is the recipe share mounted?)") from None
        except OSError as e:
            raise FolderUnreadable(f"{self.root}: {e.strerror}") from None
        if not stat.S_ISDIR(st.st_mode):
            raise FolderMissing(f"{self.root} is not a folder")
        try:
            os.listdir(self.root)
        except OSError as e:
            raise FolderUnreadable(f"{self.root}: {e.strerror}") from None

    def _open_root(self) -> int:
        try:
            return os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | CLOEXEC)
        except FileNotFoundError:
            raise FolderMissing(f"{self.root} does not exist") from None
        except OSError as e:
            raise FolderUnreadable(f"{self.root}: {e.strerror}") from None

    def scan(self) -> Scan:
        result = Scan()
        fd = self._open_root()
        try:
            self._walk(fd, "", result)
        finally:
            os.close(fd)
        return result

    def _walk(self, dirfd: int, prefix: str, result: Scan) -> None:
        try:
            names = os.listdir(dirfd)
        except FileNotFoundError:
            raise ScanRace(prefix) from None
        except OSError as e:
            raise FolderUnreadable(f"{shown(prefix) or '.'}: {e.strerror}") from None
        for name in sorted(names):
            path = prefix + name
            if name.startswith("."):
                if not name.startswith(TEMP_PREFIX):
                    result.skipped[path] = "hidden"
                continue
            try:
                st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            except FileNotFoundError:
                raise ScanRace(path) from None
            except OSError as e:
                raise FolderUnreadable(f"{shown(path)}: {e.strerror}") from None
            kind = st.st_mode
            if stat.S_ISDIR(kind):
                try:
                    sub = os.open(name, DIR_FLAGS, dir_fd=dirfd)
                except (FileNotFoundError, NotADirectoryError):
                    raise ScanRace(path) from None
                except OSError as e:
                    if e.errno == errno.ELOOP:
                        raise ScanRace(path) from None
                    raise FolderUnreadable(f"{shown(path)}: {e.strerror}") from None
                try:
                    self._walk(sub, path + "/", result)
                finally:
                    os.close(sub)
                continue
            problem = path_problem(path)
            if stat.S_ISLNK(kind):
                result.skipped[path] = "symlink"
                result.shadowed.add(path + "/")
            elif not stat.S_ISREG(kind):
                result.skipped[path] = "not a regular file"
                result.shadowed.add(path + "/")
            elif problem:
                result.skipped[path] = "not a synced file type"
                continue
            elif st.st_size > MAX_FILE_BYTES:
                result.skipped[path] = "larger than 10 MB"
            else:
                result.files[path] = FileStat.of(st)
                continue
            if problem is None:
                result.present.add(path)

    def hash_files(self, scan: Scan, store: Callable[[bytes], str]) -> dict[str, Entry]:
        """Read every synced file and store its content in Git. Unchanged
        files (same size, times and inode as last time) are not read again."""
        result: dict[str, Entry] = {}
        racy_before = time.time_ns() - 2_000_000_000
        for path, fst in scan.files.items():
            cached = self._hashes.get(path)
            if cached and cached[0] == fst:
                result[path] = Entry("100644", cached[1], fst.size)
                continue
            try:
                data, st = self.read(path)
            except (FileNotFoundError, NotSafeFile, PathBlocked):
                raise ScanRace(path) from None
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ScanRace(path) from None
                raise FolderUnreadable(f"{shown(path)}: {e.strerror}") from None
            sha = store(data)
            if sha != blob_sha(data):
                raise RuntimeError("Git stored a different hash than expected")
            seen = FileStat.of(st)
            if seen.mtime_ns < racy_before and seen.ctime_ns < racy_before:
                self._hashes[path] = (seen, sha)
            result[path] = Entry("100644", sha, len(data))
        for gone in set(self._hashes) - set(scan.files):
            del self._hashes[gone]
        return result

    def read(self, path: str) -> tuple[bytes, os.stat_result]:
        dirfd, name = self.open_parent(path, create=False)
        try:
            return _read_at(dirfd, name)
        finally:
            os.close(dirfd)

    def current(self, path: str) -> str | None:
        """Hash of what is at path now: None if nothing, OTHER if not a plain file."""
        try:
            dirfd, name = self.open_parent(path, create=False)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except PathBlocked:
            return OTHER
        try:
            return _current_at(dirfd, name)
        finally:
            os.close(dirfd)

    # ------------------------------------------------------------------
    # Paths

    def open_parent(self, path: str, create: bool) -> tuple[int, str]:
        """Open the folder that holds path, one component at a time, never
        following a symlink. Returns (directory fd, file name)."""
        problem = path_problem(path)
        if problem:
            raise PathBlocked(f"{shown(path)} {problem}")
        parts = path.split("/")
        fd = self._open_root()
        try:
            for i, part in enumerate(parts[:-1]):
                try:
                    nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, 0o777, dir_fd=fd)
                    except FileExistsError:
                        pass
                    nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
                except OSError as e:
                    if e.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                        where = "/".join(parts[: i + 1])
                        raise PathBlocked(f"{shown(where)} is a symlink or a file, not a folder") from None
                    raise
                os.close(fd)
                fd = nfd
            return fd, parts[-1]
        except BaseException:
            os.close(fd)
            raise

    # ------------------------------------------------------------------
    # Changing

    def replace(self, path: str, expected: str | None, target: str | None,
                blob: Callable[[str], bytes], preserve: Callable[[str, bytes], None]) -> str:
        """Change path from content `expected` (None = absent) to `target`
        (None = delete), but only if it still holds `expected`.

        The old file is renamed aside before anything takes its place, then
        checked. If it is not the version we expected (the website saved it a
        moment ago), it is put back. The new file is linked in, which fails
        rather than overwrite anything that appeared in the meantime. So the
        only file ever removed is one whose content Git already has.
        """
        try:
            dirfd, name = self.open_parent(path, create=target is not None)
        except (FileNotFoundError, NotADirectoryError):
            return ALREADY if target is None else CHANGED
        except PathBlocked:
            return BLOCKED
        try:
            now = _current_at(dirfd, name)
            if now == target:
                return ALREADY
            if now == OTHER:
                return BLOCKED
            if now != expected:
                return CHANGED
            op = secrets.token_hex(8)
            new_name, old_name = f"{TEMP_PREFIX}{op}.new", f"{TEMP_PREFIX}{op}.old"
            self._journal_write({"path": path, "op": op, "expected": expected, "target": target})
            # moved: the file was renamed aside. old_safe: that aside copy holds
            # `expected` (which Git has) or has been put back, so removing it
            # loses nothing. Until both are true, an error leaves the aside copy
            # and the journal for recover() to put right.
            moved = old_safe = False
            try:
                if target is not None:
                    data = blob(target)
                    if blob_sha(data) != target:
                        raise RuntimeError(f"Git returned the wrong content for {shown(path)}")
                    _write_new(dirfd, new_name, data, like=name)
                    crashpoint("apply-temp-written")
                if expected is not None:
                    try:
                        os.rename(name, old_name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
                    except FileNotFoundError:
                        return CHANGED  # deleted on the website a moment ago
                    moved = True
                    crashpoint("apply-old-moved")
                    if _current_at(dirfd, old_name) != expected:
                        self._put_back(dirfd, old_name, name, path, preserve)
                        old_safe = True
                        return CHANGED
                if target is not None:
                    try:
                        os.link(new_name, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
                    except FileExistsError:
                        old_safe = True
                        return CHANGED  # saved on the website a moment ago; theirs stays
                    crashpoint("apply-new-linked")
                old_safe = True
                return DONE
            finally:
                _unlink_quietly(dirfd, new_name)
                if moved and old_safe:
                    _unlink_quietly(dirfd, old_name)
                os.fsync(dirfd)
                if not moved or old_safe:
                    self._journal_clear()
        finally:
            os.close(dirfd)

    def _put_back(self, dirfd: int, old_name: str, name: str, path: str,
                  preserve: Callable[[str, bytes], None]) -> None:
        try:
            os.link(old_name, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
        except FileExistsError:
            # Saved on the website twice while we looked: this in-between
            # version was about to be replaced anyway. Keep a copy in Git.
            data, _ = _read_at(dirfd, old_name)
            preserve(path, data)

    def recover(self, preserve: Callable[[str, bytes], None], known: Callable[[str], bool]) -> bool:
        """Finish or undo a change that a crash interrupted. True if there was one."""
        try:
            with open(self.journal, encoding="utf-8") as f:
                entry = json.load(f)
        except FileNotFoundError:
            return False
        path, op = entry["path"], entry["op"]
        if not isinstance(op, str) or not op.isalnum():
            raise RuntimeError("the apply journal is damaged")
        new_name, old_name = f"{TEMP_PREFIX}{op}.new", f"{TEMP_PREFIX}{op}.old"
        try:
            dirfd, name = self.open_parent(path, create=False)
        except (FileNotFoundError, NotADirectoryError, PathBlocked):
            self._journal_clear()  # the folder that would hold our temp files is gone
            return True
        try:
            old = _current_at(dirfd, old_name)
            if old is not None:
                try:
                    # The file is missing: the crash came after moving it aside.
                    os.link(old_name, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
                    log.warning("Recovered %s after an interrupted update", shown(path))
                    os.unlink(old_name, dir_fd=dirfd)
                except FileExistsError:
                    if old == OTHER:
                        # Not something we can read or store; never delete it.
                        log.error("Left %s/%s in place after an interrupted update: it is not a "
                                  "plain file of at most 10 MB", shown(os.path.dirname(path)), old_name)
                    else:
                        if not known(old):
                            data, _ = _read_at(dirfd, old_name)
                            preserve(path, data)
                        os.unlink(old_name, dir_fd=dirfd)
            _unlink_quietly(dirfd, new_name)
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
        self._journal_clear()
        return True

    def leftovers(self) -> list[str]:
        """Our hidden temp files still in the folder (there should be none)."""
        found = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            found += [os.path.join(dirpath, f) for f in filenames if f.startswith(TEMP_PREFIX)]
        return found

    def _journal_write(self, entry: dict) -> None:
        atomic_write(self.journal, json.dumps(entry).encode())

    def _journal_clear(self) -> None:
        try:
            os.unlink(self.journal)
        except FileNotFoundError:
            return
        _fsync_dir(self.journal.parent)


def _read_at(dirfd: int, name: str) -> tuple[bytes, os.stat_result]:
    fd = os.open(name, READ_FLAGS, dir_fd=dirfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise NotSafeFile("not a regular file")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise NotSafeFile("larger than 10 MB")
            chunks.append(chunk)
        return b"".join(chunks), st
    finally:
        os.close(fd)


def _current_at(dirfd: int, name: str) -> str | None:
    try:
        data, _ = _read_at(dirfd, name)
    except FileNotFoundError:
        return None
    except NotSafeFile:
        return OTHER
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO, errno.EACCES, errno.EPERM):
            return OTHER
        raise
    return blob_sha(data)


def _write_new(dirfd: int, name: str, data: bytes, like: str) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | CLOEXEC, 0o666, dir_fd=dirfd)
    try:
        try:
            st = os.stat(like, dir_fd=dirfd, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode):
                os.fchmod(fd, stat.S_IMODE(st.st_mode) & 0o666)
        except FileNotFoundError:
            pass
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


def _unlink_quietly(dirfd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dirfd)
    except FileNotFoundError:
        pass


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    """Replace path with data so that a crash leaves either the old or the new file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | CLOEXEC, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(path.parent)
