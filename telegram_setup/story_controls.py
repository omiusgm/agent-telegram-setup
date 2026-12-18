"""Personal Stories on the existing shared runtime; no login or client creation.

Journal before dispatch. Never automatically retry an attempted publication.
Readback proves Telegram metadata, not that a viewer saw the story.
"""
import asyncio
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

VISIBILITIES = {'everyone': 'AllowAll', 'contacts': 'AllowContacts', 'close_friends': 'AllowCloseFriends'}
PERIODS = (21600, 43200, 86400, 172800)
MAX_BYTES = 30 * 1024**2


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def file_digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def operation_key(operation_id):
    if not isinstance(operation_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}', operation_id):
        raise ValueError('operation_id must contain 8..128 ASCII letters, digits or _ . : -')
    return digest(operation_id)


def inspect_media(path, ffprobe):
    """Inspect actual bytes, never caller-supplied dimensions. No URL inputs."""
    size = path.stat().st_size
    if not 1 <= size <= MAX_BYTES:
        raise ValueError('Story media must be 1 byte..30 MiB')
    if path.suffix.lower() in ('.jpg', '.jpeg', '.png'):
        from PIL import Image, ImageOps
        with Image.open(path) as image:
            if image.format not in ('JPEG', 'PNG'):
                raise ValueError('Expected JPEG or PNG photo bytes')
            image.verify()
        with Image.open(path) as image:
            width, height = ImageOps.exif_transpose(image).size
        result = {'kind': 'photo', 'width': width, 'height': height}
    elif path.suffix.lower() == '.mp4':
        with path.open('rb') as stream:
            if stream.read(12)[4:8] != b'ftyp':
                raise ValueError('Expected MP4 ftyp header')
        if not ffprobe or not Path(ffprobe).is_file():
            raise ValueError('Local ffprobe unavailable; configure TELEGRAM_STORY_FFPROBE')
        probe = subprocess.run([str(ffprobe), '-v', 'error', '-protocol_whitelist', 'file', '-f', 'mov',
                                '-i', str(path), '-show_entries',
                                'format=format_name,duration:stream=codec_type,codec_name,width,height,duration:stream_tags=rotate:stream_side_data=rotation',
                                '-of', 'json'], capture_output=True, timeout=15, check=True)
        data = json.loads(probe.stdout)
        videos = [s for s in data.get('streams', []) if s.get('codec_type') == 'video']
        if len(videos) != 1:
            raise ValueError('Expected exactly one MP4 video stream')
        video = videos[0]
        if video.get('codec_name') != 'h264':
            raise ValueError('Story MP4 must use H.264')
        rotation = video.get('tags', {}).get('rotate', 0)
        if any(float(s.get('rotation', 0)) % 360 for s in video.get('side_data_list', [])) or float(rotation) % 360:
            raise ValueError('Render rotation into MP4 pixels before preparing')
        duration = float(video.get('duration', data.get('format', {}).get('duration', 0)))
        if not math.isfinite(duration) or not 0 < duration <= 60:
            raise ValueError('Story video duration must be >0 and <=60 seconds')
        result = {'kind': 'video', 'width': video['width'], 'height': video['height'], 'duration': duration,
                  'has_audio': any(s.get('codec_type') == 'audio' for s in data.get('streams', []))}
    else:
        raise ValueError('Expected JPEG, PNG or H.264 MP4')
    if not (type(result['width']) is int and type(result['height']) is int
            and 0 < result['width'] < result['height'] <= 7680):
        raise ValueError('Story media must be vertical, with height <=7680')
    return dict(result, bytes=size, sha256=file_digest(path))


