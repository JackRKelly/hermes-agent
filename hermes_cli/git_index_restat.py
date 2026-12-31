"""Give a cloned worktree its own index stat data without hashing any file.

``kanban_worktree_clone`` fills a new worktree by APFS-cloning a clean reference tree. Git's index
remembers each file's ctime, mtime, device, inode, owner and size, and only trusts a file whose
fresh ``lstat`` matches. A copy of the reference's index therefore describes the reference's inodes,
not the clone's, and ``git reset --hard`` would rewrite every file to be safe. ``git reset --mixed``
fixes that by hashing all of them (about 20 s for 19k files).

The blob ids in the reference's index are already right: the reference is proven clean and a clone
has the same bytes. So this module copies that index and overwrites only the stat fields with what
``lstat`` says about the clone, which is what Git itself would store after hashing. Nothing is read
or hashed.

Only the plain version 2 layout is understood. Anything else raises :class:`IndexUnsupported`, and
the caller runs ``git reset --mixed`` instead (slower, still correct). The refusals are on purpose:

- another index version (version 3 and 4 add per-entry flags or compress names);
- a checksum that does not match (a truncated file, ``index.skipHash`` which writes zeros, or a
  SHA-256 repository whose checksum and ids are 32 bytes wide);
- an entry that is not plain: assume-valid, extended (intent-to-add, skip-worktree) or in a merge
  stage, because those change how Git treats the file, so they must not be carried over blindly;
- an extension whose name starts with a lowercase letter, which Git says a reader must understand
  (``link`` = split index, ``sdir`` = sparse index).

Uppercase extensions are optional caches. Only ``TREE`` (the cache tree) is kept, because it stays
valid and speeds up the following reset; the rest (``UNTR``, ``FSMN``, ``REUC``, ...) is dropped.
"""

from __future__ import annotations

import hashlib
import os
import struct
from pathlib import Path

_HEADER = struct.Struct(">4sII")  # signature, version, entry count
_EXT_HEADER = struct.Struct(">4sI")  # extension name, payload size
_STAT_OFFSET = 0  # ctime s/ns, mtime s/ns, dev, ino: six 32-bit words
_OWNER_OFFSET = 28  # uid, gid, size: three 32-bit words (mode at 24 is canonical, so it stays)
_FLAGS_OFFSET = 60  # after the 20-byte object id
_NAME_OFFSET = 62
_HASH_LEN = 20
_NOT_PLAIN = 0xF000  # flag bits: assume-valid (0x8000), extended (0x4000), merge stage (0x3000)
_KEEP_EXTENSIONS = frozenset({b"TREE"})


class IndexUnsupported(Exception):
    """The index is not one this module can restat safely; the caller must use ``reset --mixed``."""


def restat(data: bytes, tree: Path) -> bytes:
    """The version 2 index *data* with every entry's stat fields read from the files under *tree*.

    Raises :class:`IndexUnsupported` for any form listed in the module docstring, for a file that
    is missing from *tree*, and for an index that is cut short or inconsistent: never another
    exception type, so a damaged index ends in the slow path instead of a failed clone.
    """
    try:
        return _restat(data, tree)
    except (struct.error, ValueError, IndexError, OSError) as exc:
        raise IndexUnsupported(f"index could not be read: {exc}") from exc


def restat_file(src_index: Path, dst_index: Path, tree: Path) -> None:
    """Write the restatted copy of *src_index* to *dst_index* in one rename (never half-written)."""
    try:
        data = src_index.read_bytes()
    except OSError as exc:
        raise IndexUnsupported(f"index could not be read: {exc}") from exc
    out = restat(data, tree)
    tmp = dst_index.with_name(f"{dst_index.name}.restat.{os.getpid()}")
    try:
        tmp.write_bytes(out)
        os.replace(tmp, dst_index)
    finally:
        tmp.unlink(missing_ok=True)


def _restat(data: bytes, tree: Path) -> bytes:
    if len(data) < _HEADER.size + _HASH_LEN:
        raise IndexUnsupported("index is truncated")
    sig, version, count = _HEADER.unpack_from(data)
    if sig != b"DIRC" or version != 2:
        raise IndexUnsupported(f"index version {version}")
    stop = len(data) - _HASH_LEN
    # An all-zero checksum is what ``index.skipHash`` writes; it proves nothing, so it is refused.
    if hashlib.sha1(data[:stop]).digest() != data[stop:]:
        raise IndexUnsupported("index checksum does not match")
    out, pos, root = bytearray(data), _HEADER.size, os.fsencode(tree) + b"/"
    for _ in range(count):
        if pos + _NAME_OFFSET > stop:
            raise IndexUnsupported("index is truncated")
        if struct.unpack_from(">H", data, pos + _FLAGS_OFFSET)[0] & _NOT_PLAIN:
            raise IndexUnsupported("entry is not a plain one")
        end = data.index(b"\0", pos + _NAME_OFFSET, stop)
        st = os.lstat(root + data[pos + _NAME_OFFSET:end])
        c_s, c_ns = divmod(st.st_ctime_ns, 10**9)
        m_s, m_ns = divmod(st.st_mtime_ns, 10**9)
        # Git keeps the low 32 bits of each of these.
        struct.pack_into(">6I", out, pos + _STAT_OFFSET, c_s & 0xFFFFFFFF, c_ns, m_s & 0xFFFFFFFF, m_ns,
                         st.st_dev & 0xFFFFFFFF, st.st_ino & 0xFFFFFFFF)
        struct.pack_into(">3I", out, pos + _OWNER_OFFSET, st.st_uid & 0xFFFFFFFF, st.st_gid & 0xFFFFFFFF,
                         st.st_size & 0xFFFFFFFF)
        pos += (end - pos + 8) & ~7  # NUL-padded to a multiple of 8 bytes, at least one NUL
    if pos > stop:
        raise IndexUnsupported("index is truncated")
    body = bytes(out[:pos]) + _kept_extensions(data, pos, stop)
    return body + hashlib.sha1(body).digest()


def _kept_extensions(data: bytes, pos: int, stop: int) -> bytes:
    """The ``TREE`` extension of *data* between *pos* and *stop*; refuses a lowercase-named one."""
    kept = b""
    while pos < stop:
        kind, size = _EXT_HEADER.unpack_from(data, pos)
        nxt = pos + _EXT_HEADER.size + size
        if nxt > stop:
            raise IndexUnsupported("extension is truncated")
        if not b"A"[0] <= kind[0] <= b"Z"[0]:
            raise IndexUnsupported(f"index extension {kind!r}")  # one a reader must understand
        if kind in _KEEP_EXTENSIONS:
            kept += data[pos:nxt]
        pos = nxt
    return kept
