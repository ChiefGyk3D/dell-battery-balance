"""Tests for dbb.io hardened file readers, atomic writers, and sanitization."""

import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))

from dbb import io as dbb_io


class RegularFileReader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_regular_file_within_cap(self):
        p = self.dir / "ok.txt"
        p.write_bytes(b"hello")
        self.assertEqual(dbb_io.read_regular_file(p, 10), b"hello")

    def test_rejects_oversized_file(self):
        p = self.dir / "big.txt"
        p.write_bytes(b"x" * 20)
        with self.assertRaises(dbb_io.FileTooLargeError):
            dbb_io.read_regular_file(p, 10)

    def test_rejects_symlink(self):
        target = self.dir / "target.txt"
        target.write_bytes(b"secret")
        link = self.dir / "link.txt"
        link.symlink_to(target)
        with self.assertRaises(OSError):
            dbb_io.read_regular_file(link, 100)

    def test_rejects_fifo_without_blocking(self):
        fifo = self.dir / "pipe"
        os.mkfifo(fifo)
        with self.assertRaises(dbb_io.UnsafeFileError):
            dbb_io.read_regular_file(fifo, 100)

    def test_rejects_directory(self):
        with self.assertRaises(dbb_io.UnsafeFileError):
            dbb_io.read_regular_file(self.dir, 100)

    def test_rejects_group_or_world_readable_when_required(self):
        p = self.dir / "pw"
        p.write_bytes(b"secret\n")
        for mode in (0o640, 0o644, 0o604):
            os.chmod(p, mode)
            with (
                self.subTest(mode=oct(mode)),
                self.assertRaises(dbb_io.InsecurePermissionsError),
            ):
                dbb_io.read_regular_file(p, 100, reject_group_other=True)
        os.chmod(p, 0o600)
        self.assertEqual(
            dbb_io.read_regular_file(p, 100, reject_group_other=True), b"secret\n"
        )

    def test_max_age_returns_none_when_stale(self):
        p = self.dir / "cycles"
        p.write_bytes(b"BAT0 1\n")
        os.utime(p, (1000, 1000))
        self.assertIsNone(dbb_io.read_regular_file(p, 100, max_age_s=60, now=2000))
        self.assertEqual(
            dbb_io.read_regular_file(p, 100, max_age_s=60, now=1030), b"BAT0 1\n"
        )


class BoundedStreamAndAtomicWrite(unittest.TestCase):
    def test_bounded_stream_text_and_binary(self):
        self.assertEqual(dbb_io.read_bounded_stream(io.StringIO("abc"), 5), b"abc")
        self.assertEqual(dbb_io.read_bounded_stream(io.BytesIO(b"abc"), 5), b"abc")
        with self.assertRaises(dbb_io.FileTooLargeError):
            dbb_io.read_bounded_stream(io.StringIO("abcdef"), 5)
        with self.assertRaises(dbb_io.FileTooLargeError):
            dbb_io.read_bounded_stream(io.BytesIO(b"abcdef"), 5)

    def test_atomic_write_sets_mode_and_leaves_no_temp_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "out.txt"
            dbb_io.atomic_write_text(p, "data\n", 0o644)
            self.assertEqual(p.read_text(), "data\n")
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
            self.assertEqual(os.listdir(d), ["out.txt"])

    def test_sanitize_control_strips_controls_and_collapses_whitespace(self):
        raw = "ok\r\nline\t2\x00\x1b[31m\x7f\x85end"
        self.assertEqual(dbb_io.sanitize_control(raw), "ok  line 2[31mend")

    def test_inherit_dir_owner_if_root(self):
        from types import SimpleNamespace
        from unittest import mock

        # Non-root is a no-op.
        with (
            mock.patch.object(dbb_io.os, "geteuid", return_value=1000),
            mock.patch.object(dbb_io.os, "fchown") as fchown,
        ):
            dbb_io.inherit_dir_owner_if_root(99, "/tmp")
        fchown.assert_not_called()

        # Root + non-root dir owner -> fchown to dir uid:gid.
        with (
            mock.patch.object(dbb_io.os, "geteuid", return_value=0),
            mock.patch.object(
                dbb_io.os, "stat", return_value=SimpleNamespace(st_uid=990, st_gid=990)
            ),
            mock.patch.object(dbb_io.os, "fchown") as fchown,
        ):
            dbb_io.inherit_dir_owner_if_root(99, "/var/lib/dell-battery-balance")
        fchown.assert_called_once_with(99, 990, 990)

        # Root + root:service_group dir -> fchown to service user uid:gid.
        with (
            mock.patch.object(dbb_io.os, "geteuid", return_value=0),
            mock.patch.object(
                dbb_io.os, "stat", return_value=SimpleNamespace(st_uid=0, st_gid=995)
            ),
            mock.patch.object(
                dbb_io.pwd,
                "getpwnam",
                return_value=SimpleNamespace(pw_uid=995, pw_gid=995),
            ),
            mock.patch.object(dbb_io.os, "fchown") as fchown,
        ):
            dbb_io.inherit_dir_owner_if_root(99, "/etc/dell-battery-balance")
        fchown.assert_called_once_with(99, 995, 995)

        # Root + unrelated group -> does not chown.
        with (
            mock.patch.object(dbb_io.os, "geteuid", return_value=0),
            mock.patch.object(
                dbb_io.os, "stat", return_value=SimpleNamespace(st_uid=0, st_gid=123)
            ),
            mock.patch.object(
                dbb_io.pwd,
                "getpwnam",
                return_value=SimpleNamespace(pw_uid=995, pw_gid=995),
            ),
            mock.patch.object(dbb_io.os, "fchown") as fchown,
        ):
            dbb_io.inherit_dir_owner_if_root(99, "/tmp")
        fchown.assert_not_called()


if __name__ == "__main__":
    unittest.main()
