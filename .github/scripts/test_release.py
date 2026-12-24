"""Offline checks for tag selection and disposable checkout version preparation."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import release


class TagTests(unittest.TestCase):
    def test_first_release_uses_declared_version(self):
        self.assertEqual(release.next_tag("0.6.0", [], []), "v0.6.0")
        ignored = ["0.9.0", "v2.0.0-rc1", "v02.0.0", "v0.7", "v1.0.0+data"]
        self.assertEqual(release.next_tag("0.6.0", [{"name": "release:minor"}], ignored), "v0.6.0")

    def test_numeric_high_water_mark_and_labels(self):
        tags = ["v0.9.9", "v0.10.1", "v0.10.0"]
        for label, expected in [
            ("docs", "v0.10.2"),
            ("release:patch", "v0.10.2"),
            ("release:minor", "v0.11.0"),
            ("release:major", "v1.0.0"),
        ]:
            with self.subTest(label=label):
                self.assertEqual(release.next_tag("0.6.0", [{"name": label}], tags), expected)
        self.assertEqual(release.next_tag("1.0.0", [], tags), "v1.0.0")

    def test_conflicting_labels_fail_even_without_tags(self):
        with self.assertRaisesRegex(ValueError, "multiple release labels"):
            release.next_tag("0.6.0", [{"name": "release:major"}, {"name": "release:patch"}], [])


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        lock = 'version = 4\n\n[[package]]\nname = "unrelated"\nversion = "0.6.0"\n'
        for name, path in release.CRATES.items():
            entry = f'name = "{name}"\nversion = "0.6.0"\n'
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(
                "[package]\n" + entry + '[dependencies]\nother = "0.6.0"\n'
            )
            lock += "\n[[package]]\n" + entry
        (self.root / release.LOCK).write_text(lock)
        (self.root / release.PLUGIN).parent.mkdir(parents=True)
        (self.root / release.PLUGIN).write_text('{"version": "0.6.0", "other": "0.6.0"}\n')

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, release.__file__, *args],
            cwd=self.root,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout

    def files(self):
        return {p: p.read_text() for p in self.root.rglob("*") if p.is_file()}

    def test_prepare_only_changes_scholar_versions(self):
        self.assertEqual(self.cli("check"), "0.6.0\n")
        original = self.files()
        self.assertEqual(self.cli("prepare", "v0.7.0"), "0.7.0\n")
        self.assertEqual(self.cli("check"), "0.7.0\n")
        for path, text in self.files().items():
            expected = 2 if path.name == "Cargo.lock" else 1
            self.assertEqual(text.count("0.7.0"), expected)
            self.assertEqual(text.count("0.6.0"), 1)
            self.assertEqual(text.replace("0.7.0", "0.6.0"), original[path])
        self.assertEqual(self.cli("prepare", "v0.7.0"), "0.7.0\n")

    def test_invalid_tags_and_downgrades_leave_all_files_unchanged(self):
        original = self.files()
        for tag in ["0.7.0", "v0.5.0", "v1.02.0", "v1.0.0-rc1", "v1.0.0\n", "v1.0.0;exit"]:
            self.cli("prepare", tag, success=False)
        self.assertEqual(self.files(), original)

    def test_version_drift_or_duplicate_lock_entries_fail(self):
        lock = self.root / release.LOCK
        original = lock.read_text()
        lock.write_text(original.replace("0.6.0", "0.5.0"))
        self.cli("check", success=False)
        lock.write_text(original + '\n[[package]]\nname = "fridica-scholar"\nversion = "0.6.0"\n')
        self.cli("prepare", "v0.7.0", success=False)
        self.assertNotIn("0.7.0", lock.read_text())
