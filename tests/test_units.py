"""Smaller pieces: settings, SSH options, host keys, merge rule, alerts, health."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stdout
from pathlib import Path

from helpers import ROOT

from recipe_sync import __main__ as cli
from recipe_sync.config import Config, ConfigError
from recipe_sync.files import is_synced, path_problem
from recipe_sync.gitrepo import Entry, Git, GitError, RemoteError, classify, ssh_command
from recipe_sync.state import Alerts, Status, health
from recipe_sync.sync import deletion_token, snapshot_message, three_way

# GitHub's published fingerprints (https://api.github.com/meta, ssh_key_fingerprints).
GITHUB_FINGERPRINTS = {
    "ssh-ed25519": "+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
    "ecdsa-sha2-nistp256": "p2QAMXNIC1TJYWeIOttrVc98/R1BUFWu3/LiyKgUfQM",
    "ssh-rsa": "uNiVztksCsDhcc0u9e8BujQXVUpKZIDTMczCvj3tD2s",
}


class Settings(unittest.TestCase):
    def test_defaults(self):
        c = Config.from_env({"REPO_URL": "git@github.com:someone/recipes.git"})
        self.assertEqual((c.branch, c.poll_seconds, c.quiet_seconds, c.alert_url), ("main", 60, 60, None))
        self.assertEqual(str(c.recipes_dir), "/recipes")
        self.assertEqual(str(c.state_dir), "/state")
        self.assertEqual(str(c.ssh_key), "/ssh/id_ed25519")
        self.assertTrue(c.uses_ssh)

    def test_accepted_and_refused_remotes(self):
        for url in ("git@github.com:a/b.git", "git@github.com:a/b", "ssh://git@github.com/a/b.git",
                    "ssh://git@ssh.github.com:443/a/b.git", "/srv/recipes.git"):
            Config.from_env({"REPO_URL": url})
        for url in ("", "https://github.com/a/b.git", "git@gitlab.com:a/b.git", "ext::sh -c touch% /tmp/x",
                    "-uhack", "git@github.com:a/b.git; rm -rf /"):
            with self.assertRaises(ConfigError, msg=url):
                Config.from_env({"REPO_URL": url})

    def test_numbers_branch_and_alert_url(self):
        base = {"REPO_URL": "git@github.com:a/b.git"}
        c = Config.from_env(base | {"POLL_SECONDS": "30", "QUIET_SECONDS": "0", "BRANCH": "recipes/live",
                                    "ALERT_URL": "https://ntfy.sh/topic"})
        self.assertEqual((c.poll_seconds, c.quiet_seconds, c.branch), (30, 0, "recipes/live"))
        for bad in ({"POLL_SECONDS": "soon"}, {"POLL_SECONDS": "0"}, {"QUIET_SECONDS": "-1"},
                    {"BRANCH": "../x"}, {"BRANCH": "-x"}, {"BRANCH": "a..b"}, {"ALERT_URL": "ntfy.sh/x"}):
            with self.assertRaises(ConfigError, msg=bad):
                Config.from_env(base | bad)


class Ssh(unittest.TestCase):
    def test_host_keys_are_checked_strictly_and_only_this_key_is_used(self):
        command = ssh_command(Path("/ssh/id_ed25519"), Path("/etc/recipe-sync/github_known_hosts"))
        self.assertIn("StrictHostKeyChecking=yes", command)
        for weak in ("StrictHostKeyChecking=no", "StrictHostKeyChecking=off", "accept-new",
                     "UserKnownHostsFile=/dev/null"):
            self.assertNotIn(weak, command)
        self.assertIn("UserKnownHostsFile=/etc/recipe-sync/github_known_hosts", command)
        self.assertIn("GlobalKnownHostsFile=/dev/null", command)
        self.assertIn("IdentitiesOnly=yes", command)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("-F /dev/null", command)

    def test_known_hosts_holds_exactly_githubs_published_keys(self):
        # The source file in a checkout; the installed copy inside the image.
        path = ROOT / "github_known_hosts"
        if not path.exists():
            path = Path("/etc/recipe-sync/github_known_hosts")
        lines = path.read_text().splitlines()
        self.assertEqual(len(lines), 6)
        for line in lines:
            host, kind, key = line.split()
            self.assertIn(host, ("github.com", "[ssh.github.com]:443"))
            digest = base64.b64encode(hashlib.sha256(base64.b64decode(key)).digest()).decode().rstrip("=")
            self.assertEqual(digest, GITHUB_FINGERPRINTS[kind], kind)

    def test_errors_are_classified(self):
        self.assertEqual(classify("Host key verification failed.\nfatal: Could not read").kind, "hostkey")
        self.assertEqual(classify("git@github.com: Permission denied (publickey).").kind, "auth")
        self.assertEqual(classify("ssh: Could not resolve hostname github.com").kind, "unreachable")
        self.assertEqual(classify("error: object abc: hasDotdot: contains '..'\nfatal: fsck error").kind, "invalid")

    def test_github_write_refusals_are_auth_errors(self):
        # What GitHub prints when the deploy key cannot push. These must alert at once,
        # not wait an hour as "unreachable".
        read_only = ("ERROR: The key you are authenticating with has been marked as read only.\n"
                     "fatal: Could not read from remote repository.\n\n"
                     "Please make sure you have the correct access rights\nand the repository exists.\n")
        denied_key = ("ERROR: Permission to HartnettMatt/RecipeRepo.git denied to deploy key\n"
                      "fatal: Could not read from remote repository.\n")
        denied_user = ("remote: Permission to someone/recipes.git denied to someone-else.\n"
                       "fatal: unable to access 'https://github.com/someone/recipes.git/': "
                       "The requested URL returned error: 403\n")
        for text in (read_only, denied_key, denied_user):
            with self.subTest(text=text.splitlines()[0]):
                self.assertEqual(classify(text).kind, "auth")
        # The detail kept for logs and alerts still names the reason.
        self.assertIn("marked as read only", classify(read_only).detail)

    def test_push_reports_a_read_only_key_as_an_auth_error(self):
        git = Git(Path("/nonexistent"), Path("/nonexistent-index"))
        stderr = ("ERROR: The key you are authenticating with has been marked as read only.\n"
                  "fatal: Could not read from remote repository.\n")
        with mock.patch.object(Git, "run", side_effect=GitError(["git", "push"], 128, "", stderr)):
            with self.assertRaises(RemoteError) as caught:
                git.push("git@github.com:o/r.git", "0" * 40, "main")
        self.assertEqual(caught.exception.kind, "auth")


class Paths(unittest.TestCase):
    def test_synced_list(self):
        for path in ("Dinner/Lemon Chicken.cook", "Weekly.menu", "a/b.jpg", "a/b.JPEG", "a/b.png", "a/b.webp",
                     "config/aisle.conf", "Crème brûlée.cook"):
            self.assertTrue(is_synced(path), path)
        for path in ("README.md", "config/pantry.conf", "aisle.conf", "a/b.gif", "a/b.heic", ".shopping-list",
                     "Dinner/.x.cook", ".github/x.cook", "../x.cook", "/x.cook", "a//b.cook", "a/./b.cook",
                     "a/b\n.cook", "Config/aisle.conf"):
            self.assertFalse(is_synced(path), path)
        self.assertEqual(path_problem("a/../b.cook"), "would leave the recipe folder")


class MergeRule(unittest.TestCase):
    def e(self, sha: str) -> Entry:
        return Entry("100644", sha * 40, 1)

    def test_three_way(self):
        base = {"same": self.e("1"), "web": self.e("1"), "gh": self.e("1"), "both": self.e("1"),
                "webdel": self.e("1"), "ghdel": self.e("1"), "bothdel": self.e("1")}
        web = {"same": self.e("1"), "web": self.e("2"), "gh": self.e("1"), "both": self.e("2"),
               "ghdel": self.e("2"), "new": self.e("5"), "clash": self.e("6")}
        gh = {"same": self.e("1"), "web": self.e("1"), "gh": self.e("3"), "both": self.e("3"),
              "webdel": self.e("3"), "clash": self.e("7")}
        result, conflicts = three_way(base, web, gh)
        self.assertEqual(result, {"same": self.e("1"), "web": self.e("2"), "gh": self.e("3"),
                                  "both": self.e("2"), "webdel": self.e("3"), "ghdel": self.e("2"),
                                  "new": self.e("5"), "clash": self.e("6")})
        self.assertEqual(conflicts, ["both", "clash", "ghdel", "webdel"])

    def test_messages(self):
        old = {"Soups/A.cook": Entry("100644", "1" * 40, 1), "README.md": Entry("100644", "2" * 40, 1)}
        new = {"Soups/A.cook": Entry("100644", "3" * 40, 1), "Soups/B.cook": Entry("100644", "4" * 40, 1)}
        message = snapshot_message(old, new)
        self.assertTrue(message.startswith("Recipe site: add B; change A\n"))
        self.assertNotIn("README", message, "only recipe files are listed")
        many = {f"Dinner/A very long recipe name {i}.cook": Entry("100644", "5" * 40, 1) for i in range(9)}
        self.assertTrue(snapshot_message({}, many).startswith("Recipe site: 9 added\n"))
        self.assertNotEqual(deletion_token("web", ["a"]), deletion_token("web", ["b"]))
        self.assertNotEqual(deletion_token("web", ["a"]), deletion_token("github", ["a"]))


class AlertLimits(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.now = 1000.0
        self.sent = []
        self.status = Status(self.dir / "status.json")
        self.alerts = Alerts(self.status, lambda: self.now, lambda t, m: self.sent.append((t, m)))

    def test_one_per_problem_per_six_hours_and_one_when_cleared(self):
        for _ in range(5):
            self.alerts.problem("p", "Title", "message")
            self.now += 3600
        self.alerts.flush()
        self.assertEqual(len(self.sent), 1)
        self.now += 3600  # 6 hours after the first
        self.alerts.problem("p", "Title", "message")
        self.alerts.flush()
        self.assertEqual(len(self.sent), 2)
        self.alerts.resolved("p", "fixed")
        self.alerts.resolved("p", "fixed")
        self.alerts.flush()
        self.assertEqual(len(self.sent), 3)
        self.assertIn("cleared", self.sent[-1][0])
        self.alerts.resolved("never-raised", "x")
        self.alerts.flush()
        self.assertEqual(len(self.sent), 3)

    def test_undelivered_alerts_wait_in_the_outbox(self):
        def down(title, message):
            raise OSError("no network")

        self.alerts.sender = down
        self.alerts.event("e", "Title", "message")
        self.alerts.flush()
        self.status.save()
        self.assertEqual(len(json.loads((self.dir / "status.json").read_text())["outbox"]), 1)
        self.alerts.sender = lambda t, m: self.sent.append((t, m))
        self.alerts.flush()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.status["outbox"], [])


class Health(unittest.TestCase):
    def test_reasons(self):
        d = Path(tempfile.mkdtemp())
        path = d / "status.json"
        self.assertEqual(health(path, 0), ["no status yet"])
        path.write_text(json.dumps({"last_cycle_completed": 1000, "stops": {}, "unreachable_since": None}))
        self.assertEqual(health(path, 1200), [])
        self.assertTrue(health(path, 1301))
        path.write_text(json.dumps({"last_cycle_completed": 5000, "stops": {}, "unreachable_since": 1000}))
        self.assertEqual(health(path, 4599), [])
        self.assertTrue(health(path, 4600 + 1))
        path.write_text(json.dumps({"last_cycle_completed": 5000, "unreachable_since": None,
                                    "stops": {"recipes-missing": {"message": "gone", "token": None}}}))
        self.assertEqual(health(path, 5001), ["stopped for safety: gone"])

    def test_cli_health_exit_codes(self):
        d = Path(tempfile.mkdtemp())
        import os
        import time
        os.environ["STATE_DIR"] = str(d)
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["health"]), 1)
            (d / "status.json").write_text(json.dumps({"last_cycle_completed": time.time(), "stops": {}}))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["health"]), 0)
        finally:
            del os.environ["STATE_DIR"]


if __name__ == "__main__":
    unittest.main()
