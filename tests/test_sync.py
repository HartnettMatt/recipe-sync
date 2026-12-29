"""Sync scenarios, run against real Git repositories in temporary folders."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import stat
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from helpers import SEED, SyncTestCase

from recipe_sync import __main__ as cli
from recipe_sync import files as files_module
from recipe_sync.files import TEMP_PREFIX, blob_sha
from recipe_sync.gitrepo import Git, classify
from recipe_sync.state import AlreadyRunning, health
from recipe_sync.sync import BASE

SITE = "Recipe site <recipe-site@localhost>"
CHICKEN = "Dinner/Lemon Chicken.cook"
SOUP = "Soups/Tomato Soup.cook"
BROWNIES = "Desserts/Brownies.cook"


def allow(state, token) -> None:
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert cli.allow_once(state, token) == 0


class FirstRun(SyncTestCase):
    def test_empty_folder_downloads_everything_and_commits_nothing(self):
        head = self.seed()
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.github.head(), head, "nothing should have been pushed")
        self.assertFalse((self.web.root / "README.md").exists(), "only recipe files are written")
        self.assertFalse((self.web.root / ".github").exists())
        self.assertNoLeftovers()

    def test_local_only_files_are_committed_and_missing_files_downloaded(self):
        head = self.seed()
        self.web.write("Breakfast/Pancakes.cook", "Whisk @flour{200%g}.\n")
        self.web.write(SOUP, SEED[SOUP])  # same as GitHub
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        remote = self.github.files()
        self.assertEqual(remote["Breakfast/Pancakes.cook"], b"Whisk @flour{200%g}.\n")
        for path in SEED:  # nothing on GitHub was deleted, recipe or not
            self.assertIn(path, remote)
        self.assertTrue(self.github.is_ancestor(head))
        newest = self.github.log()[0]
        self.assertEqual(len(newest["parents"]), 2)
        self.assertEqual(newest["author"], SITE)
        self.assertEqual(newest["committer"], SITE)
        self.assertEqual(self.sent, [])

    def test_file_on_both_sides_with_different_content_keeps_web_version(self):
        head = self.seed()
        self.web.write(CHICKEN, "web version\n")
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.github.files()[CHICKEN], b"web version\n")
        merge = self.github.log()[0]
        self.assertEqual(len(merge["parents"]), 2, "kept in a normal merge commit")
        self.assertIn(blob_sha(SEED[CHICKEN].encode()), self.github.blobs_in_history())
        self.assertEqual(len(self.sent), 1)
        self.assertIn(CHICKEN, self.sent[0][1])
        self.assertIn(head[:12], self.sent[0][1], "the alert names the commit holding GitHub's version")
        self.assertEqual(self.github.show(head, CHICKEN), SEED[CHICKEN].encode())

    def test_empty_github_repository_gets_the_folder(self):
        self.web.write(SOUP, "soup\n")
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        self.assertEqual(self.github.files(), {SOUP: b"soup\n"})
        self.assertInSync()

    def test_github_unreachable_on_first_run_then_merges_unrelated_histories(self):
        self.seed()
        moved = self.tmp / "away.git"
        os.rename(self.github.path, moved)
        self.web.write("Breakfast/Toast.cook", "toast\n")
        self.web.write(CHICKEN, "web chicken\n")
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        os.rename(moved, self.github.path)
        self.assertTrue(self.cycle(s, advance=3600))
        self.assertInSync()
        remote = self.github.files()
        self.assertEqual(remote[CHICKEN], b"web chicken\n")
        self.assertIn("README.md", remote)
        self.assertIn(SOUP, remote)
        self.assertIn(blob_sha(SEED[CHICKEN].encode()), self.github.blobs_in_history())


class WebChanges(SyncTestCase):
    def test_add_edit_delete(self):
        s = self.synced_start()
        self.web.write("Soups/Pea Soup.cook", "Simmer @peas{500%g}.\n")
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        newest = self.github.log()[0]
        self.assertEqual(newest["author"], SITE)
        self.assertEqual(newest["committer"], SITE)
        self.assertTrue(newest["message"].startswith("Recipe site: add Pea Soup"))
        self.assertIn("Added:\n  Soups/Pea Soup.cook", newest["message"])

        self.web.write(CHICKEN, "less salt\n")
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertIn("change Lemon Chicken", self.github.log()[0]["message"])

        self.web.delete(BROWNIES)
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        message = self.github.log()[0]["message"]
        self.assertIn("remove Brownies", message)
        self.assertIn("Removed:\n  Desserts/Brownies.cook", message)
        for path in ("README.md", ".github/workflows/validate.yml", "Basics/.gitkeep"):
            self.assertIn(path, self.github.files())
        self.assertNoLeftovers()

    def test_several_changes_in_one_commit_list_every_recipe(self):
        s = self.synced_start()
        self.web.write("Soups/Pea Soup.cook", "peas\n")
        self.web.write(CHICKEN, "edited\n")
        self.web.delete(BROWNIES)
        before = len(self.github.log())
        self.assertTrue(self.cycle(s))
        self.assertEqual(len(self.github.log()), before + 1)
        message = self.github.log()[0]["message"]
        self.assertIn("add Pea Soup; change Lemon Chicken; remove Brownies", message)

    def test_photo_upload(self):
        s = self.synced_start()
        photo = os.urandom(300_000)
        self.web.write("Soups/Tomato Soup.jpg", photo)
        self.web.write("Soups/Tomato Soup 2.JPG", photo[:1000])
        self.web.write("Desserts/Brownies.webp", b"RIFF....WEBP")
        self.web.write("Desserts/Brownies.png", b"\x89PNG\r\n\x1a\n")
        self.web.write("Desserts/Brownies.gif", b"GIF89a")  # not a synced type
        self.web.write("Desserts/Huge.jpeg", b"\0" * (10 * 1024 * 1024 + 1))
        with self.assertLogs("recipe_sync", "INFO") as logs:
            self.assertTrue(self.cycle(s))
            self.assertTrue(self.cycle(s))
        remote = self.github.files()
        self.assertEqual(remote["Soups/Tomato Soup.jpg"], photo)
        self.assertEqual(remote["Soups/Tomato Soup 2.JPG"], photo[:1000])
        self.assertIn("Desserts/Brownies.webp", remote)
        self.assertIn("Desserts/Brownies.png", remote)
        self.assertNotIn("Desserts/Brownies.gif", remote)
        self.assertNotIn("Desserts/Huge.jpeg", remote)
        text = "\n".join(logs.output)
        self.assertIn("Desserts/Huge.jpeg: larger than 10 MB", text)
        self.assertIn("Desserts/Brownies.gif: not a synced file type", text)
        # The big file stays on the website and is never treated as deleted.
        self.assertTrue(self.cycle(s))
        self.assertTrue((self.web.root / "Desserts/Huge.jpeg").exists())

    def test_oversized_replacement_is_not_a_deletion(self):
        s = self.synced_start()
        self.web.write("Dinner/Lemon Chicken.jpg", b"\0" * (10 * 1024 * 1024 + 5))
        self.assertTrue(self.cycle(s, times=2))
        self.assertEqual(self.github.files()["Dinner/Lemon Chicken.jpg"], SEED["Dinner/Lemon Chicken.jpg"])
        self.assertEqual(len(self.web.read("Dinner/Lemon Chicken.jpg")), 10 * 1024 * 1024 + 5)

    def test_hidden_and_other_files_are_skipped_and_logged_once(self):
        s = self.synced_start()
        self.web.write(".shopping-list", "eggs\n")
        self.web.write("Dinner/.draft.cook", "draft\n")
        self.web.write("config/pantry.conf", "[pantry]\n")
        self.web.write("notes.txt", "notes\n")
        with self.assertLogs("recipe_sync", "INFO") as logs:
            self.assertTrue(self.cycle(s, times=4))
        text = "\n".join(logs.output)
        self.assertEqual(text.count(".shopping-list: hidden"), 1)
        self.assertIn("Dinner/.draft.cook: hidden", text)
        remote = self.github.files()
        for path in (".shopping-list", "Dinner/.draft.cook", "config/pantry.conf", "notes.txt"):
            self.assertNotIn(path, remote)

    def test_unlisted_repository_files_are_never_deleted(self):
        self.seed({"notes.md": "notes\n", "Dinner/old.gif": b"GIF89a", ".github/CODEOWNERS": "* @x\n"})
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        paths = sorted(self.web.files())
        for path in paths[:-1]:
            self.web.delete(path)
            self.assertTrue(self.cycle(s))
        self.web.delete(paths[-1])
        self.assertFalse(self.cycle(s), "an empty folder stops syncing")
        allow(self.state, s.status["stops"]["recipes-empty"]["token"])
        self.assertTrue(self.cycle(s))
        remote = self.github.files()
        for path in ("README.md", "notes.md", "Dinner/old.gif", ".github/CODEOWNERS", "Basics/.gitkeep"):
            self.assertIn(path, remote)
        self.assertEqual(self.github.synced(), {})


class QuietPeriod(SyncTestCase):
    def test_waits_until_no_file_changed_for_quiet_seconds(self):
        s = self.synced_start(quiet_seconds=60)
        before = self.github.head()
        commits = len(self.github.log())
        self.web.write(SOUP, "one\n")
        self.assertTrue(self.cycle(s, advance=10))   # change seen
        self.assertTrue(self.cycle(s, advance=30))   # 30 s quiet
        self.assertEqual(self.github.head(), before)
        self.web.write(CHICKEN, "two\n")
        self.assertTrue(self.cycle(s, advance=30))   # another change: the clock restarts
        self.assertTrue(self.cycle(s, advance=50))
        self.assertEqual(self.github.head(), before)
        self.assertTrue(self.cycle(s, advance=15))   # 65 s quiet
        self.assertInSync()
        self.assertEqual(len(self.github.log()), commits + 1, "both edits in one snapshot")

    def test_snapshots_anyway_after_ten_minutes_of_activity(self):
        s = self.synced_start(quiet_seconds=60)
        before = self.github.head()
        # A change every 59 seconds: never 60 seconds of quiet.
        for n in range(11):  # changes seen from 0 s to 590 s
            self.web.write(SOUP, f"edit {n}\n")
            self.assertTrue(self.cycle(s, advance=59))
            self.assertEqual(self.github.head(), before, f"no snapshot {n * 59} s into the activity")
        self.web.write(SOUP, "edit 11\n")
        self.assertTrue(self.cycle(s, advance=59))  # 649 s: past 10 minutes
        self.assertNotEqual(self.github.head(), before)
        self.assertEqual(self.github.files()[SOUP], b"edit 11\n")

    def test_github_changes_still_arrive_while_the_website_is_busy(self):
        s = self.synced_start(quiet_seconds=60)
        self.web.write(SOUP, "busy\n")
        self.assertTrue(self.cycle(s, advance=5))
        self.github.commit({BROWNIES: "github brownies\n"})
        self.web.write(SOUP, "still busy\n")
        self.assertTrue(self.cycle(s, advance=5))
        self.assertEqual(self.web.read(BROWNIES), b"github brownies\n")
        self.assertEqual(self.web.read(SOUP), b"still busy\n", "an unsaved website edit is never overwritten")


class GitHubChanges(SyncTestCase):
    def test_remote_add_edit_delete_reach_the_folder(self):
        s = self.synced_start()
        theirs = self.github.commit({"Soups/Pea Soup.cook": "peas\n", CHICKEN: "github chicken\n", BROWNIES: None})
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertFalse((self.web.root / BROWNIES).exists())
        self.assertEqual(self.github.head(), theirs, "nothing of ours to push")
        self.assertNoLeftovers()

    def test_remote_merge_of_edits_to_different_files(self):
        s = self.synced_start()
        theirs = self.github.commit({SOUP: "github soup\n"})
        self.web.write(CHICKEN, "web chicken\n")
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.web.read(SOUP), b"github soup\n")
        self.assertEqual(self.github.files()[CHICKEN], b"web chicken\n")
        merge = self.github.log()[0]
        self.assertEqual(len(merge["parents"]), 2)
        self.assertIn(theirs, merge["parents"])
        self.assertEqual(merge["author"], SITE)
        self.assertEqual(self.sent, [])

    def test_same_file_conflict_keeps_whole_web_file_in_a_merge(self):
        s = self.synced_start()
        theirs = self.github.commit({CHICKEN: "github line 1\nsame\n"}, "Fix chicken on GitHub")
        self.web.write(CHICKEN, "web line 1\nsame\n")
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.github.files()[CHICKEN], b"web line 1\nsame\n")
        merge = self.github.log()[0]
        self.assertEqual(merge["parents"][1], theirs)
        self.assertEqual(self.github.show(theirs, CHICKEN), b"github line 1\nsame\n")
        self.assertEqual(len(self.sent), 1)
        self.assertIn(CHICKEN, self.sent[0][1])
        self.assertIn(theirs[:12], self.sent[0][1])
        self.assertNotIn("same", self.alerts_text(), "alerts never include file contents")

    def test_edits_to_different_parts_of_one_file_still_keep_the_web_file(self):
        s = self.synced_start()
        self.github.commit({CHICKEN: "".join(f"line {i}\n" for i in range(20)) + "github end\n"}, parent=True)
        self.assertTrue(self.cycle(s))
        theirs = self.github.commit({CHICKEN: "github start\n" + "".join(f"line {i}\n" for i in range(1, 20))
                                     + "github end\n"})
        self.web.write(CHICKEN, "".join(f"line {i}\n" for i in range(20)) + "web end\n")
        self.assertTrue(self.cycle(s))
        self.assertEqual(self.github.files()[CHICKEN], self.web.read(CHICKEN))
        self.assertTrue(self.web.read(CHICKEN).endswith(b"web end\n"))
        self.assertTrue(self.github.is_ancestor(theirs))
        self.assertEqual(len(self.sent), 1)

    def test_web_delete_versus_github_edit_keeps_the_edit(self):
        s = self.synced_start()
        theirs = self.github.commit({SOUP: "github soup\n"})
        self.web.delete(SOUP)
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.web.read(SOUP), b"github soup\n")
        self.assertTrue(self.github.is_ancestor(theirs))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("The website deleted Soups/Tomato Soup.cook", self.sent[0][1])

    def test_github_delete_versus_web_edit_keeps_the_edit(self):
        s = self.synced_start()
        theirs = self.github.commit({SOUP: None}, "Remove soup")
        self.web.write(SOUP, "web soup\n")
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.github.files()[SOUP], b"web soup\n")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("GitHub deleted Soups/Tomato Soup.cook", self.sent[0][1])
        self.assertIn(theirs[:12], self.sent[0][1])

    def test_push_race_fetches_merges_and_pushes_again(self):
        s = self.synced_start()
        self.web.write(CHICKEN, "web chicken\n")
        real_push = Git.push
        racing = []

        def push(git, url, sha, branch):
            if not racing:
                racing.append(self.github.commit({SOUP: "pushed in between\n"}))
            return real_push(git, url, sha, branch)

        with mock.patch.object(Git, "push", push):
            self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.web.read(SOUP), b"pushed in between\n")
        self.assertEqual(self.github.files()[CHICKEN], b"web chicken\n")
        self.assertTrue(self.github.is_ancestor(racing[0]), "never force-pushed over GitHub's commit")

    def test_github_symlink_and_submodule_entries_are_not_written(self):
        s = self.synced_start()
        self.github.commit({"Dinner/Link.cook": "/etc/passwd"}, mode="120000")
        with self.assertLogs("recipe_sync", "WARNING") as logs:
            self.assertTrue(self.cycle(s))
        self.assertFalse(os.path.lexists(self.web.root / "Dinner/Link.cook"))
        self.assertIn("Not writing Dinner/Link.cook from GitHub: it is a symlink", "\n".join(logs.output))
        self.assertTrue(self.cycle(s))
        self.assertIn("Dinner/Link.cook", self.github.files(), "and not deleted from GitHub either")


class Outage(SyncTestCase):
    def test_local_commits_are_kept_retries_back_off_and_sync_resumes(self):
        s = self.synced_start()
        away = self.tmp / "github-away.git"
        os.rename(self.github.path, away)
        self.web.write(CHICKEN, "made during the outage\n")
        self.assertTrue(self.cycle(s))
        main = s.git.rev(s.main_ref)
        self.assertEqual(s.git.read_blob(s.git.entries(main)[CHICKEN].sha), b"made during the outage\n")

        delays = []
        for _ in range(6):
            delays.append(s.status["backoff_seconds"])
            self.now = s.status["next_network_attempt"]
            self.assertTrue(s.cycle(), "an outage is not a safety stop")
            if self.now - s.status["unreachable_since"] < 3600:
                self.assertEqual(health(self.state / "status.json", self.now), [], "healthy for the first hour")
        self.assertEqual(delays, [60, 120, 240, 480, 900, 900])
        self.assertEqual(s.git.rev(s.main_ref), main, "local commits kept")

        self.now = s.status["unreachable_since"] + 3601
        s.cycle()
        self.assertIn("GitHub has been unreachable for over an hour", health(self.state / "status.json", self.now))
        self.assertEqual(sum("unreachable" in t for t, _ in self.sent), 1)
        self.now = s.status["next_network_attempt"]
        s.cycle()
        self.assertEqual(sum("unreachable" in t for t, _ in self.sent), 1, "one alert per 6 hours")

        os.rename(away, self.github.path)
        self.github.commit({SOUP: "github soup during outage\n"})
        self.now = s.status["next_network_attempt"]
        self.assertTrue(s.cycle())
        self.assertInSync()
        self.assertEqual(self.github.files()[CHICKEN], b"made during the outage\n")
        self.assertEqual(health(self.state / "status.json", self.now), [])
        self.assertIn("problem cleared", self.sent[-1][0])

    def test_a_cycle_waits_for_the_backoff(self):
        s = self.synced_start()
        os.rename(self.github.path, self.tmp / "away.git")
        self.assertTrue(self.cycle(s))
        attempt = s.status["next_network_attempt"]
        with mock.patch.object(Git, "fetch", side_effect=AssertionError("fetched during backoff")):
            self.now = attempt - 1
            self.assertTrue(s.cycle())

    def test_a_deploy_key_without_write_access_alerts_at_once(self):
        s = self.synced_start()
        self.web.write(CHICKEN, "edited on the website\n")
        refusal = classify("ERROR: The key you are authenticating with has been marked as read only.\n"
                           "fatal: Could not read from remote repository.\n")
        with mock.patch.object(Git, "push", side_effect=refusal):
            self.assertTrue(self.cycle(s))
        self.assertEqual(len(self.sent), 1, self.alerts_text())
        self.assertIn("write access", self.sent[0][1])
        self.assertIn("marked as read only", self.sent[0][1])
        self.assertEqual(self.web.read(CHICKEN), b"edited on the website\n", "the website edit is kept")

        self.now = s.status["next_network_attempt"]
        self.assertTrue(s.cycle())
        self.assertInSync()
        self.assertEqual(self.github.files()[CHICKEN], b"edited on the website\n")
        self.assertIn("problem cleared", self.sent[-1][0])


class ChangedMidUpdate(SyncTestCase):
    def test_file_saved_before_its_update_is_left_for_the_next_cycle(self):
        s = self.synced_start()
        theirs = self.github.commit({SOUP: "github soup\n"})
        real = files_module.Folder.replace

        def replace(folder, path, *args, **kwargs):
            if path == SOUP:
                self.web.write(SOUP, "saved on the website just now\n")
            return real(folder, path, *args, **kwargs)

        with mock.patch.object(files_module.Folder, "replace", replace):
            self.assertTrue(self.cycle(s))
        self.assertEqual(self.web.read(SOUP), b"saved on the website just now\n")
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.github.files()[SOUP], b"saved on the website just now\n")
        self.assertEqual(self.github.show(theirs, SOUP), b"github soup\n")
        self.assertEqual(len(self.sent), 1)
        self.assertIn(SOUP, self.sent[0][1])
        self.assertNoLeftovers()

    def test_file_saved_between_check_and_move_is_put_back(self):
        s = self.synced_start()
        self.github.commit({SOUP: "github soup\n"})
        real_rename = os.rename
        done = []

        def rename(src, dst, **kwargs):
            if str(dst).startswith(TEMP_PREFIX) and not done:
                done.append(1)
                self.web.write(SOUP, "web saved during the update\n")
            return real_rename(src, dst, **kwargs)

        with mock.patch.object(files_module.os, "rename", rename):
            self.assertTrue(self.cycle(s))
        self.assertEqual(self.web.read(SOUP), b"web saved during the update\n")
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.github.files()[SOUP], b"web saved during the update\n")
        self.assertNoLeftovers()

    def test_file_saved_twice_during_update_keeps_the_in_between_version(self):
        s = self.synced_start()
        self.github.commit({SOUP: "github soup\n"})
        real_rename, real_link = os.rename, os.link
        step = []

        def rename(src, dst, **kwargs):
            if str(dst).startswith(TEMP_PREFIX) and not step:
                step.append("first save")
                self.web.write(SOUP, "first website save\n")
            return real_rename(src, dst, **kwargs)

        def link(src, dst, **kwargs):
            if str(src).endswith(".old") and step == ["first save"]:
                step.append("second save")
                self.web.write(SOUP, "second website save\n")
            return real_link(src, dst, **kwargs)

        with mock.patch.object(files_module.os, "rename", rename), mock.patch.object(files_module.os, "link", link):
            self.assertTrue(self.cycle(s))
        self.assertEqual(self.web.read(SOUP), b"second website save\n")
        kept = s.git.out("for-each-ref", "--format=%(refname)", "refs/sync/kept/").split()
        self.assertEqual(len(kept), 1)
        self.assertEqual(s.git.run("show", f"{kept[0]}:{SOUP}").stdout, b"first website save\n")
        self.assertIn("kept an extra copy", self.alerts_text())
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertNoLeftovers()

    def test_file_created_on_the_website_while_github_adds_it(self):
        s = self.synced_start()
        new = "Soups/Pea Soup.cook"
        self.github.commit({new: "github peas\n"})
        real_link = os.link

        def link(src, dst, **kwargs):
            if dst == "Pea Soup.cook":
                self.web.write(new, "website peas\n")
            return real_link(src, dst, **kwargs)

        with mock.patch.object(files_module.os, "link", link):
            self.assertTrue(self.cycle(s))
        self.assertEqual(self.web.read(new), b"website peas\n")
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.github.files()[new], b"website peas\n")
        self.assertIn(blob_sha(b"github peas\n"), self.github.blobs_in_history())


class SafetyStops(SyncTestCase):
    def test_missing_folder_stops_and_resumes(self):
        s = self.synced_start()
        head = self.github.head()
        os.rename(self.web.root, self.tmp / "unmounted")
        self.assertFalse(self.cycle(s))
        self.assertIn("recipes-missing", s.status["stops"])
        self.assertTrue(health(self.state / "status.json", self.now))
        self.assertEqual(self.github.head(), head)
        self.assertIn("stopped for safety", self.alerts_text())
        os.rename(self.tmp / "unmounted", self.web.root)
        self.assertTrue(self.cycle(s))
        self.assertEqual(s.status["stops"], {})
        self.assertIn("problem cleared", self.sent[-1][0])

    @unittest.skipIf(os.geteuid() == 0, "root can read anything")
    def test_unreadable_folder_stops_without_deleting(self):
        s = self.synced_start()
        head = self.github.head()
        soups = self.web.root / "Soups"
        os.chmod(soups, 0)
        self.addCleanup(os.chmod, soups, 0o755)
        self.assertFalse(self.cycle(s))
        self.assertIn("recipes-unreadable", s.status["stops"])
        self.assertEqual(self.github.head(), head)
        os.chmod(soups, 0o755)
        self.assertTrue(self.cycle(s))
        self.assertEqual(self.github.head(), head)

    def test_empty_mount_stops_and_the_override_works_once(self):
        s = self.synced_start()
        head = self.github.head()
        os.rename(self.web.root, self.tmp / "real")
        self.web.root.mkdir()  # an empty dataset mounted in its place
        for _ in range(3):
            self.assertFalse(self.cycle(s))
        self.assertIn("recipes-empty", s.status["stops"])
        self.assertEqual(self.github.head(), head)
        self.assertEqual(sum("stopped" in t for t, _ in self.sent), 1, "one alert per problem per 6 hours")
        token = s.status["stops"]["recipes-empty"]["token"]
        allow(self.state, token)
        self.assertTrue(self.cycle(s))
        self.assertEqual(self.github.synced(), {})
        self.assertIn("README.md", self.github.files())
        self.assertFalse((self.state / "allow-once").exists(), "the override is used up")

    def test_overrides_work_with_the_default_quiet_period(self):
        s = self.synced_start(quiet_seconds=60)
        os.rename(self.web.root, self.tmp / "real")
        self.web.root.mkdir()
        self.assertFalse(self.cycle(s, advance=5))
        allow(self.state, s.status["stops"]["recipes-empty"]["token"])
        self.assertTrue(self.cycle(s, advance=5))
        self.assertEqual(self.github.synced(), {})
        self.assertTrue(self.cycle(s, advance=5))

    def test_empty_mount_clears_when_the_files_come_back(self):
        s = self.synced_start()
        os.rename(self.web.root, self.tmp / "real")
        self.web.root.mkdir()
        self.assertFalse(self.cycle(s))
        self.web.root.rmdir()
        os.rename(self.tmp / "real", self.web.root)
        self.assertTrue(self.cycle(s))
        self.assertEqual(s.status["stops"], {})
        self.assertInSync()

    def _many(self, n=20):
        return {f"Dinner/Recipe {i:02}.cook": f"recipe {i}\n" for i in range(n)}

    def test_mass_deletion_on_the_website_stops(self):
        self.seed(self._many())
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        head = self.github.head()
        total = len(self.github.synced())
        for i in range(6):
            self.web.delete(f"Dinner/Recipe {i:02}.cook")
        self.assertGreater(6, 5)
        self.assertGreater(6, 0.2 * total)
        self.assertFalse(self.cycle(s))
        self.assertIn("mass-delete-web", s.status["stops"])
        self.assertEqual(self.github.head(), head)
        self.assertTrue(health(self.state / "status.json", self.now))

        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.allow_once(self.state, "delete-web-000000000000"), 1, "unknown token refused")
        allow(self.state, s.status["stops"]["mass-delete-web"]["token"])
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(len(self.github.synced()), total - 6)

        for i in range(6, 12):  # the override was for that deletion only
            self.web.delete(f"Dinner/Recipe {i:02}.cook")
        self.assertFalse(self.cycle(s))
        self.assertIn("mass-delete-web", s.status["stops"])

    def test_small_or_proportionally_small_deletions_go_ahead(self):
        self.seed(self._many(40))
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        for i in range(5):  # five is not more than five
            self.web.delete(f"Dinner/Recipe {i:02}.cook")
        self.assertTrue(self.cycle(s))
        for i in range(5, 12):  # seven of 40 is under 20 percent
            self.web.delete(f"Dinner/Recipe {i:02}.cook")
        self.assertTrue(self.cycle(s))
        self.assertInSync()

    def test_mass_deletion_from_github_stops(self):
        self.seed(self._many())
        s = self.syncer()
        self.assertTrue(self.cycle(s))
        self.github.commit({f"Dinner/Recipe {i:02}.cook": None for i in range(8)}, "Clean up")
        self.web.write(SOUP, "web edit while stopped\n")
        self.assertFalse(self.cycle(s))
        self.assertIn("mass-delete-github", s.status["stops"])
        for i in range(8):
            self.assertTrue((self.web.root / f"Dinner/Recipe {i:02}.cook").exists())
        allow(self.state, s.status["stops"]["mass-delete-github"]["token"])
        self.assertTrue(self.cycle(s))
        self.assertInSync()
        self.assertEqual(self.github.files()[SOUP], b"web edit while stopped\n")

    def test_symlinks_in_the_folder_are_never_followed_or_committed(self):
        s = self.synced_start()
        secret = self.tmp / "secret.txt"
        secret.write_bytes(b"deploy key stand-in\n")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "Evil.cook").write_bytes(b"outside the folder\n")
        os.symlink(secret, self.web.root / "Dinner/Secret.cook")
        os.symlink(outside, self.web.root / "Linked")
        with self.assertLogs("recipe_sync", "INFO") as logs:
            self.assertTrue(self.cycle(s, times=2))
        remote = self.github.files()
        self.assertNotIn("Dinner/Secret.cook", remote)
        self.assertNotIn("Linked/Evil.cook", remote)
        self.assertFalse(s.git.has_object(blob_sha(b"deploy key stand-in\n")))
        self.assertFalse(s.git.has_object(blob_sha(b"outside the folder\n")))
        self.assertIn("Dinner/Secret.cook: symlink", "\n".join(logs.output))

    def test_folder_replaced_by_a_symlink_is_not_deleted_or_written_through(self):
        s = self.synced_start()
        outside = self.tmp / "outside"
        outside.mkdir()
        shutil.rmtree(self.web.root / "Soups")
        os.symlink(outside, self.web.root / "Soups")
        self.github.commit({"Soups/Pea Soup.cook": "peas\n"})
        self.assertTrue(self.cycle(s, times=2))
        self.assertEqual(list(outside.iterdir()), [], "nothing written outside the folder")
        self.assertIn(SOUP, self.github.files(), "files behind the symlink are not treated as deleted")
        self.assertIn("file not written", self.alerts_text())

    def test_path_escape_from_github_is_refused(self):
        s = self.synced_start()
        blob = self.github.git("hash-object", "-w", "--stdin", input=b"escaped\n").decode().strip()
        inner = self.github.git("hash-object", "-t", "tree", "-w", "--literally", "--stdin",
                                input=b"100644 escape.cook\0" + bytes.fromhex(blob)).decode().strip()
        root = self.github.git("hash-object", "-t", "tree", "-w", "--literally", "--stdin",
                               input=b"40000 ..\0" + bytes.fromhex(inner)).decode().strip()
        commit = self.github.git("commit-tree", root, "-p", self.github.head(), "-m", "evil").decode().strip()
        self.github.git("update-ref", "refs/heads/main", commit)
        self.assertTrue(self.cycle(s))
        self.assertFalse((self.tmp / "escape.cook").exists())
        self.assertIn("integrity", self.alerts_text())

    def test_unsafe_paths_are_refused_by_the_folder(self):
        s = self.synced_start()
        for path in ("../escape.cook", "/etc/x.cook", "Dinner/../../x.cook", ".git/hooks/x.cook",
                     "Dinner/.hidden.cook", "Dinner//x.cook", "Dinner/x\n.cook"):
            result = s.folder.replace(path, None, blob_sha(b"x"), lambda _: b"x", lambda *_: None)
            self.assertEqual(result, "blocked", path)
        self.assertFalse((self.tmp / "escape.cook").exists())

    def test_rewritten_history_stops_and_the_override_readopts_safely(self):
        s = self.synced_start()
        self.web.write("Breakfast/Toast.cook", "toast\n")
        self.assertTrue(self.cycle(s))
        old_head = self.github.head()
        rewritten = self.github.commit({p: d for p, d in SEED.items() if p != BROWNIES}, "Rewritten", parent=None,
                                        force=True)
        self.web.write(CHICKEN, "web edit after the rewrite\n")
        self.assertFalse(self.cycle(s))
        self.assertIn("history-rewritten", s.status["stops"])
        self.assertEqual(self.github.head(), rewritten, "nothing pushed")
        self.assertTrue((self.web.root / BROWNIES).exists(), "nothing deleted")
        self.assertTrue(health(self.state / "status.json", self.now))
        self.assertIn("replaced the branch's history", self.alerts_text())

        allow(self.state, s.status["stops"]["history-rewritten"]["token"])
        self.assertTrue(self.cycle(s))
        self.assertTrue(self.cycle(s))
        self.assertEqual(s.status["stops"], {})
        self.assertInSync()
        remote = self.github.files()
        self.assertEqual(remote[CHICKEN], b"web edit after the rewrite\n")
        self.assertIn("Breakfast/Toast.cook", remote)
        self.assertIn(BROWNIES, remote, "the folder still had it, so it comes back")
        self.assertTrue(self.github.is_ancestor(rewritten))
        backups = s.git.out("for-each-ref", "--format=%(objectname)", "refs/sync/backup/").split()
        self.assertTrue(any(s.git.is_ancestor(old_head, b) for b in backups))

    def test_deleted_branch_on_github_stops(self):
        s = self.synced_start()
        self.github.git("update-ref", "-d", "refs/heads/main")
        self.assertFalse(self.cycle(s))
        self.assertIn("deleted the branch", s.status["stops"]["history-rewritten"]["message"])

    def test_two_copies_cannot_run_at_once(self):
        self.seed()
        self.syncer()
        from recipe_sync.sync import Syncer
        second = Syncer(self.config(), clock=self.clock)
        with self.assertRaises(AlreadyRunning):
            second.start(lock_wait=0.3)


class Hardening(SyncTestCase):
    def test_hooks_never_run_and_no_git_dir_in_the_folder(self):
        self.seed()
        s = self.syncer()
        marker = self.tmp / "hook-ran"
        hooks = self.state / "git" / "hooks"
        hooks.mkdir(exist_ok=True)
        for name in ("pre-push", "reference-transaction", "post-commit", "pre-auto-gc", "post-index-change"):
            hook = hooks / name
            hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
            hook.chmod(0o755)
        self.web.write("Breakfast/Toast.cook", "toast\n")
        self.github.commit({SOUP: "github\n"})
        self.assertTrue(self.cycle(s, times=2))
        self.assertInSync()
        self.assertFalse(marker.exists())
        self.assertFalse((self.web.root / ".git").exists())

    def test_no_file_contents_in_logs_or_alerts(self):
        s = self.synced_start()
        secret = "SECRET-FAMILY-INGREDIENT-91827"
        self.github.commit({CHICKEN: f"github {secret}\n"})
        self.web.write(CHICKEN, f"web {secret}\n")
        with self.assertLogs("recipe_sync", "DEBUG") as logs:
            self.assertTrue(self.cycle(s, times=2))
        self.assertTrue(self.sent)
        self.assertNotIn(secret, "\n".join(logs.output))
        self.assertNotIn(secret, self.alerts_text())
        self.assertNotIn(secret, (self.state / "status.json").read_text())

    def test_stale_git_lock_files_from_a_crash_are_removed(self):
        s = self.synced_start()
        s.close()
        (self.state / "index.lock").write_text("")
        (self.state / "git" / "refs" / "heads" / "main.lock").write_text("")
        self.web.write(SOUP, "after the crash\n")
        s2 = self.syncer()
        self.assertTrue(self.cycle(s2))
        self.assertInSync()

    def test_web_bytes_are_stored_exactly(self):
        s = self.synced_start()
        data = b"line one\r\nline two\r\n\xef\xbb\xbfbom\n"
        self.web.write(SOUP, data)
        self.assertTrue(self.cycle(s))
        self.assertEqual(self.github.files()[SOUP], data)
        self.assertTrue(self.cycle(s))
        self.assertEqual(self.web.read(SOUP), data)

    def test_status_file_records_cycles(self):
        s = self.synced_start()
        data = json.loads((self.state / "status.json").read_text())
        self.assertEqual(data["last_cycle_completed"], self.now)
        self.assertEqual(health(self.state / "status.json", self.now + 299), [])
        self.assertIn("no sync cycle has completed in the last 5 minutes",
                      health(self.state / "status.json", self.now + 301))
        self.assertIsNotNone(s.git.rev(BASE))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    unittest.main()
