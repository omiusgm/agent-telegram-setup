"""Small private, atomic JSON records. Never store credentials or source URLs."""
from . import platform_io as host
import json
import os
from pathlib import Path
import secrets


def secure_directory(folder, *, create=True):
    folder = Path(folder).absolute()
    if create:
        host.make_directory(folder)
    if not host.valid_directory(folder):
        raise PermissionError('unsafe_private_directory')
    return folder


def read_private(path, maximum=2097152, *, links=1):
    fd = host.secure_open(path, os.O_RDONLY, links=links)
    with os.fdopen(fd, 'rb') as stream:
        host.private_fd(stream.fileno(), maximum=maximum, links=links)
        return stream.read(maximum + 1)


def write_json(path, value):
    folder = secure_directory(Path(path).parent)
    fd, temporary = host.temporary_file(prefix='.state-', dir=folder)
    try:
        with os.fdopen(fd, 'w', encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
        host.sync_directory(folder)
    finally:
        Path(temporary).unlink(missing_ok=True)


def opaque_id():
    return secrets.token_urlsafe(24)
