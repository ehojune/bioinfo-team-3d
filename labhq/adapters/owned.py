"""Files labhq itself writes inside a task workspace, never through a link (#165).

The runner and the adapters write these from outside every engine sandbox. A reused workspace (retry, HPC wake-up,
follow-up) was writable to an earlier agent, which could have replaced one of them, or a folder above it, with a
symlink or Windows junction leading out of the workspace. Writing through it would overwrite the target with role
instructions or results. One rule for every such write: the folders on the way must be plain folders, and a link at
the file itself is replaced, never followed.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePath

import errno
import struct
from typing import NamedTuple
from ..util import replace_file


class HeldEntry(NamedTuple):
    name: str
    kind: str | None  # "dir", "file" (regular), "link" (symlink, junction or other reparse point), "other"; None: gone
    ident: tuple[int, int] | None  # (device, inode) as POSIX saw it through the held folder; None on Windows
    size: int | None = None
    mtime_ns: int | None = None


class NotPlainFolder(OSError):
    """The name is a link or not a folder, or no longer the folder that was listed under it."""


# O_NOFOLLOW on a link fails with ELOOP (EMLINK on FreeBSD), O_DIRECTORY on a file with ENOTDIR.
_LINK_ERRNOS = {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", errno.ELOOP)}
_ERROR_DIRECTORY = 267  # Windows: a file where a folder was asked for
_FLAGS = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
          | getattr(os, "O_CLOEXEC", 0))
_FILE_FLAGS = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
               | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0))


def _not_plain(exc: OSError) -> OSError:
    if exc.errno in _LINK_ERRNOS or getattr(exc, "winerror", None) == _ERROR_DIRECTORY:
        return NotPlainFolder(exc.errno, f"a link or not a folder: {exc.strerror}")
    return exc


class HeldDir:
    """One folder held open. `dev` is its device on POSIX, for telling a mount below it apart; None on Windows,
    where a mount point is a reparse point and is never opened as a folder."""

    def __init__(self, handle: int, ident: tuple[int, int], dev: int | None, path: Path | None = None):
        self._handle: int | None = handle
        self.ident, self.dev, self.path = ident, dev, path

    @classmethod
    def hold(cls, path: Path) -> HeldDir:
        """`path` itself, not followed if it is a link. NotPlainFolder when it is a link or not a folder."""
        try:
            handle = _win_open(str(path)) if os.name == "nt" else os.open(path, _FLAGS)
        except OSError as exc:
            raise _not_plain(exc) from None
        return cls._checked(handle, Path(path))

    def child(self, name: str, expect: tuple[int, int] | None = None) -> HeldDir:
        """Subfolder `name`, opened relative to this folder without following a link. NotPlainFolder when it is a
        link or not a folder now, or is not the folder `expect` identifies (it was replaced after the listing)."""
        try:
            handle = (_win_open_child(self._handle, name) if os.name == "nt"
                      else os.open(name, _FLAGS, dir_fd=self._handle))
        except OSError as exc:
            raise _not_plain(exc) from None
        held = self._checked(handle, self.path / name if self.path is not None else None)
        if expect is not None and held.ident != expect:
            held.close()
            raise NotPlainFolder(errno.ESTALE, f"{name} was replaced after it was listed")
        return held

    def same_as(self, path: Path) -> bool:
        """Whether `path`, its last part not followed, names this folder."""
        try:
            other = HeldDir.hold(path)
        except OSError:
            return False
        with other:
            return other.ident == self.ident

    def readlink(self, name: str) -> str:
        """The target text of the link `name` in this held folder (POSIX only; OSError when it is not a link)."""
        if os.name == "nt":
            raise OSError(errno.ENOSYS, "links are not read on Windows")
        return os.readlink(name, dir_fd=self._handle)

    def open_read_file(self, name: str) -> int:
        """Open a regular child file for reading relative to this held folder, without following a link."""
        if os.name == "nt":
            handle = _win_open_child_file(self._handle, name)
            try:
                attributes, _ident = _win_info(handle)
                if (attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or attributes & stat.FILE_ATTRIBUTE_DIRECTORY):
                    raise NotPlainFolder(errno.ENOTDIR, f"{name} is a link or not a regular file")
                fd = msvcrt.open_osfhandle(handle, _FILE_FLAGS)
                handle = None
                return fd
            finally:
                if handle is not None:
                    _close(handle)
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=self._handle)
        except OSError as exc:
            raise _not_plain(exc) from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise NotPlainFolder(errno.ENOTDIR, f"{name} is not a regular file")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def entries(self, limit: int) -> list[HeldEntry]:
        """At most `limit` entries of this folder, in the order the file system lists them."""
        if os.name == "nt":
            return _win_entries(self._handle, limit)
        found: list[HeldEntry] = []
        with os.scandir(self._handle) as iterator:  # a descriptor: the path is never looked up again
            for entry in iterator:
                if len(found) >= limit:
                    break
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    found.append(HeldEntry(entry.name, None, None))
                    continue
                mode = info.st_mode
                kind = ("link" if stat.S_ISLNK(mode) else "dir" if stat.S_ISDIR(mode)
                        else "file" if stat.S_ISREG(mode) else "other")
                found.append(HeldEntry(entry.name, kind, (info.st_dev, info.st_ino), info.st_size, info.st_mtime_ns))
        return found

    def open_file(self, name: str, flags: int, mode: int = 0o666) -> int:
        """Open a direct child without following a link or Windows reparse point."""
        if self._handle is None:
            raise OSError(errno.EBADF, "folder handle is closed")
        if os.name == "nt":
            if self.path is None:
                raise OSError(errno.EBADF, "held folder has no stable path")
            return _win_open_file(str(self.path / name), flags)
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0), mode, dir_fd=self._handle)

    def replace(self, source: str, target: str) -> None:
        if self._handle is None:
            raise OSError(errno.EBADF, "folder handle is closed")
        if os.name == "nt":
            if self.path is None:
                raise OSError(errno.EBADF, "held folder has no stable path")
            # Windows refuses the replace while another handle has the target open without FILE_SHARE_DELETE: a
            # reader on another thread (read_owned), a scanner. It lets go within milliseconds, so wait it out
            # as util.replace_file does elsewhere (#606: the write thread now replaces while the loop reads).
            replace_file(self.path / source, self.path / target)
        else:
            os.replace(source, target, src_dir_fd=self._handle, dst_dir_fd=self._handle)

    def fsync(self) -> None:
        if os.name != "nt" and self._handle is not None:
            os.fsync(self._handle)

    def chmod(self, mode: int) -> None:
        if self._handle is None or os.name == "nt":
            raise OSError(errno.EBADF, "POSIX folder handle required")
        os.fchmod(self._handle, mode)

    def chown(self, uid: int, gid: int) -> None:
        if self._handle is None or os.name == "nt":
            raise OSError(errno.EBADF, "POSIX folder handle required")
        os.fchown(self._handle, uid, gid)

    def unlink(self, name: str) -> None:
        if self._handle is None:
            raise OSError(errno.EBADF, "folder handle is closed")
        if os.name == "nt":
            if self.path is None:
                raise OSError(errno.EBADF, "held folder has no stable path")
            (self.path / name).unlink(missing_ok=True)
        else:
            try:
                os.unlink(name, dir_fd=self._handle)
            except FileNotFoundError:
                pass

    def relink(self, name: str, target: Path) -> None:
        """Point child `name` at folder `target`, replacing only a link left there (#423, PR #429 review).

        A real file or folder under the name raises NotPlainFolder and stays: the entry is first renamed aside, and
        only that renamed entry is removed, and only when it is a link (a file swapped in after a check is never the
        one removed). POSIX works relative to the held descriptor; on Windows the held handle keeps this folder in
        place."""
        if self._handle is None:
            raise OSError(errno.EBADF, "folder handle is closed")
        if os.name == "nt" and self.path is None:
            raise OSError(errno.EBADF, "held folder has no stable path")
        aside = f".{name}.labhq-{os.getpid()}-{id(self):x}"
        try:
            self._rename(name, aside)
        except FileNotFoundError:
            pass
        else:
            if os.name == "nt":
                attributes = os.lstat(self.path / aside).st_file_attributes
                is_link = bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            else:
                is_link = stat.S_ISLNK(os.stat(aside, dir_fd=self._handle, follow_symlinks=False).st_mode)
            if not is_link:
                self._rename(aside, name)
                raise NotPlainFolder(errno.EEXIST, f"{name} is a real file or folder")
            if os.name == "nt":  # rmdir unlinks a junction or folder symlink itself, never its target
                (os.rmdir if attributes & stat.FILE_ATTRIBUTE_DIRECTORY else os.unlink)(self.path / aside)
            else:
                os.unlink(aside, dir_fd=self._handle)
        if os.name == "nt":
            try:
                os.symlink(target, self.path / name, target_is_directory=True)
            except OSError:
                import _winapi  # a junction needs no symlink privilege

                _winapi.CreateJunction(str(target), str(self.path / name))
        else:
            os.symlink(target, name, target_is_directory=True, dir_fd=self._handle)

    def _rename(self, source: str, target: str) -> None:
        if os.name == "nt":
            os.rename(self.path / source, self.path / target)
        else:
            os.rename(source, target, src_dir_fd=self._handle, dst_dir_fd=self._handle)

    @staticmethod
    def _checked(handle: int, path: Path | None = None) -> HeldDir:
        try:
            if os.name == "nt":
                attributes, ident = _win_info(handle)
                if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                    raise NotPlainFolder(errno.ENOTDIR, "a link or not a folder")
                return HeldDir(handle, ident, None, path)
            info = os.fstat(handle)
            if not stat.S_ISDIR(info.st_mode):
                raise NotPlainFolder(errno.ENOTDIR, "not a folder")
            return HeldDir(handle, (info.st_dev, info.st_ino), info.st_dev, path)
        except BaseException:
            _close(handle)
            raise

    def close(self) -> None:
        if self._handle is not None:
            handle, self._handle = self._handle, None
            _close(handle)

    def __enter__(self) -> HeldDir:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _close(handle: int) -> None:
    if os.name == "nt":
        _kernel32.CloseHandle(handle)
    else:
        os.close(handle)


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _ACCESS = 0x0001 | 0x0080 | 0x00100000  # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES | SYNCHRONIZE
    _SHARE = 0x1 | 0x2  # read and write, never delete: the folder stays where it is while it is held
    _INVALID = wintypes.HANDLE(-1).value
    _NO_MORE_FILES = 18
    _FULL_DIRECTORY, _FULL_DIRECTORY_RESTART = 14, 15  # FILE_INFO_BY_HANDLE_CLASS

    class _HandleInfo(ctypes.Structure):  # BY_HANDLE_FILE_INFORMATION
        _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME),
                    ("written", wintypes.FILETIME), ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                    ("size_low", wintypes.DWORD), ("links", wintypes.DWORD), ("index_high", wintypes.DWORD),
                    ("index_low", wintypes.DWORD)]

    class _UnicodeString(ctypes.Structure):
        _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]

    class _ObjectAttributes(ctypes.Structure):
        _fields_ = [("Length", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                    ("ObjectName", ctypes.POINTER(_UnicodeString)), ("Attributes", wintypes.ULONG),
                    ("SecurityDescriptor", ctypes.c_void_p), ("SecurityQualityOfService", ctypes.c_void_p)]

    class _IoStatusBlock(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_HandleInfo)]
    _kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    _kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                       wintypes.DWORD]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _ntdll.NtCreateFile.restype = ctypes.c_long
    _ntdll.NtCreateFile.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
                                    ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IoStatusBlock),
                                    ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
                                    ctypes.c_void_p, wintypes.ULONG]
    _ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG
    _ntdll.RtlNtStatusToDosError.argtypes = [ctypes.c_long]

    def _win_open(path: str) -> int:
        # FILE_FLAG_BACKUP_SEMANTICS opens a folder; FILE_FLAG_OPEN_REPARSE_POINT opens a junction itself.
        handle = _kernel32.CreateFileW(path, _ACCESS, _SHARE, None, 3, 0x02000000 | 0x00200000, None)
        if handle in (None, _INVALID):
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def _win_open_child(parent: int, name: str) -> int:
        """NtCreateFile relative to the parent's handle: Windows' openat."""
        buffer = ctypes.create_unicode_buffer(name)
        size = ctypes.sizeof(buffer) - ctypes.sizeof(ctypes.c_wchar)
        object_name = _UnicodeString(size, size, ctypes.cast(buffer, ctypes.c_void_p))
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(object_name), 0,
                                       None, None)
        handle, status_block = wintypes.HANDLE(), _IoStatusBlock()
        # FILE_OPEN; FILE_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT
        status = _ntdll.NtCreateFile(ctypes.byref(handle), _ACCESS, ctypes.byref(attributes),
                                     ctypes.byref(status_block), None, 0, _SHARE, 1, 0x1 | 0x20 | 0x200000, None, 0)
        if status < 0:
            raise ctypes.WinError(_ntdll.RtlNtStatusToDosError(status))
        return handle.value

    def _win_open_child_file(parent: int, name: str) -> int:
        """NtCreateFile relative to the parent's handle, requiring a non-directory non-link file."""
        buffer = ctypes.create_unicode_buffer(name)
        size = ctypes.sizeof(buffer) - ctypes.sizeof(ctypes.c_wchar)
        object_name = _UnicodeString(size, size, ctypes.cast(buffer, ctypes.c_void_p))
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(object_name), 0,
                                       None, None)
        handle, status_block = wintypes.HANDLE(), _IoStatusBlock()
        # FILE_OPEN; FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT
        status = _ntdll.NtCreateFile(ctypes.byref(handle), _ACCESS, ctypes.byref(attributes),
                                     ctypes.byref(status_block), None, 0, _SHARE, 1, 0x40 | 0x20 | 0x200000,
                                     None, 0)
        if status < 0:
            raise ctypes.WinError(_ntdll.RtlNtStatusToDosError(status))
        return handle.value

    def _win_open_file(path: str, flags: int) -> int:
        access = 0x40000000  # GENERIC_WRITE
        if flags & os.O_APPEND:
            access |= 0x00000004  # FILE_APPEND_DATA
        if flags & os.O_CREAT and flags & os.O_EXCL:
            disposition = 1  # CREATE_NEW
        elif flags & os.O_CREAT and flags & os.O_TRUNC:
            disposition = 2  # CREATE_ALWAYS
        elif flags & os.O_CREAT:
            disposition = 4  # OPEN_ALWAYS
        elif flags & os.O_TRUNC:
            disposition = 5  # TRUNCATE_EXISTING
        else:
            disposition = 3  # OPEN_EXISTING
        handle = _kernel32.CreateFileW(path, access, _SHARE, None, disposition,
                                       0x00200000, None)  # FILE_FLAG_OPEN_REPARSE_POINT
        if handle in (None, _INVALID):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            attributes, _ident = _win_info(handle)
            if attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY):
                raise OSError(errno.ELOOP, "a link or folder occupies the file slot")
            return msvcrt.open_osfhandle(handle, flags | getattr(os, "O_BINARY", 0))
        except BaseException:
            _kernel32.CloseHandle(handle)
            raise

    def _win_info(handle: int) -> tuple[int, tuple[int, int]]:
        info = _HandleInfo()
        if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.attributes, (info.volume, (info.index_high << 32) | info.index_low)

    def _win_entries(handle: int, limit: int) -> list[HeldEntry]:
        found: list[HeldEntry] = []
        buffer = ctypes.create_string_buffer(64 * 1024)
        info_class = _FULL_DIRECTORY_RESTART
        while len(found) < limit:
            if not _kernel32.GetFileInformationByHandleEx(handle, info_class, buffer, ctypes.sizeof(buffer)):
                code = ctypes.get_last_error()
                if code == _NO_MORE_FILES:
                    break
                raise ctypes.WinError(code)
            info_class = _FULL_DIRECTORY
            offset = 0
            while len(found) < limit:  # FILE_FULL_DIR_INFO records, each NextEntryOffset bytes after the last
                step, = struct.unpack_from("<I", buffer, offset)
                last_write, end_of_file = struct.unpack_from("<q8xq", buffer, offset + 24)
                attributes, name_bytes = struct.unpack_from("<II", buffer, offset + 56)
                name = ctypes.wstring_at(ctypes.addressof(buffer) + offset + 68, name_bytes // 2)
                if name not in (".", ".."):
                    kind = ("link" if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            else "dir" if attributes & stat.FILE_ATTRIBUTE_DIRECTORY else "file")
                    mtime_ns = max(0, (last_write - 116444736000000000) * 100)
                    found.append(HeldEntry(name, kind, None, end_of_file, mtime_ns))
                if not step:
                    break
                offset += step
        return found



OWNED_DIRS = ("outputs",)
OWNED_FILES = ("harness_meta.json", "outputs/RESULT.md", "outputs/audit.json",
               "outputs/fix_log.md", "outputs/manifest.json", "outputs/wiki_queries.jsonl")


class OwnedPathError(RuntimeError):
    """A path labhq writes in a workspace is a link or not a folder; nothing was written through it."""


def case_sensitive_directory(path: Path) -> bool:
    """Whether differently cased names identify different entries on this folder's volume (#315)."""
    path = Path(path)
    name = path.name
    alternate = next((name[:i] + char.swapcase() + name[i + 1:]
                      for i, char in enumerate(name) if char.isascii() and char.isalpha()), name)
    if alternate == name:
        return os.path.normcase("A") != os.path.normcase("a")
    try:
        return not os.path.samefile(path, path.with_name(alternate))
    except FileNotFoundError:
        return True
    except OSError:
        return os.path.normcase("A") != os.path.normcase("a")


def is_link(path: Path) -> bool:
    """A symlink or Windows reparse point (including a junction), without following it."""
    info = Path(path).lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def remove_entry(path: Path) -> None:
    """Remove one entry without following a symlink or Windows junction."""
    path = Path(path)
    if not os.path.lexists(path):
        return
    if path.is_symlink():
        path.unlink()  # POSIX directory symlinks need unlink(), not rmdir()
    elif is_link(path):
        path.rmdir()  # Windows junction: rmdir unlinks the reparse point, not its target
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def plain_directory(root: Path, relative: PurePath | str) -> Path | None:
    """`root/relative` as plain folders, creating missing ones. None when a component is a link or not a folder:
    that component is left as it is, so the caller refuses instead of writing through it (#190)."""
    current = Path(root)
    for part in PurePath(relative).parts:
        current /= part
        if not os.path.lexists(current):
            current.mkdir(exist_ok=True)
        if is_link(current) or not current.is_dir():
            return None
    return current


def _parent(root: Path, relative: PurePath) -> Path:
    parent = plain_directory(root, relative.parent)
    if parent is None:
        raise OwnedPathError(f"labhq does not write {relative.as_posix()}: a folder on the way is a link or not "
                             "a folder in the workspace")
    return parent


@contextmanager
def _held_parent(root: Path, relative: PurePath):
    """Hold the checked parent so later file opens cannot be redirected by replacing a folder."""
    _parent(root, relative)
    held = None
    try:
        held = HeldDir.hold(Path(root))
        for part in relative.parent.parts:
            child = held.child(part)
            held.close()
            held = child
    except (OSError, NotPlainFolder) as exc:
        if held is not None:
            held.close()
        raise OwnedPathError(f"labhq does not write {relative.as_posix()}: its parent was replaced or is not plain") from exc
    try:
        yield held
    finally:
        held.close()


def write_owned(root: Path, relative: str, text: str) -> Path:
    return _write_owned_now(root, relative, text)


def write_owned_bytes(root: Path, relative: str, data: bytes) -> Path:
    return _write_owned_bytes_now(root, relative, data)


def _write_owned_now(root: Path, relative: str, text: str, sync: bool = True) -> Path:
    """Replace one labhq file. `sync` False keeps the temporary file and the rename (the file is never half written)
    but skips the fsync: for an alias of a file that is fsynced itself (#1154), so that a power cut can leave the alias
    old or empty and never the only copy of anything."""
    rel = PurePath(relative)
    target = Path(root) / rel
    temporary = f".{rel.name}.labhq-{uuid.uuid4().hex}.tmp"
    try:
        with _held_parent(root, rel) as parent:
            if os.path.lexists(target):
                # Only a folder blocks the rename. A FIFO, socket or other special entry is replaced like a file:
                # the rename never opens it, so a finished run does not hang on it (PR #230 FIFO test).
                if target.is_dir():
                    raise OwnedPathError(f"labhq does not write {rel.as_posix()}: a folder occupies it")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = parent.open_file(temporary, flags, 0o666)
            try:
                with open(fd, "w", encoding="utf-8") as out:
                    fd = -1
                    out.write(text)
                    out.flush()
                    if sync:
                        os.fsync(out.fileno())
                parent.replace(temporary, rel.name)
                if sync:
                    parent.fsync()
            finally:
                if fd >= 0:
                    os.close(fd)
                parent.unlink(temporary)
    except OwnedPathError:
        raise
    except OSError as exc:
        raise OwnedPathError(f"labhq does not write {rel.as_posix()}: {exc}") from exc
    return target


def _write_owned_bytes_now(root: Path, relative: str, data: bytes) -> Path:
    rel = PurePath(relative)
    target = Path(root) / rel
    temporary = f".{rel.name}.labhq-{uuid.uuid4().hex}.tmp"
    try:
        with _held_parent(root, rel) as parent:
            if os.path.lexists(target) and target.is_dir():
                raise OwnedPathError(f"labhq does not write {rel.as_posix()}: a folder occupies it")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = parent.open_file(temporary, flags, 0o666)
            try:
                with open(fd, "wb") as out:
                    fd = -1
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                parent.replace(temporary, rel.name)
                parent.fsync()
            finally:
                if fd >= 0:
                    os.close(fd)
                parent.unlink(temporary)
    except OwnedPathError:
        raise
    except OSError as exc:
        raise OwnedPathError(f"labhq does not write {rel.as_posix()}: {exc}") from exc
    return target


READ_RETRY = os.name == "nt"


def _open_for_read(target: Path, *, attempts: int = 6, delay_s: float = 0.02) -> int:
    """os.open for read. On Windows a file being replaced on the durable writer thread (#606) is refused for a
    moment (a sharing violation, reported as PermissionError); wait it out instead of reading as "missing"."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    for attempt in range(1, attempts + 1):
        try:
            return os.open(target, flags)
        except PermissionError:
            if not READ_RETRY or attempt == attempts:
                raise
            time.sleep(delay_s)
    raise AssertionError("unreachable")


def read_owned(root: Path, relative: str) -> str | None:
    """Text of one labhq file in a workspace; None when it is missing, a link or not a file, or a folder on the way
    is a link. An agent can swap manifest.json for a link to a file it may not read; reading it back into labhq's own
    records would copy that file into the workspace (#165)."""
    rel = PurePath(relative)
    current = Path(root)
    try:
        for part in rel.parent.parts:
            current /= part
            if is_link(current) or not current.is_dir():
                return None
        target = current / rel.name
        if is_link(target) or not target.is_file():
            return None
        fd = _open_for_read(target)
    except OSError:  # missing, or swapped for a link after the check (O_NOFOLLOW)
        return None
    with open(fd, encoding="utf-8") as source:
        return source.read()


def append_owned(root: Path, relative: str, text: str) -> None:
    """Append to one labhq log in a workspace. A link at the file is removed first; the append never follows one."""
    rel = PurePath(relative)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_BINARY", 0))  # Python's text layer translates newlines; the CRT must not as well
    try:
        with _held_parent(root, rel) as parent:
            target = Path(root) / rel
            if os.path.lexists(target) and is_link(target):
                remove_entry(target)
            with open(parent.open_file(rel.name, flags, 0o666), "a", encoding="utf-8") as out:
                if os.fstat(out.fileno()).st_nlink != 1:
                    raise OwnedPathError("Refusing to append to a hard link")
                out.write(text)
    except OwnedPathError:
        raise
    except OSError as exc:
        raise OwnedPathError(f"labhq does not append {rel.as_posix()}: {exc}") from exc


def chmod_owned(root: Path, relative: str, mode: int, gid: int | None = None) -> None:
    """Change one regular owned file through its held parent, never through a replacement link."""
    rel = PurePath(relative)
    try:
        with _held_parent(root, rel) as parent:
            fd = parent.open_file(rel.name, os.O_WRONLY | getattr(os, "O_BINARY", 0))
            try:
                if gid is not None and os.name != "nt":
                    os.fchown(fd, -1, gid)
                os.fchmod(fd, mode)
            finally:
                os.close(fd)
    except OwnedPathError:
        raise
    except OSError as exc:
        raise OwnedPathError(f"labhq does not change {rel.as_posix()}: {exc}") from exc


def owned_link_error(workdir: Path) -> str | None:
    """Why labhq must not write in this reused workspace: one of its own paths is a link or the wrong type.

    Only names relative to the workspace are returned; the message reaches reports.
    """
    workdir = Path(workdir)
    for folder in OWNED_DIRS:
        current = workdir
        for part in PurePath(folder).parts:
            current /= part
            if not os.path.lexists(current):
                break
            name = current.relative_to(workdir).as_posix()
            if is_link(current):
                return f"labhq가 쓰는 경로가 링크임: {name}"
            if not current.is_dir():
                return f"labhq가 쓰는 폴더 자리에 다른 것이 있음: {name}"
    for pattern in OWNED_FILES:
        folder, _, name_glob = pattern.rpartition("/")
        directory = workdir / folder if folder else workdir
        if not directory.is_dir() or is_link(directory):
            continue
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return f"labhq가 쓰는 폴더를 읽을 수 없음: {folder or '.'}"
        for entry in entries:
            candidate, pattern = ((entry.name, name_glob) if case_sensitive_directory(directory)
                                  else (entry.name.casefold(), name_glob.casefold()))
            if fnmatch.fnmatchcase(candidate, pattern) and is_link(Path(entry.path)):
                return f"labhq가 쓰는 경로가 링크임: {Path(entry.path).relative_to(workdir).as_posix()}"
    return None
