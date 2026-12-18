"""Peer-send approvals issued by the separate root operator.

Run the CLI only from the protected installation and an independent operator
session. The SSH agent must have no route to root, the protected backend state,
or write access to the root:backend-group approval directory. Files prove that
the trusted operator issued a grant. They do not authenticate a human by themselves.
"""

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import time

from .approved_text import AGENT, MAX_TTL_SECONDS, ApprovedTextDenied, _payload_fingerprint, _request_id


APPROVAL_DIRECTORY = Path('/var/lib/telegram-peer-approvals')
MAX_RECORD_BYTES = 32768
MAX_CHOICE_CHATS = 8
MAX_OUTREACH_RECIPIENTS = 8
MAX_OUTREACH_TTL_SECONDS = 900
MAX_OUTREACH_PURPOSE_UTF16 = 1024
DRAFT_FIELDS = {'request_id', 'chat_id', 'text', 'reply_to'}
CHOICE_DRAFT_FIELDS = {'request_id', 'chat_ids', 'text'}
OUTREACH_DRAFT_FIELDS = {'request_id', 'purpose', 'text', 'max_recipients'}
RECORD_FIELDS = DRAFT_FIELDS | {'version', 'agent', 'issued_at', 'expires_at'}
CHOICE_RECORD_FIELDS = CHOICE_DRAFT_FIELDS | {'version', 'agent', 'issued_at', 'expires_at'}
OUTREACH_RECORD_FIELDS = OUTREACH_DRAFT_FIELDS | {'version', 'agent', 'issued_at', 'expires_at'}
_RECORD_SCHEMAS = {1: RECORD_FIELDS, 2: CHOICE_RECORD_FIELDS, 3: OUTREACH_RECORD_FIELDS}


class InvalidOwnerApproval(PermissionError):
    """A fixed error code suitable for a private backend response."""


def _validate_scope(agent, request_id, issued_at, expires_at, max_ttl):
    if agent != AGENT:
        raise InvalidOwnerApproval('owner_approval_wrong_agent')
    if (type(issued_at) is not int or type(expires_at) is not int or issued_at <= 0
            or not 1 <= expires_at - issued_at <= max_ttl):
        raise InvalidOwnerApproval('owner_approval_invalid_lifetime')
    try:
        _request_id(request_id)
    except ApprovedTextDenied as exc:
        raise InvalidOwnerApproval(str(exc)) from None


@dataclass(frozen=True, repr=False)
class OwnerPeerApproval:
    agent: str
    request_id: str
    chat_id: int
    text: str
    reply_to: int | None
    issued_at: int
    expires_at: int

    def fingerprint(self):
        _validate_scope(self.agent, self.request_id, self.issued_at, self.expires_at, MAX_TTL_SECONDS)
        try:
            return _payload_fingerprint(self.chat_id, self.text, self.reply_to)
        except ApprovedTextDenied as exc:
            raise InvalidOwnerApproval(str(exc)) from None


@dataclass(frozen=True, repr=False)
class OwnerPeerChoiceApproval:
    """One fixed text to one member of an explicit, bounded set of chats."""

    agent: str
    request_id: str
    chat_ids: tuple[int, ...]
    text: str
    issued_at: int
    expires_at: int

    def validate(self):
        if (type(self.chat_ids) is not tuple or not 1 <= len(self.chat_ids) <= MAX_CHOICE_CHATS
                or any(type(chat_id) is not int for chat_id in self.chat_ids)
                or len(set(self.chat_ids)) != len(self.chat_ids)):
            raise InvalidOwnerApproval('owner_approval_invalid_chat_choices')
        for chat_id in self.chat_ids:
            self._exact(chat_id).fingerprint()

    def _exact(self, chat_id):
        return OwnerPeerApproval(self.agent, self.request_id, chat_id, self.text, None,
                                 self.issued_at, self.expires_at)


@dataclass(frozen=True, repr=False)
class OwnerPeerOutreachApproval:
    """Fixed search criteria, plain text and recipient budget for an outreach task."""

    agent: str
    request_id: str
    purpose: str
    text: str
    max_recipients: int
    issued_at: int
    expires_at: int

    def validate(self):
        _validate_scope(self.agent, self.request_id, self.issued_at, self.expires_at,
                        MAX_OUTREACH_TTL_SECONDS)
        if type(self.max_recipients) is not int or not 1 <= self.max_recipients <= MAX_OUTREACH_RECIPIENTS:
            raise InvalidOwnerApproval('owner_approval_invalid_recipient_budget')
        if not isinstance(self.purpose, str) or not self.purpose.strip() or '\0' in self.purpose:
            raise InvalidOwnerApproval('owner_approval_invalid_purpose')
        try:
            if len(self.purpose.encode('utf-16-le')) // 2 > MAX_OUTREACH_PURPOSE_UTF16:
                raise InvalidOwnerApproval('owner_approval_invalid_purpose')
        except UnicodeEncodeError:
            raise InvalidOwnerApproval('owner_approval_invalid_purpose') from None
        try:
            _payload_fingerprint(1, self.text, None)
        except ApprovedTextDenied as exc:
            raise InvalidOwnerApproval(str(exc)) from None


def bind_approval(record, chat_id, text, reply_to):
    """Match a source record to one exact payload without mutating the record."""
    if type(chat_id) is int and type(text) is str and (reply_to is None or type(reply_to) is int):
        if isinstance(record, OwnerPeerApproval):
            if (chat_id, text, reply_to) == (record.chat_id, record.text, record.reply_to):
                return record
        elif isinstance(record, OwnerPeerChoiceApproval):
            if chat_id in record.chat_ids and text == record.text and reply_to is None:
                return record._exact(chat_id)
    raise InvalidOwnerApproval('owner_approval_payload_mismatch')