class Stories:
    def __init__(self, backend, root, *, inspector=inspect_media, ffprobe=None):
        self.backend = backend
        self.root = Path(root)
        self.files = (self.root / 'files').resolve()
        self.cache = self.files / 'story-prepared'
        self.private = self.root / 'private' / 'story-controls'
        self.inspector = inspector
        self.ffprobe = ffprobe or os.getenv('TELEGRAM_STORY_FFPROBE') or shutil.which('ffprobe') or str(self.root / 'bin' / 'ffprobe')
        self._lock = asyncio.Lock()
        self._db = None
        self.tasks = {}

    def db(self):
        if self._db is None:
            self.private.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.private.chmod(0o700)
            path = self.private / 'receipts.sqlite'
            self._db = sqlite3.connect(path)
            path.chmod(0o600)
            self._db.execute('CREATE TABLE IF NOT EXISTS stories (owner INTEGER, operation TEXT, fingerprint TEXT, payload TEXT, report TEXT, PRIMARY KEY(owner, operation))')
            self._db.execute('CREATE INDEX IF NOT EXISTS story_payloads ON stories(owner, fingerprint)')
            self._db.commit()
        return self._db

    def load(self, owner, operation_id):
        operation_key(operation_id)
        row = self.db().execute('SELECT payload, report FROM stories WHERE owner=? AND operation=?', (owner, operation_id)).fetchone()
        if row is None:
            raise ValueError('Unknown operation_id for this Telegram owner')
        return json.loads(row[0]), json.loads(row[1])

    def save(self, owner, operation_id, report):
        with self.db():
            self.db().execute('UPDATE stories SET report=? WHERE owner=? AND operation=?',
                              (json.dumps(report, ensure_ascii=False), owner, operation_id))
        return dict(report)

    def conflicting_attempt(self, owner, operation_id, fingerprint):
        rows = self.db().execute('SELECT operation, report FROM stories WHERE owner=? AND fingerprint=? AND operation!=?',
                                 (owner, fingerprint, operation_id)).fetchall()
        for other_id, encoded in rows:
            other = json.loads(encoded)
            if other['status'] == 'prepared':
                continue
            if other['status'] == 'verified':
                expiry = datetime.fromisoformat(other['readback']['expire_date'])
                if expiry <= datetime.now(timezone.utc):
                    continue
            raise ValueError('Same payload has an active or uncertain publication; inspect operation_id ' + other_id)

    async def preflight(self):
        owner = await self.backend.owner()
        result = await self.backend.can_send()
        return {'status': 'allowed', 'destination': 'personal_profile', 'owner_id': owner['id'],
                'count_remains': result, 'cover_timestamp_supported': self.backend.cover_supported(),
                'publication_performed': False}

    async def prepare(self, operation_id, file_path, visibility, period_seconds, caption='', noforwards=False, cover_timestamp=None):
        operation_key(operation_id)
        if visibility not in VISIBILITIES:
            raise ValueError('visibility must be everyone, contacts or close_friends')
        if type(period_seconds) is not int or period_seconds not in PERIODS:
            raise ValueError('period_seconds must be 21600, 43200, 86400 or 172800')
        if not isinstance(caption, str) or len(caption.encode('utf-16-le')) // 2 > 2048:
            raise ValueError('Caption must be plain text <=2048 UTF-16 units; Telegram may set a lower account limit')
        if type(noforwards) is not bool:
            raise ValueError('noforwards must be boolean')
        if cover_timestamp is not None and (type(cover_timestamp) not in (int, float) or not math.isfinite(cover_timestamp)):
            raise ValueError('cover_timestamp must be a finite number')
        owner = await self.backend.owner()
        if period_seconds != 86400 and not owner['premium']:
            raise ValueError('Non-Premium personal Stories require 86400 seconds')
        source = Path(file_path).resolve(strict=True)
        if self.files not in source.parents or not source.is_file() or source.suffix.lower() not in ('.jpg', '.jpeg', '.png', '.mp4'):
            raise ValueError('Expected story file inside configured files root')
        if not 1 <= source.stat().st_size <= MAX_BYTES:
            raise ValueError('Story media must be 1 byte..30 MiB')
        # Work from a fixed local copy. The caller may replace the source later.
        self.cache.mkdir(mode=0o700, exist_ok=True)
        if self.files not in self.cache.resolve().parents:
            raise ValueError('Prepared-media directory escapes configured files root')
        with tempfile.NamedTemporaryFile(dir=self.cache, suffix=source.suffix.lower(), delete=False) as output:
            snapshot = Path(output.name)
            snapshot.chmod(0o600)
            with source.open('rb') as input_stream:
                remaining = MAX_BYTES + 1
                while remaining:
                    block = input_stream.read(min(1024 * 1024, remaining))
                    if not block:
                        break
                    output.write(block)
                    remaining -= len(block)
        try:
            media = await asyncio.to_thread(self.inspector, snapshot, self.ffprobe)
            if cover_timestamp is not None:
                if media['kind'] != 'video' or not 0 <= cover_timestamp < media['duration']:
                    raise ValueError('cover_timestamp requires video and must be within its duration')
                if not self.backend.cover_supported():
                    raise ValueError('Installed Telegram schema does not support cover_timestamp')
            preflight = await self.preflight()
            if preflight['owner_id'] != owner['id']:
                raise ValueError('Telegram owner changed during preparation')
            payload = {'owner_id': owner['id'], 'destination': 'personal_profile', 'media': media,
                       'visibility': visibility, 'period_seconds': period_seconds, 'caption': caption,
                       'noforwards': noforwards, 'cover_timestamp': cover_timestamp}
            fingerprint = digest(payload)
            async with self._lock:
                existing = self.db().execute('SELECT fingerprint, report FROM stories WHERE owner=? AND operation=?',
                                             (owner['id'], operation_id)).fetchone()
                if existing:
                    if existing[0] == fingerprint:
                        return self.project_report(json.loads(existing[1]))
                    raise ValueError('Operation already pinned to another payload; use original operation_id and read its receipt')
                self.conflicting_attempt(owner['id'], operation_id, fingerprint)
                payload['snapshot_path'] = str(snapshot)
                report = {'operation_id': operation_id, 'status': 'prepared', 'fingerprint': fingerprint,
                          'prepared': {k: v for k, v in payload.items() if k != 'snapshot_path'},
                          'preflight': preflight, 'created_at': datetime.now(timezone.utc).isoformat(),
                          'publication_performed': False}
                with self.db():
                    self.db().execute('INSERT INTO stories VALUES (?,?,?,?,?)', (owner['id'], operation_id, fingerprint,
                                      json.dumps(payload, ensure_ascii=False), json.dumps(report, ensure_ascii=False)))
                snapshot = None  # This exact copy is now the operation's dependency.
                return dict(report)
        finally:
            if snapshot is not None:
                snapshot.unlink(missing_ok=True)

    async def send(self, operation_id, expected_fingerprint):
        owner = await self.backend.owner()
        async with self._lock:
            payload, report = self.load(owner['id'], operation_id)
            if expected_fingerprint != report['fingerprint']:
                raise ValueError('Prepared fingerprint mismatch')
            if report['status'] != 'prepared':
                # Repeated calls never upload/publish again, including after restart.
                return self.project_report(report)
            self.conflicting_attempt(owner['id'], operation_id, report['fingerprint'])
            path = Path(payload['snapshot_path']).resolve(strict=True)
            if self.cache.resolve() not in path.parents or file_digest(path) != payload['media']['sha256']:
                raise ValueError('Prepared media snapshot changed')
            await self.backend.ensure_write_transport()
            await self.backend.can_send()
            # Durable queue before returning to MCP. An interrupted task is never requeued.
            report['status'] = 'queued'
            self.save(owner['id'], operation_id, report)
            task = asyncio.create_task(self._deliver(owner, operation_id, payload, report, path))
            self.tasks[operation_id] = task
            task.add_done_callback(lambda done: self.tasks.pop(operation_id, None))
            return dict(report)

    async def _deliver(self, owner, operation_id, payload, report, path):
        try:
            report['status'] = 'uploading'
            self.save(owner['id'], operation_id, report)
            media = await self.backend.upload(path, payload)
            # Upload alone does not publish. Verify owner/client again before dispatch.
            current = await self.backend.owner()
            if current['id'] != owner['id']:
                raise ValueError('Telegram owner changed')
            await self.backend.can_send()
            report.update(status='dispatching', publication_performed='unknown')
            self.save(owner['id'], operation_id, report)
            random_id = int.from_bytes(hashlib.sha256((str(owner['id']) + ':' + operation_id + ':' + report['fingerprint']).encode()).digest()[:8], 'big', signed=True)
            result = await self.backend.send_once(media, payload, random_id)
            report['story_id'] = self.backend.sent_id(result, random_id)
            report.update(status='sent_pending_verification', publication_performed=True)
            self.save(owner['id'], operation_id, report)
            return await self.reconcile(operation_id)
        except BaseException as exc:
            report.update(status='uncertain_do_not_retry', error_type=type(exc).__name__)
            result = self.save(owner['id'], operation_id, report)
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            return result

    def project_report(self, report):
        if report['status'] in ('queued', 'uploading', 'dispatching') and report['operation_id'] not in self.tasks:
            report = dict(report, status='uncertain_do_not_retry', recorded_phase=report['status'])
        return report

    async def receipt(self, operation_id):
        owner = await self.backend.owner()
        _, report = self.load(owner['id'], operation_id)
        return self.project_report(report)

    async def reconcile(self, operation_id):
        owner = await self.backend.owner()
        payload, report = self.load(owner['id'], operation_id)
        if not report.get('story_id'):
            return await self.receipt(operation_id)
        # Readback only: no retry, discovery scan, marking viewed or view increment.
        try:
            evidence = await self.backend.readback(report['story_id'], payload)
            report.update(status='verified', readback=evidence, publication_performed=True)
            report.pop('error_type', None)
        except Exception as exc:
            report.update(status='uncertain_do_not_retry', error_type=type(exc).__name__)
        return self.save(owner['id'], operation_id, report)


