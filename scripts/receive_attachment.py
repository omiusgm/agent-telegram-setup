"""Receive a staged file through an already authorized MCP session, without logging bytes."""
import base64
import hashlib
import os
from pathlib import Path
import re
import tempfile


async def receive_attachment(session, meta, directory):
    """Use only the supplied session and a caller-chosen output folder. Never send."""
    staging_id, size, expected = (meta[k] for k in ('staging_id', 'size', 'sha256'))
    if (not isinstance(staging_id, str) or not re.fullmatch('[A-Za-z0-9_-]{32}', staging_id)
            or type(size) is not int or not 0 < size <= 2**32
            or not isinstance(expected, str) or not re.fullmatch('[a-f0-9]{64}', expected)):
        raise ValueError('invalid_staging_metadata')
    directory = Path(directory).resolve(strict=True)
    if not directory.is_dir():
        raise NotADirectoryError()
    # The sender never chooses a local file name, suffix, configuration file or path.
    suffix = '.mp4' if meta.get('mime_type') == 'video/mp4' else '.bin'
    dest = directory / ('telegram-' + expected + suffix)
    if os.path.lexists(dest):
        raise FileExistsError(dest)
    digest = hashlib.sha256()
    offset = 0
    limit = 524288 if size > 5 * 1024**2 else 49152
    with tempfile.NamedTemporaryFile(dir=directory, prefix='.receive-') as f:
        while offset < size:
            reply = await session.call_tool('read_attachment_chunk', {
                'staging_id': staging_id, 'offset': offset, 'limit': limit})
            part = reply.structuredContent
            if (reply.isError or not isinstance(part, dict) or part.get('staging_id') != staging_id
                    or part.get('offset') != offset or part.get('size') != size
                    or part.get('sha256') != expected or part.get('encoding') != 'base64'):
                raise ValueError('chunk_identity_mismatch')
            chunk = base64.b64decode(part['data_base64'], validate=True)
            offset += len(chunk)
            if (not 0 < len(chunk) <= limit or offset > size or part['next_offset'] != offset
                    or part['complete'] is not (offset == size)):
                raise ValueError('chunk_range_mismatch')
            digest.update(chunk)
            f.write(chunk)
        f.flush()
        os.fsync(f.fileno())
        if f.tell() != size or digest.hexdigest() != expected:
            raise ValueError('attachment_verification_failed')
        os.link(f.name, dest)  # Atomic publish without replacing any existing file.
    return dest
