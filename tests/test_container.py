"""Checks that only make sense inside the built image: that the tests really
ran as UID 568, with a read-only root filesystem and no capabilities, and
that ssh accepts that user. Skipped elsewhere."""

from __future__ import annotations

import errno
import os
import subprocess
import unittest

IN_CONTAINER = os.environ.get("RECIPE_SYNC_IN_CONTAINER") == "1"


@unittest.skipUnless(IN_CONTAINER, "only inside the image (set RECIPE_SYNC_IN_CONTAINER=1)")
class Container(unittest.TestCase):
    def test_runs_as_568(self):
        self.assertEqual((os.getuid(), os.getgid()), (568, 568))

    def test_root_filesystem_is_read_only(self):
        for path in ("/app/x", "/etc/x", "/x"):
            with self.assertRaises(OSError) as caught:
                open(path, "w").close()
            self.assertIn(caught.exception.errno, (errno.EROFS, errno.EACCES), path)
        # Even where the user could write, the filesystem refuses.
        with open("/proc/self/mounts") as f:
            root = [line.split() for line in f if line.split()[1] == "/"]
        self.assertTrue(root and "ro" in root[-1][3].split(","), root)

    def test_no_capabilities(self):
        with open("/proc/self/status") as f:
            caps = dict(line.split(":\t", 1) for line in f if line.startswith("Cap"))
        for name in ("CapEff", "CapPrm", "CapBnd", "CapAmb"):
            self.assertEqual(int(caps[name].strip(), 16), 0, name)

    def test_tmp_is_writable(self):
        with open("/tmp/probe", "w") as f:
            f.write("x")
        os.unlink("/tmp/probe")

    def test_ssh_accepts_this_user(self):
        # ssh exits with "No user exists for uid" when there is no passwd entry.
        proc = subprocess.run(["ssh", "-G", "-F", "/dev/null", "github.com"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_git_is_new_enough(self):
        out = subprocess.run(["git", "merge-tree", "-h"], capture_output=True, text=True)
        self.assertIn("--write-tree", out.stdout + out.stderr)
        # git prints the option as "--[no-]strategy-option" in its help.
        self.assertIn("strategy-option", out.stdout + out.stderr)

    def test_github_keys_are_installed_read_only(self):
        st = os.stat("/etc/recipe-sync/github_known_hosts")
        self.assertEqual(st.st_mode & 0o222, 0)


if __name__ == "__main__":
    unittest.main()
