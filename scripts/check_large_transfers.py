"""Offline boundary and streaming acceptance. Run from a copy, never opens Telegram."""
import asyncio
import base64
import hashlib
import inspect
import json
import os
from pathlib import Path
if os.name != "nt":
    import resource
import socket
import sys
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from telegram_setup.transfer_limits import install_limits, MAX_DOWNLOAD, PART_BYTES, PREMIUM_PARTS
from telegram_setup.file_transport import CHUNK_BYTES, StagedFiles, DiskBuffer
from telegram_setup.attachment_gateway import AttachmentGateway
from telegram_setup.config import save_credentials, connection_lock
from telegram_setup.server import prepare


async def check_upstream(root):
    """Exercise the pinned get-size checks, progress callback and final rename."""
    root=root.resolve(strict=True)
    os.environ['AGENT_TELEGRAM_HOME'] = str(root)
    os.environ.pop('AGENT_TELEGRAM_ACCESS',None)
    from telegram_setup.permissions import save_settings
    save_settings(dict(schema_version=1,enabled=['read','send-files','download'],transcription_engine=None))
    (root/'permissions.json').chmod(0o600)
    save_credentials({'api_id': 12345, 'api_hash': '0'*32, 'authorized': True, 'user_id': 1000})
    with connection_lock():
        runner=prepare()
        try:
            from telegram_mcp import runtime
            from telegram_mcp.tools import media
            runtime._configure_allowed_roots_from_cli([str(root / "files")])
            install_limits(runtime, PART_BYTES*PREMIUM_PARTS)
            assert runtime.MAX_FILE_BYTES is media.MAX_FILE_BYTES
            path=root/'files'/'large.mp4'
            for tool in ['send_file','upload_file']:
                for n in (558900897, PART_BYTES*PREMIUM_PARTS, PART_BYTES*PREMIUM_PARTS+1):
                    with path.open('wb') as f:
                        f.truncate(n)
                    rejected=runtime._ensure_size_within_limit(tool, path)
                    assert bool(rejected)==(n>PART_BYTES*PREMIUM_PARTS)
            path.unlink()
            async def download(msg, file, progress_callback):
                dest=Path(file + '.mp4')
                with dest.open('wb') as stream:
                    stream.truncate(msg.file.size)
                progress_callback(msg.file.size, msg.file.size)
                return str(dest)
            for n in [558900897, MAX_DOWNLOAD, MAX_DOWNLOAD+1]:
                msg=NS(id=1,media=True,file=NS(size=n))
                client=NS(get_messages=AsyncMock(return_value=msg), download_media=AsyncMock(side_effect=download))
                with patch.object(media,'get_client',return_value=client), \
                        patch.object(media,'resolve_entity',AsyncMock(return_value='synthetic')):
                    reply=await inspect.unwrap(media.download_media)(123,1,file_path=str(path))
                    if n>MAX_DOWNLOAD:
                        assert 'too large' in reply and not path.exists()
                        client.download_media.assert_not_called()
                    else:
                        assert path.is_file() and path.stat().st_size==n, reply
                        path.unlink()
            print(json.dumps(dict(boundary_checks='ok',download=MAX_DOWNLOAD,upload=PART_BYTES*PREMIUM_PARTS)),flush=True)
        finally:
            # SQLite files stay locked on Windows until every synthetic handle closes.
            for fixture in runner.clients.values():
                fixture.session.close()
            for lock in runner._session_locks.values():
                lock.release()
            runner._session_locks.clear()


def check_stream(root, size):
    """Write every byte to disk and reconstruct the SHA-256 from Base64 MCP chunks."""
    store=StagedFiles(root/'blobs')
    buf=DiskBuffer(size,store.folder)
    try:
        expected=hashlib.sha256()
        for i in range(0,size,CHUNK_BYTES):
            chunk=hashlib.sha256(str(i).encode()).digest() * (CHUNK_BYTES//32)
            chunk=chunk[:min(size-i,len(chunk))]
            expected.update(chunk)
            buf.write(chunk)
        meta=store.put('fixture',buf,'example.mp4','video/mp4',kind='download',message_id=1)
    finally:
        buf.close()
    assert expected.hexdigest()==meta['sha256']
    gateway=AttachmentGateway(NS(policy=lambda *_:None),store)
    h=hashlib.sha256()
    offset=0
    while offset<size:
        result=gateway.chunk('fixture',meta['staging_id'],offset,CHUNK_BYTES,allow_saved=True,allow_attachments=False)
        payload=base64.b64decode(result['data_base64'],validate=True)
        assert offset+len(payload)==result['next_offset'] and payload
        offset+=len(payload)
        h.update(payload)
    assert result['complete'] and h.hexdigest()==expected.hexdigest()
    if os.name == "nt":
        import win32process, win32api
        rss=win32process.GetProcessMemoryInfo(win32api.GetCurrentProcess())["PeakWorkingSetSize"]//1024
    else:
        rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(json.dumps(dict(streamed_bytes=offset,sha256_matched=True,peak_rss_mib=round(rss/(1024**2 if sys.platform=='darwin' else 1024),1))),flush=True)


if __name__=='__main__':
    mode=sys.argv[1] if len(sys.argv)>1 else 'boundary'
    assert mode in ('boundary','sample','maximum')
    async def run_boundary(root):
        # Create the event loop first. The Windows proactor uses a local socket pair.
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('offline test')):
            await check_upstream(root)

    with tempfile.TemporaryDirectory(prefix='telegram-offline-') as folder:
        if os.name == "nt":
            from telegram_setup.platform_io import make_directory
            folder = make_directory(Path(folder) / "large-check")
        if mode=='boundary':
            asyncio.run(run_boundary(Path(folder)))
        else:
            with patch.object(socket.socket, 'connect', side_effect=AssertionError('offline test')):
                check_stream(Path(folder),558900897 if mode=='sample' else MAX_DOWNLOAD)
