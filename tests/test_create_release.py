from contextlib import redirect_stdout
import io
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from scripts import release_common as create_release
from scripts.release_common import ReleaseError, git, latest_version, next_version, release


class ReleaseVersionTests(unittest.TestCase):
    def test_beta_only_increments_patch_without_rollover(self):
        for current, expected in (("4.5.8", "4.5.9"), ("4.5.9", "4.5.10"),
                                  ("4.9.99", "4.9.100"), ("0.10.0", "0.10.1")):
            with self.subTest(current=current):
                self.assertEqual(next_version(current), expected)

    def test_invalid_or_non_digit_components_are_rejected(self):
        for value in ("v4.5.9", "4.5", "4.5.9-dev", "4.-1.0", "4.0.beta"):
            with self.subTest(value=value), self.assertRaises(ReleaseError):
                next_version(value)

    def test_full_increments_minor_and_resets_patch(self):
        self.assertEqual(next_version("0.9.58", channel="full"), "0.10.0")
        self.assertEqual(next_version("0.10.3", channel="full"), "0.11.0")
        self.assertEqual(next_version("4.99.1", channel="full"), "4.100.0")
        with self.assertRaises(ReleaseError):
            next_version("1.0.0", channel="unknown")

    def test_explicit_full_release_can_advance_to_a_new_major_version(self):
        self.assertEqual(next_version("0.14.0", channel="full", version="1.0.0"), "1.0.0")
        self.assertEqual(next_version("1.0.0", channel="full"), "1.1.0")
        self.assertEqual(next_version("1.0.0"), "1.0.1")
        for value in ("0.13.0", "0.14.0", "1.0.1", "01.0.0", "v1.0.0"):
            with self.subTest(version=value), self.assertRaises(ReleaseError):
                next_version("0.14.0", channel="full", version=value)
        with self.assertRaises(ReleaseError):
            next_version("0.14.0", channel="beta", version="1.0.0")

    def test_versions_compared_numerically_across_history_and_remote_tags(self):
        self.assertEqual(latest_version("@0.4.9 notes\n@0.3.0 old", "v0.4.8\nv99.0.0-dev",
                                        "abc refs/tags/v0.5.0\nabc refs/tags/v0.5.0^{}\nabc refs/heads/main"), "0.5.0")
        self.assertEqual(latest_version("@9.9.9\n@10.0.0", "", ""), "10.0.0")

    def test_beta_tags_reserve_versions_locally_and_remotely(self):
        self.assertEqual(latest_version("@0.9.5 old", "v0.9.10-beta", ""), "0.9.10")
        self.assertEqual(latest_version("@0.9.5 old", "v0.9.10-beta",
            "abc refs/tags/v0.9.11-beta\nabc refs/tags/v0.9.11-beta^{}"), "0.9.11")

    def test_no_version_fails_instead_of_guessing(self):
        with self.assertRaises(ReleaseError):
            latest_version("ordinary commit", "nightly", "abc refs/heads/main")


