"""Synthetic Stories tests. No sessions, auth files, network or Telegram writes."""
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from PIL import Image
from mcp.server.fastmcp import FastMCP
from telethon.tl import functions, types

from telegram_setup.story_controls import SharedStoryBackend, Stories, inspect_media
from telegram_setup.story_tools import NAMES, WRITE_TOOLS, register_optional_story_tools, register_story_tools


class FakeBackend:
    def __init__(self):
        self.ident = 12345
        self.premium = True
        self.uploads = 0
        self.sends = 0
        self.reads = 0
        self.allowed = True
        self.cover = True
        self.error = None
        self.gate = None
        self.read_error = None

    async def owner(self): return {'id': self.ident, 'premium': self.premium}
    def cover_supported(self): return self.cover
    async def can_send(self):
        if not self.allowed: raise PermissionError('No slots')
        return 3
    async def ensure_write_transport(self): pass
    async def upload(self, path, payload):
        self.uploads += 1
        if self.gate is not None: await self.gate.wait()
        return 'synthetic media'
    async def send_once(self, media, payload, random_id):
        self.sends += 1
        self.random_id = random_id
        if self.error: raise self.error
        return [random_id, 42]
    def sent_id(self, result, random_id):
        assert result[0] == random_id
        return result[1]
    async def readback(self, story_id, payload):
        self.reads += 1
        if self.read_error: raise self.read_error
        return {'story_id': story_id, 'expire_date': (datetime.now(timezone.utc) + timedelta(seconds=payload['period_seconds'])).isoformat()}


class ControlsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); (self.root / 'files').mkdir()
        self.path = self.root / 'files' / 'source.jpg'
        Image.new('RGB', (90, 160), 'navy').save(self.path)
        self.backend = FakeBackend()
        self.controls = Stories(self.backend, self.root)

    async def asyncTearDown(self):
        tasks = list(self.controls.tasks.values())
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.controls._db: self.controls._db.close()

    async def prepare(self, op='story-test-001', **kwargs):
        values = dict(operation_id=op, file_path=str(self.path), visibility='contacts', period_seconds=86400, caption='Тест')
        values.update(kwargs)
        return await self.controls.prepare(**values)

    async def finish(self, op='story-test-001'):
        task = self.controls.tasks.get(op)
        if task: await task
        return await self.controls.receipt(op)

    async def test_preparation_is_local_and_snapshot_stays_fixed(self):
        prepared = await self.prepare()
        self.assertEqual(prepared['status'], 'prepared')
        self.assertFalse(prepared['publication_performed'])
        self.assertEqual(self.backend.uploads + self.backend.sends, 0)
        snapshot = Path(self.controls.load(self.backend.ident, 'story-test-001')[0]['snapshot_path'])
        self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
        self.path.write_bytes(b'caller replaces original')
        queued = await self.controls.send('story-test-001', prepared['fingerprint'])
        self.assertEqual(queued['status'], 'queued')
        self.assertEqual((await self.finish())['status'], 'verified')
        self.assertEqual(self.backend.sends, 1)

    async def test_repeat_operation_never_republishes_and_payload_conflict_rejected(self):
        prepared = await self.prepare()
        self.assertEqual((await self.prepare())['fingerprint'], prepared['fingerprint'])
        with self.assertRaises(ValueError): await self.prepare(caption='Другой текст')
        await self.controls.send('story-test-001', prepared['fingerprint'])
        await self.finish()
        await self.controls.send('story-test-001', prepared['fingerprint'])
        self.assertEqual(self.backend.sends, 1)
        with self.assertRaises(ValueError): await self.prepare('story-test-002')

    async def test_verified_expired_payload_can_be_explicitly_published_again(self):
        prepared = await self.prepare()
        await self.controls.send('story-test-001', prepared['fingerprint']); report = await self.finish()
        report['readback']['expire_date'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.controls.save(self.backend.ident, 'story-test-001', report)
        next_story = await self.prepare('story-test-002')
        await self.controls.send('story-test-002', next_story['fingerprint']); await self.finish('story-test-002')
        self.assertEqual(self.backend.sends, 2)

    async def test_uncertain_attempt_is_durable_and_cannot_be_repeated_with_new_id(self):
        prepared = await self.prepare(); self.backend.error = TimeoutError()
        await self.controls.send('story-test-001', prepared['fingerprint'])
        report = await self.finish()
        self.assertEqual(report['status'], 'uncertain_do_not_retry')
        self.assertNotIn('story_id', report)
        self.controls._db.close(); self.controls._db = None
        restored = Stories(self.backend, self.root)
        try:
            self.assertEqual((await restored.send('story-test-001', prepared['fingerprint']))['status'], 'uncertain_do_not_retry')
            with self.assertRaises(ValueError): await self.prepare('story-test-002')
            self.assertEqual(self.backend.sends, 1)
        finally:
            if restored._db: restored._db.close()

    async def test_two_prepared_operations_cannot_dispatch_same_payload(self):
        one = await self.prepare(); two = await self.prepare('story-test-002')
        self.backend.gate = asyncio.Event()
        await self.controls.send('story-test-001', one['fingerprint'])
        with self.assertRaises(ValueError): await self.controls.send('story-test-002', two['fingerprint'])
        self.backend.gate.set(); await self.finish()
        self.assertEqual(self.backend.sends, 1)

    async def test_restart_during_upload_is_reported_as_uncertain(self):
        prepared = await self.prepare()
        payload, report = self.controls.load(self.backend.ident, 'story-test-001')
        report['status'] = 'uploading'; self.controls.save(self.backend.ident, 'story-test-001', report)
        self.assertEqual((await self.controls.send('story-test-001', prepared['fingerprint']))['status'], 'uncertain_do_not_retry')
        self.assertEqual((await self.controls.receipt('story-test-001'))['recorded_phase'], 'uploading')
        self.assertEqual(self.backend.sends, 0)

    async def test_failed_readback_can_be_reconciled_without_a_second_send(self):
        prepared = await self.prepare(); self.backend.read_error = TimeoutError()
        await self.controls.send('story-test-001', prepared['fingerprint'])
        self.assertEqual((await self.finish())['status'], 'uncertain_do_not_retry')
        self.backend.read_error = None
        self.assertEqual((await self.controls.reconcile('story-test-001'))['status'], 'verified')
        self.assertEqual(self.backend.sends, 1)

    async def test_owner_fingerprint_acl_and_media_mutation_fail_before_upload(self):
        prepared = await self.prepare()
        with self.assertRaises(ValueError): await self.controls.send('story-test-001', 'bad fingerprint')
        self.backend.allowed = False
        with self.assertRaises(PermissionError): await self.controls.send('story-test-001', prepared['fingerprint'])
        self.backend.allowed = True
        self.backend.ident += 1
        with self.assertRaises(ValueError): await self.controls.receipt('story-test-001')
        self.backend.ident -= 1
        payload, _ = self.controls.load(self.backend.ident, 'story-test-001')
        Path(payload['snapshot_path']).write_bytes(b'changed')
        with self.assertRaises(ValueError): await self.controls.send('story-test-001', prepared['fingerprint'])
        self.assertEqual(self.backend.uploads, 0)

    async def test_explicit_policy_and_narrow_paths(self):
        for values in ({'visibility': 'channel'}, {'period_seconds': 100}, {'cover_timestamp': float('nan')},
                       {'cover_timestamp': 0}, {'noforwards': 'yes'}, {'caption': 'x' * 2049}):
            with self.subTest(values=values), self.assertRaises(ValueError): await self.prepare(**values)
        self.backend.premium = False
        with self.assertRaises(ValueError): await self.prepare(period_seconds=21600)
        outside = self.root / 'outside.jpg'; shutil.copyfile(self.path, outside)
        with self.assertRaises(ValueError): await self.prepare(file_path=str(outside))
        link = self.root / 'files' / 'symlink.jpg'; link.symlink_to(outside)
        with self.assertRaises(ValueError): await self.prepare(file_path=str(link))
        self.controls.cache.rmdir()
        self.controls.cache.symlink_to(self.root / 'outside-cache')
        (self.root / 'outside-cache').mkdir()
        with self.assertRaises(ValueError): await self.prepare()


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_actual_photo_bytes_and_orientation(self):
        path = self.root / 'frame.jpg'
        Image.new('RGB', (90, 160)).save(path)
        self.assertEqual(inspect_media(path, None)['kind'], 'photo')
        Image.new('RGB', (160, 90)).save(path)
        with self.assertRaises(ValueError): inspect_media(path, None)
        path.write_bytes(b'not an image')
        with self.assertRaises(Exception): inspect_media(path, None)

    def test_synthetic_h264_video_and_cover_bounds(self):
        ffprobe = Path(__file__).resolve().parents[1] / 'bin' / 'ffprobe'
        ffmpeg = ffprobe.resolve().with_name('ffmpeg')
        if not ffprobe.exists() or not ffmpeg.exists(): self.skipTest('Local ffmpeg/ffprobe unavailable')
        path = self.root / 'synthetic.mp4'
        subprocess.run([str(ffmpeg), '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=108x192:r=10',
                        '-t', '0.3', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path)], check=True, capture_output=True, timeout=30)
        media = inspect_media(path, ffprobe)
        self.assertEqual((media['kind'], media['width'], media['height']), ('video', 108, 192))
        self.assertFalse(media['has_audio'])
        self.assertGreater(media['duration'], 0)
        self.assertLessEqual(media['duration'], 0.4)
        with self.assertRaises(ValueError): inspect_media(path, '/nonexistent/ffprobe')


