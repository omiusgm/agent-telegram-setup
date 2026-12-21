"""Small host primitives for a private Telegram installation. No global OS monkeypatching."""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path
import stat
import time

WINDOWS = os.name == "nt"
NONBLOCK = getattr(os, "O_NONBLOCK", 0)


if WINDOWS:
    import msvcrt
    import pywintypes
    import ntsecuritycon
    import win32api
    import win32con
    import win32file
    import win32security

    class _FileLocks:
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        @classmethod
        def flock(cls, file, operation):
            """Lock byte zero. _locking permits a region beyond EOF, including an empty lock file."""
            fd = file if isinstance(file, int) else file.fileno()
            previous = os.lseek(fd, 0, os.SEEK_CUR)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if operation == cls.LOCK_UN:
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    return
                if operation not in (cls.LOCK_EX, cls.LOCK_EX | cls.LOCK_NB):
                    raise ValueError("unsupported lock mode")
                deadline = time.monotonic() + 60
                while True:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        return
                    except OSError as error:
                        if error.errno not in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                            raise
                        if operation & cls.LOCK_NB or time.monotonic() >= deadline:
                            raise BlockingIOError(errno.EAGAIN, "lock already held") from None
                        time.sleep(0.05)
            finally:
                os.lseek(fd, previous, os.SEEK_SET)

    fcntl = _FileLocks

    @contextlib.contextmanager
    def managed(handle):
        try:
            yield handle
        finally:
            handle.Close()

    def user_sid():
        with managed(
            win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        ) as token:
            return win32security.GetTokenInformation(token, win32security.TokenUser)[0]

    def user_acl(*, directory=False):
        acl = win32security.ACL()
        flags = 3 if directory else 0  # OBJECT_INHERIT_ACE and CONTAINER_INHERIT_ACE
        for sid in (user_sid(), win32security.ConvertStringSidToSid("S-1-5-18")):
            acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, flags, ntsecuritycon.FILE_ALL_ACCESS, sid)
        return acl

    def attributes(*, directory=False):
        """Use the account SID even if the process default owner is Administrators."""
        sid = win32security.ConvertSidToStringSid(user_sid())
        flags = "OICI" if directory else ""
        # An explicit owner and a protected, inheritable DACL for the user and SYSTEM.
        sddl = f"O:{sid}D:P(A;{flags};FA;;;{sid})(A;{flags};FA;;;SY)"
        attrs = pywintypes.SECURITY_ATTRIBUTES()
        attrs.bInheritHandle = False
        attrs.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            sddl, win32security.SDDL_REVISION_1
        )
        return attrs

    def verify_acl(handle):
        sd = win32security.GetSecurityInfo(
            handle,
            win32security.SE_FILE_OBJECT,
            win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
        )
        current = win32security.ConvertSidToStringSid(user_sid())
        owner = win32security.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner())
        acl = sd.GetSecurityDescriptorDacl()
        if owner != current or acl is None:
            raise PermissionError("private Windows folder must belong to this user")
        has_user = False
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            kind, flags = ace[0]
            if kind != win32security.ACCESS_ALLOWED_ACE_TYPE:
                raise PermissionError("unexpected private Windows access rule")
            sid = win32security.ConvertSidToStringSid(ace[2])
            if sid not in (current, "S-1-5-18"):
                raise PermissionError("private Windows data is shared")
            if sid == current and not flags & 8:
                has_user = True
        if not has_user:
            raise PermissionError("private Windows owner cannot access data")

    def handle_for(path, directory, *, write_acl=False):
        rights = win32con.READ_CONTROL | ntsecuritycon.FILE_READ_ATTRIBUTES
        if write_acl:
            rights |= win32con.WRITE_DAC
        return win32file.CreateFile(
            str(path),
            rights,
            7,
            None,
            win32con.OPEN_EXISTING,
            0x00200000 | (win32con.FILE_FLAG_BACKUP_SEMANTICS if directory else 0),
            None,
        )

    def ensure_local(path):
        path = Path(path).absolute()
        if not path.drive or len(path.drive) != 2 or path.drive[1] != ":":
            raise PermissionError("Use a local Windows directory")
        for part in (path,) + tuple(path.parents):
            try:
                if part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise PermissionError("reparse points are not allowed in the private folder")
            except FileNotFoundError:
                continue
        # TEMP can be a DOS 8.3 path (for example a shortened user directory).
        # Expand existing path components before the vendor validates filenames.
        return path.resolve(strict=False) if "~" in str(path) else path

    def ensure_private_root(path):
        """Create the account root with a protected ACL. Refuse foreign or redirected paths."""
        path = ensure_local(path)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                win32file.CreateDirectory(str(path), attributes(directory=True))
            except pywintypes.error as exc:
                if exc.winerror != 183:
                    raise
        if not path.is_dir():
            raise PermissionError("expected a directory")
        with managed(handle_for(path, True, write_acl=True)) as handle:
            sd = win32security.GetSecurityInfo(
                handle, win32security.SE_FILE_OBJECT, win32security.OWNER_SECURITY_INFORMATION
            )
            if sd.GetSecurityDescriptorOwner() != user_sid():
                raise PermissionError("unexpected Windows owner")
            try:
                verify_acl(handle)
            except PermissionError:
                # Only the dedicated installation directory, never a profile root or user folder.
                if path.name.lower() not in {".local", "private", "telegrammcp"} and any(path.iterdir()):
                    raise
                win32security.SetSecurityInfo(
                    handle,
                    win32security.SE_FILE_OBJECT,
                    win32security.DACL_SECURITY_INFORMATION | 0x80000000,
                    None,
                    None,
                    user_acl(directory=True),
                    None,
                )
                verify_acl(handle)
        return path
