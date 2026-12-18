"""Typed exact-file approvals in the existing root-operated approval directory.

This module never opens a Telegram session and never issues a model-owned grant.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import os
import secrets
import stat
import time

from .file_transport import validate_file_metadata
from .owner_peer_approval import (APPROVAL_DIRECTORY, InvalidOwnerApproval,
                                 RootApprovalSource, _decode)
from .poll_common import numeric_chat, valid_request_id
from .sensitive_peer import deny_sensitive_peer

MAX_FILE_APPROVAL_TTL = 300
FILE_APPROVAL_KIND = 'peer-file-v1'
MAX_FILE_APPROVAL_BYTES = 16384


@dataclass(frozen=True)
class OwnerPeerFileApproval:
    agent: str
    request_id: str
    chat_id: int
    staging_id: str
    sha256: str
    size: int
    file_name: str
    mime_type: str
    caption: str
    issued_at: int
    expires_at: int

    def __post_init__(self):
        import re
        if self.agent != 'dot':
            raise InvalidOwnerApproval('file_approval_wrong_agent')
        valid_request_id(self.request_id)
        numeric_chat(self.chat_id)
        deny_sensitive_peer(self.chat_id)
        if not isinstance(self.staging_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32}', self.staging_id):
            raise InvalidOwnerApproval('opaque_staging_id_required')
        validate_file_metadata(self.file_name, self.mime_type, self.size, self.sha256)
        validate_caption(self.caption)
        if (type(self.issued_at) is not int or type(self.expires_at) is not int
                or not 0 < self.issued_at < self.expires_at
                or self.expires_at - self.issued_at > MAX_FILE_APPROVAL_TTL):
            raise InvalidOwnerApproval('file_approval_invalid_lifetime')


def validate_caption(caption):
    if not isinstance(caption, str):
        raise ValueError('plain_caption_required')
    try:
        if len(caption.encode('utf-16-le')) // 2 > 1024:
            raise ValueError('plain_caption_too_long')
    except UnicodeError:
        raise ValueError('invalid_caption_unicode') from None


def approval_name(request_id):
    valid_request_id(request_id)
    # Separate namespace; text approvals cannot authorize a file or collide with it.
    return 'peer-file-' + hashlib.sha256(request_id.encode('ascii')).hexdigest() + '.json'


def decode_file_approval(raw):
    value = _decode(raw)
    if value.pop('kind', None) != FILE_APPROVAL_KIND:
        raise InvalidOwnerApproval('file_approval_wrong_kind')
    if set(value) != set(OwnerPeerFileApproval.__dataclass_fields__):
        raise InvalidOwnerApproval('file_approval_invalid_fields')
    try:
        return OwnerPeerFileApproval(**value)
    except (TypeError, ValueError) as exc:
        raise InvalidOwnerApproval(str(exc)) from None


class RootPeerFileApprovalSource(RootApprovalSource):
    """Reuse the existing directory's root ownership and group boundary."""

    def read(self, request_id):
        with self._directory() as (parent, group):
            fd = os.open(approval_name(request_id), os.O_RDONLY | os.O_NOFOLLOW |
                         os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != group
                        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & ~0o640
                        or not 0 < info.st_size <= MAX_FILE_APPROVAL_BYTES):
                    raise InvalidOwnerApproval('file_approval_file_unsafe')
                record = decode_file_approval(stream.read(MAX_FILE_APPROVAL_BYTES + 1))
        if record.request_id != request_id:
            raise InvalidOwnerApproval('file_approval_wrong_request')
        if not record.issued_at <= self.clock() < record.expires_at:
            raise InvalidOwnerApproval('file_approval_expired')
        return record

    def publish(self, record):
        if os.geteuid() != 0:
            raise InvalidOwnerApproval('owner_operator_required')
        if not isinstance(record, OwnerPeerFileApproval):
            raise InvalidOwnerApproval('file_approval_required')
        if not record.issued_at <= self.clock() < record.expires_at:
            raise InvalidOwnerApproval('file_approval_expired')
        raw = json.dumps({'kind': FILE_APPROVAL_KIND, **asdict(record)}, ensure_ascii=False).encode()
        if len(raw) > MAX_FILE_APPROVAL_BYTES:
            raise InvalidOwnerApproval('file_approval_too_large')
        with self._directory() as (parent, group):
            temporary = '.peer-file-pending-' + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fchown(fd, 0, group)
                    os.fchmod(fd, 0o640)
                    os.fsync(fd)
                os.link(temporary, approval_name(record.request_id), src_dir_fd=parent,
                        dst_dir_fd=parent, follow_symlinks=False)
            finally:
                os.unlink(temporary, dir_fd=parent)
            os.fsync(parent)


def main(argv=None):
    """Operator-only issuer. Exact reviewed JSON enters stdin, no cloud tool."""
    import argparse
    import sys
    parser = argparse.ArgumentParser(description='Issue one exact peer-file approval as root')
    parser.add_argument('--ttl-seconds', type=int, default=120)
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise InvalidOwnerApproval('owner_operator_required')
        if not 1 <= args.ttl_seconds <= MAX_FILE_APPROVAL_TTL:
            raise InvalidOwnerApproval('file_approval_invalid_lifetime')
        value = _decode(sys.stdin.buffer.read(MAX_FILE_APPROVAL_BYTES + 1))
        expected = set(OwnerPeerFileApproval.__dataclass_fields__) - {'agent', 'issued_at', 'expires_at'}
        if set(value) != expected:
            raise InvalidOwnerApproval('file_approval_invalid_fields')
        now = int(time.time())
        record = OwnerPeerFileApproval(agent='dot', issued_at=now,
                                       expires_at=now + args.ttl_seconds, **value)
        RootPeerFileApprovalSource(APPROVAL_DIRECTORY).publish(record)
    except (ValueError, OSError) as exc:
        print(json.dumps({'error': type(exc).__name__, 'issued': False}))
        return 1
    print(json.dumps({'status': 'issued', 'request_id': record.request_id,
                      'expires_at': record.expires_at}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
