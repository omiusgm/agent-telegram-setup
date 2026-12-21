"""Private, per-account local Windows named pipe. Only transfer bytes, never pickled objects."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from multiprocessing.connection import PipeConnection
import re
import secrets
import sys
import threading

import pywintypes
import win32con
import win32event
import win32file
import win32pipe
import winerror

from .platform_io import attributes
from .private_state import read_private, write_json

PIPE_PREFIX = "\\\\.\\pipe\\AgentEzh.Telegram."
REJECT_REMOTE = 0x8
FIRST_INSTANCE = 0x00080000
SECURITY_IDENTIFICATION = 0x00010000
SECURITY_SQOS_PRESENT = 0x00100000
MAX_REQUEST = 4 * 1024**2
MAX_REPLY = 96 * 1024**2
BUFFER = 65536


def _server_pid(handle):
    query = ctypes.WinDLL("kernel32", use_last_error=True).GetNamedPipeServerProcessId
    query.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    query.restype = wintypes.BOOL
    number = wintypes.DWORD()
    if not query(int(handle), ctypes.byref(number)):
        raise ctypes.WinError(ctypes.get_last_error())
    return number.value


def connect(path):
    """A protected endpoint record binds a random local pipe name to a running server."""
    import json

    try:
        record = json.loads(read_private(path, 512))
    except FileNotFoundError:
        return None
    token = record.get("token")
    if (
        not isinstance(token, str)
        or not re.fullmatch("[a-f0-9]{48}", token)
        or type(record.get("pid")) is not int
    ):
        raise ValueError("Invalid Telegram connection record")
    name = PIPE_PREFIX + token
    try:
        handle = win32file.CreateFile(
            name,
            win32con.GENERIC_READ | win32con.GENERIC_WRITE,
            0,
            None,
            win32con.OPEN_EXISTING,
            win32con.FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION,
            None,
        )
    except pywintypes.error as exc:
        if exc.winerror in (
            winerror.ERROR_FILE_NOT_FOUND,
            winerror.ERROR_PIPE_BUSY,
            winerror.ERROR_PATH_NOT_FOUND,
            winerror.ERROR_NO_DATA,
        ):
            return None
        raise
    try:
        if _server_pid(handle) != record["pid"]:
            raise PermissionError("Telegram backend identity changed")
        win32pipe.SetNamedPipeHandleState(handle, win32pipe.PIPE_READMODE_MESSAGE, None, None)
        return PipeConnection(handle.Detach())
    except BaseException:
        handle.Close()
        raise


def relay(connection):
    """One stdin line per pipe message. A NUL message signals end of input."""
    import msvcrt

    msvcrt.setmode(0, os.O_BINARY)
    msvcrt.setmode(1, os.O_BINARY)

    def read_stdin():
        try:
            with os.fdopen(os.dup(0), "rb") as stream:
                while True:
                    data = stream.readline(MAX_REQUEST + 1)
                    if not data or len(data) > MAX_REQUEST or not data.endswith(b"\n"):
                        break
                    connection.send_bytes(data)
                connection.send_bytes(b"\x00")
        except (EOFError, OSError, ValueError):
            pass

    threading.Thread(target=read_stdin, daemon=True).start()
    try:
        while True:
            data = connection.recv_bytes(MAX_REPLY)
            if not data:
                break
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
    except EOFError:
        pass
    finally:
        connection.close()
    return 0


class Stream:
    """Adapt Win32 message boundaries to the existing AnyIO byte-stream reader."""

    def __init__(self, pipe):
        self.pipe = pipe
        self.pending = b""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.aclose()

    async def aclose(self):
        self.pipe.close()

    async def receive(self, max_bytes=BUFFER):
        import anyio

        if not self.pending:
            try:
                self.pending = await anyio.to_thread.run_sync(
                    self.pipe.recv_bytes, MAX_REQUEST, abandon_on_cancel=True
                )
            except (EOFError, OSError):
                raise anyio.EndOfStream from None
            if not self.pending or self.pending == b"\x00":
                raise anyio.EndOfStream
        out, self.pending = self.pending[:max_bytes], self.pending[max_bytes:]
        return out

    async def send(self, data):
        import anyio

        if len(data) > MAX_REPLY:
            raise anyio.BrokenResourceError
        try:
            await anyio.to_thread.run_sync(self.pipe.send_bytes, data, abandon_on_cancel=True)
        except OSError:
            raise anyio.BrokenResourceError from None


class Listener:
    def __init__(self, path):
        self.path = path
        self.token = secrets.token_hex(24)
        self.name = PIPE_PREFIX + self.token
        self.pending = None

    def create(self, first=False):
        return win32pipe.CreateNamedPipe(
            self.name,
            win32pipe.PIPE_ACCESS_DUPLEX | win32con.FILE_FLAG_OVERLAPPED | (FIRST_INSTANCE if first else 0),
            win32pipe.PIPE_TYPE_MESSAGE
            | win32pipe.PIPE_READMODE_MESSAGE
            | win32pipe.PIPE_WAIT
            | REJECT_REMOTE,
            32,
            BUFFER,
            BUFFER,
            0,
            attributes(),
        )

    async def __aenter__(self):
        self.pending = self.create(True)
        write_json(self.path, {"token": self.token, "pid": os.getpid()})
        return self

    async def __aexit__(self, *_):
        if self.pending is not None:
            self.pending.Close()
        self.path.unlink(missing_ok=True)

    async def accept(self):
        import anyio

        handle = self.pending
        overlap = pywintypes.OVERLAPPED()
        overlap.hEvent = win32event.CreateEvent(None, True, False, None)
        try:
            try:
                result = win32pipe.ConnectNamedPipe(handle, overlap)
                if result == winerror.ERROR_IO_PENDING:
                    while win32event.WaitForSingleObject(overlap.hEvent, 0) == win32event.WAIT_TIMEOUT:
                        await anyio.sleep(0.025)
                    win32file.GetOverlappedResult(handle, overlap, True)
            except pywintypes.error as exc:
                if exc.winerror != winerror.ERROR_PIPE_CONNECTED:
                    raise
            self.pending = self.create()
            return Stream(PipeConnection(handle.Detach()))
        except BaseException:
            try:
                win32file.CancelIo(handle)
                win32file.GetOverlappedResult(handle, overlap, True)
            except (pywintypes.error, OSError):
                pass
            raise

    async def serve(self, handler):
        import anyio

        async with anyio.create_task_group() as group:
            while True:
                try:
                    stream = await self.accept()
                except pywintypes.error as exc:
                    if exc.winerror not in (winerror.ERROR_NO_DATA, winerror.ERROR_PIPE_BUSY):
                        raise
                    await anyio.sleep(0.1)
                    new = self.create()
                    self.pending.Close()
                    self.pending = new
                    continue
                group.start_soon(handler, stream)