else:
    import fcntl as fcntl


def private_path(path, *, directory=False, exact=False, single=True):
    path = Path(path)
    info = path.lstat()
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise PermissionError("private path has wrong type")
    if not directory and single and info.st_nlink != 1:
        raise PermissionError("private file has multiple links")
    if WINDOWS:
        ensure_local(path)
        with managed(handle_for(path, directory)) as handle:
            verify_acl(handle)
    else:
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("unsafe private permissions")
        if exact and stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600):
            raise PermissionError("private mode mismatch")
    return info


def private_fd(fd, *, maximum=None, exact=False, links=1):
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != links
        or (maximum is not None and info.st_size > maximum)
    ):
        raise PermissionError("invalid private file")
    if WINDOWS:
        handle = msvcrt.get_osfhandle(fd)
        attrs = win32file.GetFileInformationByHandle(handle)[0]
        if attrs & (win32con.FILE_ATTRIBUTE_DIRECTORY | win32con.FILE_ATTRIBUTE_REPARSE_POINT):
            raise PermissionError("redirected private file")
        verify_acl(handle)
    elif (
        info.st_uid != os.getuid() or info.st_mode & 0o077 or (exact and stat.S_IMODE(info.st_mode) != 0o600)
    ):
        raise PermissionError("unsafe private file permissions")
    return info


def secure_open(path, flags, mode=0o600, *, links=1):
    if not WINDOWS:
        return os.open(path, flags | os.O_NOFOLLOW, mode)
    path = ensure_local(path)
    private_path(path.parent, directory=True)
    rights = win32con.GENERIC_READ
    if flags & os.O_RDWR:
        rights |= win32con.GENERIC_WRITE
    elif flags & os.O_WRONLY:
        rights = win32con.GENERIC_WRITE
    disposition = win32con.OPEN_EXISTING
    if flags & os.O_CREAT:
        disposition = win32con.CREATE_NEW if flags & os.O_EXCL else win32con.OPEN_ALWAYS
    try:
        h = win32file.CreateFile(
            str(path),
            rights | win32con.READ_CONTROL | ntsecuritycon.FILE_READ_ATTRIBUTES,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
            attributes(),
            disposition,
            0x00200000,
            None,
        )
    except pywintypes.error as exc:
        if exc.winerror in (2, 3):
            raise FileNotFoundError(errno.ENOENT, "private file missing") from None
        if exc.winerror in (80, 183):
            raise FileExistsError(errno.EEXIST, "private file already exists") from None
        raise PermissionError("cannot open private file") from None
    value = h.Detach()
    try:
        fd = msvcrt.open_osfhandle(
            value, (flags & (os.O_APPEND | os.O_RDWR | os.O_WRONLY)) | os.O_BINARY | os.O_NOINHERIT
        )
    except BaseException:
        win32api.CloseHandle(value)
        raise
    try:
        private_fd(fd, links=links)
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
        return fd
    except BaseException:
        os.close(fd)
        raise


def sync_directory(folder):
    # Windows flushes the actual file with _commit. Python cannot open a directory fd there.
    if not WINDOWS:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def interpreter(root):
    if WINDOWS:
        import sys

        return Path(sys.executable)
    return Path(root) / ".venv/bin/python"


def make_directory(path, *, parents=True, exist_ok=True):
    path = Path(path)
    if not WINDOWS:
        path.mkdir(mode=0o700, parents=parents, exist_ok=exist_ok)
        return path
    path = ensure_local(path)
    if parents and not path.parent.exists():
        make_directory(path.parent)
    try:
        win32file.CreateDirectory(str(path), attributes(directory=True))
    except pywintypes.error as exc:
        if exc.winerror != 183 or not exist_ok:
            if exc.winerror == 183:
                raise FileExistsError(errno.EEXIST, "already exists") from None
            raise
    private_path(path, directory=True)
    return path.resolve(strict=True)


def temporary_file(*, prefix, dir):
    if WINDOWS:
        import secrets

        path = Path(dir) / (prefix + secrets.token_hex(16))
        return secure_open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL), str(path)
    import tempfile

    return tempfile.mkstemp(prefix=prefix, dir=dir)


def valid_directory(path, *, exact=False):
    try:
        private_path(path, directory=True, exact=exact)
        return True
    except (PermissionError, FileNotFoundError):
        return False


def valid_descriptor(fd, *, exact=False):
    try:
        private_fd(fd, exact=exact)
        return True
    except PermissionError:
        return False


def valid_file(path, *, exact=False):
    try:
        private_path(path, exact=exact)
        return True
    except (PermissionError, FileNotFoundError):
        return False