class Client:
    def __init__(self): self.me = NS(id=12345, bot=False, premium=True); self.calls = []; self.response = None
    async def get_me(self): return self.me
    async def __call__(self, request): self.calls.append(request); return self.response
    async def upload_file(self, data, **kwargs): self.data = data; return NS(id=1)


class Runtime:
    def __init__(self): self.client = Client(); self.mcp = FastMCP('synthetic-stories'); self.denied = False
    def is_multi_mode(self): return False
    def get_client(self, account): return self.client
    async def ensure_connected(self, client): pass
    def check_chat_access(self, chat_id, entity): return 'restricted' if self.denied else None


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runtime = Runtime(); self.backend = SharedStoryBackend(self.runtime)
        self.payload = {'owner_id': 12345, 'caption': 'caption', 'visibility': 'contacts', 'period_seconds': 86400,
                        'noforwards': True, 'cover_timestamp': None, 'media': {'kind': 'photo'}}

    async def test_preflight_is_self_only_and_applies_acl(self):
        self.runtime.client.response = NS(count_remains=2)
        self.assertEqual(await self.backend.can_send(), 2)
        self.assertIsInstance(self.runtime.client.calls[-1].peer, types.InputPeerSelf)
        self.runtime.denied = True
        with self.assertRaises(PermissionError): await self.backend.can_send()

    async def test_owner_or_client_switch_is_rejected(self):
        await self.backend.owner()
        self.runtime.client.me.id = 999
        with self.assertRaises(PermissionError): await self.backend.owner()

    async def test_send_request_has_exact_privacy_period_random_id_and_personal_peer(self):
        from telegram_setup.bot_buttons import RuntimeBackend
        async def no_network(_): pass
        calls = []
        async def once(_, request): calls.append(request); return 'updates'
        with patch.object(RuntimeBackend, 'ensure_write_transport', no_network), patch.object(RuntimeBackend, '_once', once):
            self.assertEqual(await self.backend.send_once(NS(), self.payload, 2026), 'updates')
        self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertIsInstance(request.peer, types.InputPeerSelf)
        self.assertEqual(request.period, 86400); self.assertEqual(request.random_id, 2026)
        self.assertEqual(request.caption, 'caption'); self.assertTrue(request.noforwards); self.assertFalse(request.pinned)
        self.assertIsInstance(request.privacy_rules[0], types.InputPrivacyValueAllowContacts)

    def test_update_id_must_match_random_id(self):
        update = NS(updates=[types.UpdateStoryID(id=42, random_id=1)])
        self.assertEqual(self.backend.sent_id(update, 1), 42)
        with self.assertRaises(ValueError): self.backend.sent_id(update, 2)

    def story(self):
        now = datetime.now(timezone.utc)
        return types.StoryItem(id=42, date=now, expire_date=now+timedelta(seconds=86400),
                               media=NS(photo=NS(id=111, sizes=[NS(w=90, h=160)])),
                               caption='caption', noforwards=True, privacy=[types.PrivacyValueAllowContacts()])

    async def test_exact_readback_checks_caption_privacy_expiry_and_media(self):
        story = self.story(); self.runtime.client.response = NS(stories=[story])
        result = await self.backend.readback(42, self.payload)
        self.assertTrue(result['privacy_matches']); self.assertFalse(result['viewer_delivery_verified'])
        request = self.runtime.client.calls[-1]
        self.assertIsInstance(request, functions.stories.GetStoriesByIDRequest)
        self.assertIsInstance(request.peer, types.InputPeerSelf); self.assertEqual(request.id, [42])
        for key, value in (('caption', 'wrong'), ('privacy', [types.PrivacyValueAllowAll()]), ('id', 43),
                           ('expire_date', story.date+timedelta(seconds=21600))):
            old = getattr(story, key); setattr(story, key, value)
            with self.subTest(key=key), self.assertRaises(ValueError): await self.backend.readback(42, self.payload)
            setattr(story, key, old)

    async def test_video_readback_checks_size_geometry_and_cover(self):
        story = self.story(); attr = types.DocumentAttributeVideo(duration=2.0, w=90, h=160, video_start_ts=0.5)
        story.media = NS(document=NS(id=111, size=1000, attributes=[attr]))
        self.payload.update(cover_timestamp=0.5, media={'kind': 'video', 'bytes': 1000, 'width': 90, 'height': 160, 'duration': 2.0})
        self.runtime.client.response = NS(stories=[story])
        self.assertTrue((await self.backend.readback(42, self.payload))['media_metadata_matches'])
        attr.video_start_ts = 1.0
        with self.assertRaises(ValueError): await self.backend.readback(42, self.payload)


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_registration_exposure_and_required_explicit_fields(self):
        runtime = Runtime()
        with patch.dict(os.environ, {'TELEGRAM_EXPOSED_TOOLS': 'read-only+send_message'}, clear=True):
            self.assertTrue(register_optional_story_tools(runtime, Path('/synthetic')))
            tools = {t.name: t for t in await runtime.mcp.list_tools()}
            self.assertEqual(set(tools), NAMES)
            self.assertEqual(os.environ['TELEGRAM_EXPOSED_TOOLS'], 'read-only+send_message,' + ','.join(WRITE_TOOLS))
            self.assertEqual(set(tools['prepare_story'].inputSchema['required']), {'operation_id', 'file_path', 'visibility', 'period_seconds'})
            self.assertEqual(set(tools['send_story'].inputSchema['required']), {'operation_id', 'expected_fingerprint'})
            self.assertTrue(tools['can_send_story'].annotations.readOnlyHint)
            self.assertTrue(tools['send_story'].annotations.destructiveHint)
            self.assertNotIn('peer', tools['send_story'].inputSchema['properties'])

    async def test_optional_failure_preserves_existing_tools_and_exposure(self):
        runtime = Runtime()
        @runtime.mcp.tool()
        async def existing() -> str: return 'preserved'
        def partial(runtime, root):
            @runtime.mcp.tool()
            async def prepare_story() -> dict: return {}
            raise RuntimeError('synthetic')
        with patch('telegram_setup.story_tools.register_story_tools', partial), patch.dict(os.environ, {'TELEGRAM_EXPOSED_TOOLS': 'read-only+send_message'}, clear=True):
            self.assertFalse(register_optional_story_tools(runtime, Path('/synthetic')))
            self.assertEqual({t.name for t in await runtime.mcp.list_tools()}, {'existing'})
            self.assertEqual(os.environ['TELEGRAM_EXPOSED_TOOLS'], 'read-only+send_message')


if __name__ == '__main__': unittest.main()
