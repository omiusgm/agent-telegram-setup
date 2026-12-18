"""Local asynchronous MP4 and summary delivery to the current account only."""
import asyncio
import hashlib
import json
from pathlib import Path
from mcp.types import ToolAnnotations
from telethon.tl.types import DocumentAttributeVideo
from .transfer_limits import sha256_file
from .private_state import secure_directory, write_json

active = set()


def register_saved_video(runtime, folder):
    jobs = folder / 'saved-deliveries'
    secure_directory(jobs)

    def save(key, report):
        write_json(jobs / (key + '.json'), report)

    @runtime.mcp.tool(annotations=ToolAnnotations(title='Send video to own Saved Messages only', openWorldHint=True, destructiveHint=True))
    async def send_saved_video(file_path: str, caption: str, summary: str, duration_seconds: int, width: int, height: int) -> dict:
        """Send an explicitly requested MP4 and summary to self only. Poll get_saved_delivery. Never retry an uncertain job."""
        path = Path(file_path).resolve(strict=True)
        if (folder / 'files').resolve() not in path.parents or path.suffix.lower() != '.mp4':
            raise ValueError('Expected MP4 inside configured files directory')
        size = path.stat().st_size
        maximum = runtime.MAX_FILE_BYTES['send_file']
        if not path.is_file() or not 1024 <= size <= maximum:
            raise ValueError(f'Video must be between 1 KiB and {maximum} bytes')
        if not 0 < len(caption.encode('utf-16-le')) // 2 <= 1024 or not 0 < len(summary.encode('utf-16-le')) // 2 <= 4096:
            raise ValueError('Invalid caption or summary length')
        if not 0 < duration_seconds <= 86400 or not 0 < width <= 7680 or not 0 < height <= 7680:
            raise ValueError('Invalid media metadata')
        digest = await asyncio.to_thread(sha256_file, path)
        key = hashlib.sha256((digest + caption + summary).encode()).hexdigest()
        receipt = jobs / (key + '.json')
        if receipt.exists():
            return json.loads(receipt.read_text())
        report = {'job_id': key, 'status': 'queued', 'destination': 'Saved Messages', 'video_sha256': digest, 'video_bytes': size}
        save(key, report)
        async def deliver():
            client = runtime.get_client(None)
            try:
                report['status'] = 'sending_video'
                save(key, report)
                from .permissions import load_settings
                if 'saved-video' not in load_settings()['enabled']:
                    raise PermissionError('saved_video_revoked')
                me = await client.get_me()
                if path.stat().st_size != size or await asyncio.to_thread(sha256_file, path) != digest:
                    raise ValueError('Video changed since preparation')
                if 'saved-video' not in load_settings()['enabled']:
                    raise PermissionError('saved_video_revoked')
                video = await client.send_file('me', str(path), caption=caption, parse_mode=None, force_document=False, supports_streaming=True,
                    attributes=[DocumentAttributeVideo(duration=duration_seconds, w=width, h=height, supports_streaming=True)])
                report.update(video_message_id=video.id, status='sending_summary')
                save(key, report)
                if 'saved-video' not in load_settings()['enabled']:
                    raise PermissionError('saved_video_revoked')
                message = await client.send_message('me', summary, parse_mode=None, reply_to=video.id)
                report['summary_message_id'] = message.id
                save(key, report)
                actual_video, actual_summary = await client.get_messages('me', ids=[video.id, message.id])
                if not (actual_video.peer_id.user_id == me.id == actual_summary.peer_id.user_id
                        and actual_video.message == caption and actual_summary.message == summary
                        and actual_video.file.size == size
                        and any(isinstance(a, DocumentAttributeVideo) for a in actual_video.document.attributes)
                        and actual_summary.reply_to.reply_to_msg_id == video.id):
                    raise ValueError('saved_video_verification_failed')
                report.update(status='verified', readback=True, summary_replies_to_video=True)
                save(key, report)
            except Exception as exc:
                report.update(status='uncertain_do_not_retry', error_type=type(exc).__name__)
                save(key, report)
        task = asyncio.create_task(deliver())
        active.add(task)
        task.add_done_callback(active.discard)
        return dict(report)

    @runtime.mcp.tool(annotations=ToolAnnotations(title='Read own delivery receipt', readOnlyHint=True))
    async def get_saved_delivery(job_id: str) -> dict:
        """Read Saved Messages delivery status and server readback evidence. Does not retry."""
        if len(job_id) != 64 or any(c not in '0123456789abcdef' for c in job_id):
            raise ValueError('Invalid job id')
        return json.loads((jobs / (job_id + '.json')).read_text())
