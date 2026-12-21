#
# dell-battery-balance - wear tracking and charge-ceiling balancing for the
# two battery packs in a Dell Latitude Rugged.
#
# Copyright (C) 2026 ChiefGyk3D
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. See the LICENSE file for the full text.
#
"""Hardened file I/O, atomic writers, and output sanitization helpers."""

import os
import pwd
import stat
import tempfile
import time
from pathlib import Path

SERVICE_USER = "dell-battery-balance"
MAX_CONFIG_BYTES = 1_048_576
MAX_STATE_BYTES = 16 * 1024 * 1024
MAX_PASSWORD_BYTES = 4096
MAX_DDV_BYTES = 4096


class UnsafeFileError(OSError):
    """Raised when a target path fails regular-file, size, or mode checks."""


class FileTooLargeError(UnsafeFileError):
    """Raised when an input exceeds its configured byte limit."""


class InsecurePermissionsError(UnsafeFileError):
    """Raised when a secret file is group- or world-accessible."""


def read_regular_file(
    path,
    max_bytes,
    *,
    reject_group_other=False,
    max_age_s=None,
    now=None,
):
    """Open a regular file without following a final symlink or blocking on a
    FIFO, verify its metadata on the opened descriptor, and read at most
    `max_bytes` bytes. Returns None when `max_age_s` is set and the file is
    stale."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(os.fspath(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFileError(f"{path}: not a regular file")
        if reject_group_other and (st.st_mode & 0o077):
            raise InsecurePermissionsError(
                f"{path}: permissions too open (must not be group or world accessible)"
            )
        if max_age_s is not None:
            ref_now = time.time() if now is None else now
            if ref_now - st.st_mtime > max_age_s:
                return None
        if st.st_size > max_bytes:
            raise FileTooLargeError(f"{path}: exceeds {max_bytes} bytes")
        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise FileTooLargeError(f"{path}: exceeds {max_bytes} bytes")
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_bounded_stream(stream, max_bytes, *, name="<stdin>"):
    """Read at most `max_bytes` bytes from a binary or text stream."""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = buf.read(min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise FileTooLargeError(f"{name}: exceeds {max_bytes} bytes")
        return b"".join(chunks)

    chunks = []
    total = 0
    limit = max_bytes + 1
    while total < limit:
        chunk = stream.read(min(65536, limit - total))
        if not chunk:
            break
        raw = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
        chunks.append(raw)
        total += len(raw)
    if total > max_bytes:
        raise FileTooLargeError(f"{name}: exceeds {max_bytes} bytes")
    return b"".join(chunks)


def _fsync_dir(directory):
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dfd = os.open(os.fspath(directory), flags)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def inherit_dir_owner_if_root(fd, parent_dir, *, service_user=SERVICE_USER):
    """When running as root (for example a stray `sudo` run), align ownership
    of an open file descriptor with the service account ONLY when `parent_dir`
    (opened without following symlinks on the same filesystem as `fd`) is owned
    by `service_user` or by `root:<service_group>`."""
    if os.geteuid() != 0:
        return
    try:
        pw = pwd.getpwnam(service_user)
    except KeyError:
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(os.fspath(parent_dir), flags)
    except OSError:
        return
    try:
        dir_st = os.fstat(dir_fd)
    except OSError:
        return
    finally:
        os.close(dir_fd)
    try:
        fd_st = os.fstat(fd)
    except OSError:
        return
    if dir_st.st_dev != fd_st.st_dev:
        return
    is_service_dir = dir_st.st_uid == pw.pw_uid or (
        dir_st.st_uid == 0 and dir_st.st_gid == pw.pw_gid
    )
    if not is_service_dir:
        return
    try:
        os.fchown(fd, pw.pw_uid, pw.pw_gid)
    except OSError:
        pass


def atomic_write_bytes(path, data, mode, *, dir_mode=None, fsync_dir=True):
    """Write `data` to a private temp file in `path.parent`, set `mode` on
    the descriptor before rename, fsync file and directory, and replace
    `path` atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(data)
            fh.flush()
            inherit_dir_owner_if_root(fh.fileno(), path.parent)
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        if fsync_dir:
            _fsync_dir(path.parent)
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    if dir_mode is not None:
        try:
            os.chmod(path.parent, dir_mode)
        except OSError:
            pass


def atomic_write_text(path, text, mode, *, dir_mode=None, fsync_dir=True):
    atomic_write_bytes(
        path,
        text.encode("utf-8"),
        mode,
        dir_mode=dir_mode,
        fsync_dir=fsync_dir,
    )


def sanitize_control(text):
    """Strip ASCII C0/DEL and C1 control characters; collapse CR/LF/TAB to space."""
    out = []
    for ch in str(text):
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            out.append(" ")
        elif code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            continue
        else:
            out.append(ch)
    return "".join(out)
