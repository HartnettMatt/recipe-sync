"""A kill at each stage of a cycle, followed by a restart.

Each test runs the real command line (`python -m recipe_sync once`) in a
child process that exits on the spot (os._exit, as a power cut would: no
cleanup, no finally blocks) at one named point, then runs it again normally
and checks that nothing was lost and both sides agree.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest

from helpers import ROOT, SEED, SyncTestCase

from recipe_sync.crash import CRASH_EXIT_CODE, POINTS
from recipe_sync.files import blob_sha

CHICKEN = "Dinner/Lemon Chicken.cook"
SOUP = "Soups/Tomato Soup.cook"
BROWNIES = "Desserts/Brownies.cook"
PANCAKES = "Breakfast/Pancakes.cook"

# Points a cycle passes when the website and GitHub both changed something.
EVERY_CYCLE = POINTS
# Points a first run passes: it commits the folder, merges, pushes and only
# downloads files that are missing, so it never moves an old file aside.
FIRST_RUN = tuple(p for p in POINTS if p not in ("apply-old-moved",))


class KillAndRestart(SyncTestCase):
    def run_cli(self, crash: str | None = None) -> subprocess.CompletedProcess:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "REPO_URL": str(self.github.path),
            "RECIPES_DIR": str(self.web.root),
            "STATE_DIR": str(self.state),
            "QUIET_SECONDS": "0",
            "POLL_SECONDS": "1",
        }
        if crash:
            env["RECIPE_SYNC_CRASH_AT"] = crash
        return subprocess.run([sys.executable, "-m", "recipe_sync", "once"], env=env, capture_output=True,
                              text=True, timeout=120)

    def restart_until_settled(self) -> str:
        output = ""
        for _ in range(3):
            proc = self.run_cli()
            output += proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)
        return output

    def check_everything_kept(self, output: str, versions: dict[str, bytes], gone: list[str]) -> None:
        self.assertInSync()
        remote = self.github.files()
        for path, data in versions.items():
            self.assertEqual(remote.get(path), data, path)
        for path in gone:
            self.assertNotIn(path, remote)
        history = self.github.blobs_in_history()
        for data in SEED.values():
            self.assertIn(blob_sha(data if isinstance(data, bytes) else data.encode()), history)
        for path in ("README.md", ".github/workflows/validate.yml", "Basics/.gitkeep"):
            self.assertIn(path, remote)
        self.assertNoLeftovers()
        self.assertNotIn("conflicting edits", output, "a crash must not look like a conflict")
        self.assertNotIn("Traceback", output)

    def both_sides_change(self) -> tuple[dict[str, bytes], list[str]]:
        self.web.write(CHICKEN, "web edit\n")
        self.github.commit({SOUP: "github edit\n", BROWNIES: None, PANCAKES: "github add\n"})
        return {CHICKEN: b"web edit\n", SOUP: b"github edit\n", PANCAKES: b"github add\n"}, [BROWNIES]

    def test_every_point_in_a_normal_cycle(self):
        for point in EVERY_CYCLE:
            with self.subTest(point=point):
                self.setUp()
                self.seed()
                self.assertEqual(self.run_cli().returncode, 0)
                before = self.github.head()
                versions, gone = self.both_sides_change()
                proc = self.run_cli(crash=point)
                self.assertEqual(proc.returncode, CRASH_EXIT_CODE, f"{point} was not reached:\n{proc.stdout}")
                if point == "apply-old-moved":
                    # Files are updated in path order; the first one moved aside
                    # is the deletion of the brownies.
                    self.assertFalse((self.web.root / BROWNIES).exists(), "the crash left the file moved aside")
                    self.assertTrue(list((self.web.root / "Desserts").glob(".recipe-sync.*.old")))
                output = self.restart_until_settled()
                self.check_everything_kept(output, versions, gone)
                self.assertTrue(self.github.is_ancestor(before), "GitHub's history was kept")
                self.assertIn(blob_sha(b"web edit\n"), self.github.blobs_in_history())

    def test_every_point_in_a_first_run(self):
        for point in FIRST_RUN:
            with self.subTest(point=point):
                self.setUp()
                head = self.seed()
                self.web.write("Breakfast/Toast.cook", "local only\n")
                self.web.write(CHICKEN, "local version\n")
                proc = self.run_cli(crash=point)
                self.assertEqual(proc.returncode, CRASH_EXIT_CODE, f"{point} was not reached:\n{proc.stdout}")
                output = self.restart_until_settled()
                self.assertInSync()
                remote = self.github.files()
                self.assertEqual(remote["Breakfast/Toast.cook"], b"local only\n")
                self.assertEqual(remote[CHICKEN], b"local version\n")
                self.assertTrue(self.github.is_ancestor(head))
                self.assertIn(blob_sha(SEED[CHICKEN].encode()), self.github.blobs_in_history())
                self.assertNoLeftovers()
                self.assertNotIn("Traceback", output)

    def test_crash_while_deleting_restores_then_deletes(self):
        self.seed()
        self.assertEqual(self.run_cli().returncode, 0)
        self.github.commit({BROWNIES: None})
        proc = self.run_cli(crash="apply-old-moved")
        self.assertEqual(proc.returncode, CRASH_EXIT_CODE)
        self.assertFalse((self.web.root / BROWNIES).exists())
        output = self.restart_until_settled()
        self.assertInSync()
        self.assertNotIn(BROWNIES, self.github.files())
        self.assertNotIn("Removed", "".join(c["message"] for c in self.github.log()[:1] if "Recipe site" in
                                             c["author"]), "the crash must not be committed as a website deletion")
        self.assertNoLeftovers()
        self.assertNotIn("Traceback", output)


if __name__ == "__main__":
    unittest.main()