def _record(version, value):
    if version == 1:
        record = OwnerPeerApproval(**value)
        record.fingerprint()
        return record
    if version == 3:
        record = OwnerPeerOutreachApproval(**value)
        record.validate()
        return record
    if type(value['chat_ids']) is not list:
        raise InvalidOwnerApproval('owner_approval_invalid_chat_choices')
    record = OwnerPeerChoiceApproval(**(value | {'chat_ids': tuple(value['chat_ids'])}))
    record.validate()
    return record


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidOwnerApproval('owner_approval_duplicate_field')
        result[key] = value
    return result


def _decode(raw):
    if not 0 < len(raw) <= MAX_RECORD_BYTES:
        raise InvalidOwnerApproval('owner_approval_invalid_size')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise InvalidOwnerApproval('owner_approval_invalid_json') from None
    if type(value) is not dict:
        raise InvalidOwnerApproval('owner_approval_invalid_fields')
    return value


def _name(request_id):
    try:
        _request_id(request_id)
    except ApprovedTextDenied as exc:
        raise InvalidOwnerApproval(str(exc)) from None
    return hashlib.sha256(request_id.encode('ascii')).hexdigest() + '.json'


class RootApprovalSource:
    """Backend reader. Only the operator can write these root-owned records."""

    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    @contextmanager
    def _directory(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise InvalidOwnerApproval('owner_approval_directory_unavailable') from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o750:
                raise InvalidOwnerApproval('owner_approval_directory_unsafe')
            yield fd, info.st_gid
        finally:
            os.close(fd)

    def check_ready(self):
        with self._directory():
            return True

    def read(self, request_id):
        """Return a fresh record, or FileNotFoundError for a missing exact grant."""
        name = _name(request_id)
        with self._directory() as (parent, group):
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
            except FileNotFoundError:
                raise
            except OSError:
                raise InvalidOwnerApproval('owner_approval_file_unavailable') from None
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != group
                        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & ~0o640
                        or not 0 < info.st_size <= MAX_RECORD_BYTES):
                    raise InvalidOwnerApproval('owner_approval_file_unsafe')
                value = _decode(stream.read(MAX_RECORD_BYTES + 1))
        version = value.get('version')
        if type(version) is not int or version not in _RECORD_SCHEMAS:
            raise InvalidOwnerApproval('owner_approval_invalid_fields')
        if set(value) != _RECORD_SCHEMAS[version]:
            raise InvalidOwnerApproval('owner_approval_invalid_fields')
        del value['version']
        record = _record(version, value)
        if record.request_id != request_id:
            raise InvalidOwnerApproval('owner_approval_wrong_request')
        if not record.issued_at <= self.clock() < record.expires_at:
            raise InvalidOwnerApproval('owner_approval_expired')
        return record

    def _publish(self, record):
        if os.geteuid() != 0:
            raise InvalidOwnerApproval('owner_operator_required')
        name = _name(record.request_id)
        if isinstance(record, OwnerPeerOutreachApproval):
            version = 3
        elif isinstance(record, OwnerPeerChoiceApproval):
            version = 2
        else:
            version = 1
        data = json.dumps({'version': version, **asdict(record)}, ensure_ascii=False).encode('utf-8')
        if len(data) > MAX_RECORD_BYTES:
            raise InvalidOwnerApproval('owner_approval_invalid_size')
        with self._directory() as (parent, group):
            temporary = '.pending-' + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fchown(fd, 0, group)
                    os.fchmod(fd, 0o640)
                    os.fsync(fd)
                # Publish complete bytes without replacing a previously issued request.
                os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            finally:
                os.unlink(temporary, dir_fd=parent)
            os.fsync(parent)


def _draft(raw, *, issued_at, ttl_seconds):
    value = _decode(raw)
    if set(value) == OUTREACH_DRAFT_FIELDS:
        version = 3
    elif set(value) == CHOICE_DRAFT_FIELDS:
        version = 2
    elif DRAFT_FIELDS - {'reply_to'} <= set(value) <= DRAFT_FIELDS:
        version = 1
        value.setdefault('reply_to', None)
    else:
        raise InvalidOwnerApproval('owner_approval_invalid_fields')
    max_ttl = MAX_OUTREACH_TTL_SECONDS if version == 3 else MAX_TTL_SECONDS
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= max_ttl:
        raise InvalidOwnerApproval('owner_approval_invalid_lifetime')
    return _record(version, {**value, 'agent': AGENT, 'issued_at': issued_at,
                             'expires_at': issued_at + ttl_seconds})


def main(argv=None):
    parser = argparse.ArgumentParser(description='Issue one bounded peer-send approval as the root operator.')
    parser.add_argument('--ttl-seconds', type=int, default=120)
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise InvalidOwnerApproval('owner_operator_required')
        draft = sys.stdin.buffer.read(MAX_RECORD_BYTES + 1)
        record = _draft(draft, issued_at=int(time.time()), ttl_seconds=args.ttl_seconds)
        RootApprovalSource(APPROVAL_DIRECTORY)._publish(record)
    except InvalidOwnerApproval as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1
    except OSError:
        print(json.dumps({'error': 'owner_approval_not_confirmed_inspect_original_request'}), file=sys.stderr)
        return 1
    print(json.dumps({'status': 'issued', 'request_id': record.request_id, 'expires_at': record.expires_at}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