class SharedStoryBackend:
    """Use runtime.get_client only; personal peer has no caller override."""
    def __init__(self, runtime):
        self.runtime = runtime
        self.client = None
        self.owner_id = None

    async def owner(self):
        if self.runtime.is_multi_mode():
            raise PermissionError('Stories currently require the single local personal account')
        client = self.runtime.get_client(None)
        await self.runtime.ensure_connected(client)
        me = await client.get_me()
        if not me or type(getattr(me, 'id', None)) is not int or me.id <= 0 or getattr(me, 'bot', False):
            raise PermissionError('Personal Telegram user required')
        if self.client is not None and (client is not self.client or me.id != self.owner_id):
            raise PermissionError('Shared client or owner changed; re-enter after operator review')
        if self.runtime.check_chat_access(me.id, me):
            raise PermissionError('Personal profile restricted by existing settings')
        self.client, self.owner_id = client, me.id
        return {'id': me.id, 'premium': bool(getattr(me, 'premium', False))}

    def cover_supported(self):
        from telethon.tl.types import DocumentAttributeVideo
        return 'video_start_ts' in inspect.signature(DocumentAttributeVideo).parameters

    async def can_send(self):
        from telethon.tl.functions.stories import CanSendStoryRequest
        from telethon.tl.types import InputPeerSelf
        await self.owner()
        response = await self.client(CanSendStoryRequest(InputPeerSelf()))
        count = getattr(response, 'count_remains', None)
        # Older schemas returned Bool; accepted only when explicitly true.
        if response is True:
            return None
        if type(count) is not int or count <= 0:
            raise PermissionError('Telegram has no available personal Story slots')
        return count

    async def ensure_write_transport(self):
        from .bot_buttons import RuntimeBackend
        await self.owner()
        backend = RuntimeBackend(self.runtime, None, None, owner_id=self.owner_id, client=self.client)
        await backend.ensure_write_transport()

    async def upload(self, path, payload):
        from telethon.tl import types
        # A bounded in-memory byte snapshot removes the hash/open race with a local writer.
        data = path.read_bytes()
        if len(data) != payload['media']['bytes'] or hashlib.sha256(data).hexdigest() != payload['media']['sha256']:
            raise ValueError('Prepared media changed before upload')
        uploaded = await self.client.upload_file(data, file_name='story' + path.suffix.lower())
        if payload['media']['kind'] == 'photo':
            return types.InputMediaUploadedPhoto(file=uploaded)
        info = payload['media']
        attribute = dict(duration=info['duration'], w=info['width'], h=info['height'], supports_streaming=True,
                         nosound=not info['has_audio'])
        if payload['cover_timestamp'] is not None:
            attribute['video_start_ts'] = payload['cover_timestamp']
        return types.InputMediaUploadedDocument(file=uploaded, mime_type='video/mp4',
                                               attributes=[types.DocumentAttributeVideo(**attribute)],
                                               nosound_video=not info['has_audio'])

    async def send_once(self, media, payload, random_id):
        from telethon.tl import functions, types
        from .bot_buttons import RuntimeBackend
        await self.ensure_write_transport()
        rule = getattr(types, 'InputPrivacyValue' + VISIBILITIES[payload['visibility']])()
        request = functions.stories.SendStoryRequest(peer=types.InputPeerSelf(), media=media,
                   privacy_rules=[rule], caption=payload['caption'], period=payload['period_seconds'],
                   pinned=False, noforwards=payload['noforwards'], random_id=random_id)
        backend = RuntimeBackend(self.runtime, None, None, owner_id=self.owner_id, client=self.client)
        return await backend._once(request)

    @staticmethod
    def sent_id(result, random_id):
        from telethon.tl.types import UpdateStoryID
        updates = list(getattr(result, 'updates', []))
        if getattr(result, 'update', None) is not None:
            updates.append(result.update)
        ids = {u.id for u in updates if isinstance(u, UpdateStoryID) and u.random_id == random_id}
        if len(ids) != 1:
            raise ValueError('No unique UpdateStoryID matching this publication random_id')
        return ids.pop()

    async def readback(self, story_id, payload):
        from telethon.tl import functions, types
        await self.owner()
        if self.owner_id != payload['owner_id']:
            raise ValueError('Readback owner mismatch')
        response = await self.client(functions.stories.GetStoriesByIDRequest(peer=types.InputPeerSelf(), id=[story_id]))
        stories = [s for s in response.stories if isinstance(s, types.StoryItem) and s.id == story_id]
        if len(stories) != 1:
            raise ValueError('Exact full personal Story missing from Telegram readback')
        story = stories[0]
        if (story.caption or '') != payload['caption'] or bool(story.pinned) or bool(story.noforwards) != payload['noforwards']:
            raise ValueError('Story caption or policy readback mismatch')
        if not story.date or not story.expire_date or abs((story.expire_date - story.date).total_seconds() - payload['period_seconds']) > 1:
            raise ValueError('Story expiry readback mismatch')
        privacy = [type(r).__name__ for r in (story.privacy or [])]
        if privacy != ['PrivacyValue' + VISIBILITIES[payload['visibility']]]:
            raise ValueError('Story exact privacy readback mismatch')
        media = payload['media']
        if media['kind'] == 'photo':
            photo = getattr(story.media, 'photo', None)
            sizes = [s for s in getattr(photo, 'sizes', []) if getattr(s, 'w', 0) > 0 and getattr(s, 'h', 0) > 0]
            if not photo or not sizes or max(sizes, key=lambda s: s.w * s.h).h <= max(sizes, key=lambda s: s.w * s.h).w:
                raise ValueError('Story photo missing or not vertical')
            media_id = photo.id
        else:
            document = getattr(story.media, 'document', None)
            attrs = [a for a in getattr(document, 'attributes', []) if isinstance(a, types.DocumentAttributeVideo)]
            if not document or document.size != media['bytes'] or len(attrs) != 1:
                raise ValueError('Story video file metadata mismatch')
            attr = attrs[0]
            if attr.w != media['width'] or attr.h != media['height'] or abs(attr.duration - media['duration']) > 0.1:
                raise ValueError('Story video geometry or duration mismatch')
            if payload['cover_timestamp'] is not None and (getattr(attr, 'video_start_ts', None) is None or abs(attr.video_start_ts - payload['cover_timestamp']) > 0.1):
                raise ValueError('Story cover timestamp readback mismatch')
            media_id = document.id
        return {'story_id': story_id, 'peer': 'self', 'owner_id': self.owner_id,
                'caption_matches': True, 'privacy_matches': True, 'period_matches': True,
                'media_metadata_matches': True, 'media_id': str(media_id), 'privacy': privacy,
                'date': story.date.isoformat(), 'expire_date': story.expire_date.isoformat(),
                'checked_at': datetime.now(timezone.utc).isoformat(), 'viewer_delivery_verified': False}