@unittest.skipUnless(shutil.which("git"), "Git integration tests")
class ReleaseGitTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "work"
        self.remote = Path(self.temporary.name) / "remote.git"
        self.root.mkdir()
        git(self.root, "init", "--initial-branch=main")
        git(self.root, "config", "user.name", "Release Test")
        git(self.root, "config", "user.email", "release@example.invalid")
        git(self.root, "config", "commit.gpgsign", "false")
        git(self.root, "config", "core.hooksPath", str(self.root / "empty-hooks"))
        (self.root / "tracked.txt").write_text("original", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "@4.5.9 Previous release")
        git(self.root, "init", "--bare", str(self.remote))
        git(self.root, "remote", "add", "origin", str(self.remote))
        git(self.root, "push", "origin", "HEAD:main")
        self.notes = self.root / create_release.NOTES_FILE
        self.notes.write_text("# Release notes\n\n## Unreleased\n\nNew graphs.\n\n## v4.5.9-beta\n\nOlder change.\n")
        (self.root / "new.txt").write_text("release work", encoding="utf-8")
        self.output = io.StringIO()
        self.redirect = redirect_stdout(self.output)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)

    def test_stages_commits_and_pushes_release_using_existing_workflow_marker(self):
        (self.root / "tracked.txt").unlink()
        with patch("builtins.input", side_effect=AssertionError("Release must not prompt")):
            self.assertEqual(release(self.root, message="Cached runtimes"), "4.5.10")
        self.assertEqual(git(self.root, "log", "-1", "--format=%s"), "@4.5.10 [beta] Cached runtimes")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertEqual(git(self.root, "ls-remote", "origin", "refs/heads/main").split()[0],
                         git(self.root, "rev-parse", "HEAD"))
        self.assertEqual(git(self.root, "tag", "--list"), "")  # CI owns release tag creation.
        self.assertIn("publish v4.5.10-beta", self.output.getvalue())
        history = git(self.root, "show", "HEAD:RELEASE_NOTES.md")
        self.assertEqual(create_release.notes_for_tag(history, "v4.5.10-beta"), "New graphs.")
        self.assertEqual(create_release.notes_for_tag(history, "v4.5.9-beta"), "Older change.")
        with self.assertRaises(ReleaseError):
            create_release.stamp_notes(history, "v4.5.11-beta")

    def test_missing_or_duplicate_notes_stop_before_staging(self):
        for notes in ("## Unreleased\n\n## v4.5.9-beta\n\nOld",
                      "## Unreleased\n\nNew\n\n## Unreleased\n\nDuplicate",
                      "## Unreleased\n\nNew\n\n## v4.5.10-beta\n\nAlready used"):
            self.notes.write_text(notes)
            with self.assertRaises(ReleaseError):
                release(self.root)
            self.assertEqual(git(self.root, "diff", "--cached"), "")
            self.assertEqual(self.notes.read_text(), notes)

    def test_dry_run_does_not_change_head_index_or_remote(self):
        before = git(self.root, "rev-parse", "HEAD")
        contents = self.notes.read_bytes()
        status = git(self.root, "status", "--porcelain")
        self.assertEqual(release(self.root, dry_run=True), "4.5.10")
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), before)
        self.assertEqual(self.notes.read_bytes(), contents)
        self.assertIn("New graphs.", self.output.getvalue())
        self.assertNotIn("Older change.", self.output.getvalue())
        self.assertEqual(git(self.root, "status", "--porcelain"), status)
        self.assertEqual(git(self.root, "diff", "--cached"), "")
        self.assertEqual(git(self.root, "ls-remote", "origin", "refs/heads/main").split()[0], before)

    def test_non_main_branch_is_rejected(self):
        git(self.root, "switch", "-c", "feature")
        with self.assertRaisesRegex(ReleaseError, "Switch to main"):
            release(self.root)

    def test_remote_tag_reserves_version_even_before_fetch(self):
        git(self.root, "tag", "v4.6.0")
        git(self.root, "push", "origin", "v4.6.0")
        git(self.root, "tag", "--delete", "v4.6.0")
        self.assertEqual(release(self.root, dry_run=True), "4.6.1")

    def test_remote_beta_tag_reserves_version_even_before_fetch(self):
        git(self.root, "tag", "v4.5.10-beta")
        git(self.root, "push", "origin", "v4.5.10-beta")
        git(self.root, "tag", "--delete", "v4.5.10-beta")
        self.assertEqual(release(self.root, dry_run=True), "4.5.11")

    def test_push_failure_keeps_local_release_for_manual_retry(self):
        real_git = create_release.git

        def failing_push(root, *args):
            if args[0] == "push":
                raise ReleaseError("simulated push rejection")
            return real_git(root, *args)

        with patch.object(create_release, "git", side_effect=failing_push):
            with self.assertRaisesRegex(ReleaseError, "created locally, but push failed"):
                release(self.root)
        self.assertEqual(git(self.root, "log", "-1", "--format=%s"), "@4.5.10 [beta] Release")
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertNotEqual(git(self.root, "ls-remote", "origin", "refs/heads/main").split()[0],
                            git(self.root, "rev-parse", "HEAD"))

    def test_diverged_remote_is_rejected_before_staging(self):
        git(self.root, "checkout", "--orphan", "other-history")
        git(self.root, "commit", "--allow-empty", "-m", "unrelated root")
        git(self.root, "push", "--force", "origin", "HEAD:main")  # Disposable local test remote only.
        git(self.root, "switch", "main")
        with self.assertRaisesRegex(ReleaseError, "reconcile main first"):
            release(self.root)
        self.assertEqual(git(self.root, "diff", "--cached"), "")

    def test_duplicate_message_marker_is_rejected(self):
        with self.assertRaisesRegex(ReleaseError, "another @version"):
            release(self.root, message="@9.9.9 unrelated marker")

    def test_full_release_uses_minor_bump_and_explicit_channel(self):
        self.assertEqual(release(self.root, channel="full", message="Stable milestone"), "4.6.0")
        self.assertEqual(git(self.root, "log", "-1", "--format=%s"), "@4.6.0 [full] Stable milestone")
        self.assertEqual(create_release.notes_for_tag(self.notes.read_text(), "v4.6.0"), "New graphs.")
