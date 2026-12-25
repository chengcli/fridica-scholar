"""Run the real archive helper against local command doubles, without a database or AWS."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/lightsail/backup.sh"


class LightsailBackupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.log = self.root / "calls"
        (self.root / "python3").symlink_to(sys.executable)
        for command in ("psql", "pg_dump", "pg_restore", "aws"):
            tool = self.root / command
            tool.write_text(
                """#!/bin/sh
set -eu
tool=${0##*/}
echo "$tool $*" >> "$LOG"
case "$tool" in
    psql) test "$PGHOST:$PGPORT:$PGUSER:$PGDATABASE" = /var/run/postgresql:5432:scholar:scholar ;;
    pg_dump) test "$1 $2 $3" = "-w -Fc -f"; echo archive > "$4" ;;
    pg_restore) test "$1" = --list; test "$(cat "$2")" = archive ;;
    aws) test "$1 $2" = "s3 cp"; test "$(cat "$3")" = archive ;;
esac
if [ "$tool" = "$FAIL" ]; then
    if [ "$tool" = aws ]; then echo "$AWS_SECRET_ACCESS_KEY" >&2; fi
    exit 1
fi
"""
            )
            tool.chmod(0o700)

    def backup(self, bucket="private-example", fail=""):
        result = subprocess.run(
            ["/bin/sh", SCRIPT],
            check=False,
            cwd=self.root,
            env={
                "PATH": f"{self.root}:{os.defpath}",
                "TMPDIR": str(self.scratch),
                "LOG": str(self.log),
                "FAIL": fail,
                "SCHOLAR_BACKUP_BUCKET": bucket,
                "AWS_SECRET_ACCESS_KEY": "fake-credential",
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(list(self.scratch.iterdir()), [])
        calls = self.log.read_text() if self.log.exists() else ""
        self.assertNotIn("fake-credential", calls + result.stdout + result.stderr)
        return result, calls

    def test_private_archive_uploaded_under_unique_utc_keys(self):
        first, _ = self.backup()
        second, calls = self.backup()
        for result in (first, second):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertRegex(result.stdout, r"^Uploaded fridica-scholar/\d{8}T\d{6}Z-\w+\.dump\n$")
            key = result.stdout.split()[1]
            self.assertIn(f"s3://private-example/{key} --sse AES256", calls)
        self.assertNotEqual(first.stdout, second.stdout)

    def test_missing_bucket_or_path_fails_before_dump(self):
        for bucket in ("", "s3://bucket", "/tmp/export", "bucket/prefix"):
            with self.subTest(bucket=bucket):
                result, calls = self.backup(bucket=bucket)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, "")

    def test_no_upload_on_database_or_archive_failure(self):
        for tool in ("psql", "pg_dump", "pg_restore"):
            with self.subTest(command=tool):
                result, calls = self.backup(fail=tool)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(tool, calls)
                self.assertNotIn("aws ", calls)

    def test_upload_failure_cleans_up_without_leaking_credentials(self):
        result, calls = self.backup(fail="aws")
        self.assertIn("aws s3 cp", calls)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("upload failed", result.stderr)
