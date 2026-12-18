import asyncio
import unittest
import jsonschema
from mcp.server.fastmcp import FastMCP
from telegram_setup.transfer_jobs import TransferJobs, enable_pending_result, PENDING
from telegram_setup.peer_gateway import BinaryMetadata, structured


class TransferTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_then_completion_preserves_the_same_transfer(self):
        app = FastMCP('test')
        jobs = TransferJobs(wait=0.01)
        calls = []
        ready = asyncio.Event()
        result = dict(staging_id='a'*32, size=100, sha256='0'*64, expires_at=42,
                      file_name='x.mp4', mime_type='video/mp4')
        async def work():
            calls.append(1)
            await ready.wait()
            return structured(result)

        @app.tool(structured_output=True)
        async def download_attachment() -> BinaryMetadata:
            return await jobs.run(('test', 5), lambda: None, work)

        enable_pending_result(app, 'download_attachment')
        pending = await app.call_tool('download_attachment', {})
        self.assertEqual(pending.structuredContent, PENDING)
        schema = (await app.list_tools())[0].outputSchema
        jsonschema.validate(pending.structuredContent, schema)
        jsonschema.validate(result, schema)
        ready.set()
        finished = await app.call_tool('download_attachment', {})
        self.assertEqual(finished.structuredContent, result)
        self.assertEqual(calls, [1])

    async def test_revoke_during_poll(self):
        jobs = TransferJobs(wait=0.01)
        def revoke():
            raise PermissionError()
        await jobs.run(('uid', 2), lambda: None, lambda: asyncio.sleep(0.02))
        await asyncio.sleep(0.03)
        with self.assertRaises(PermissionError):
            await jobs.run(('uid', 2), revoke, lambda: asyncio.sleep(0))
