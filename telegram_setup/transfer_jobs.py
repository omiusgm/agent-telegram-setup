"""Keep long reads alive beyond a single remote tool deadline. No retry of a send."""
import asyncio
import hashlib
import json

from typing import Literal, Union
from pydantic import BaseModel, RootModel
from mcp.types import CallToolResult, TextContent
from mcp.server.fastmcp.exceptions import ToolError

PENDING = {
    'status': 'in_progress',
    'retry_after_seconds': 15,
    'next': 'Call the same tool with the same arguments to check this transfer.',
}


class PendingTransfer(BaseModel):
    status: Literal['in_progress']
    retry_after_seconds: Literal[15]
    next: str


def enable_pending_result(mcp, name):
    tool = mcp._tool_manager.get_tool(name)
    schema = tool.fn_metadata.output_schema
    if schema is not None:
        # FastMCP checks CallToolResult against the Python model as well as JSON Schema.
        model = tool.fn_metadata.output_model
        tool.fn_metadata.output_model = RootModel[Union[model, PendingTransfer]]
        # Keep properties available to clients which display top-level field hints.
        tool.fn_metadata.output_schema = {
            'type': 'object',
            'properties': {**schema.get('properties', {}), 'status': {'type': 'string'}},
            'anyOf': [schema, {'type': 'object', 'required': list(PENDING),
                               'properties': {k: {'const': v} for k, v in PENDING.items()}}],
        }
        tool.__dict__.pop('output_schema', None)  # SDK caches this separately on Tool.
    tool.description = (tool.description or '') + (
        ' If status=in_progress, poll this same operation with unchanged arguments after 15 s.')


class TransferJobs:
    """Private to a fixed-agent gateway. Keep short-lived results only for pending calls."""
    def __init__(self, wait=15):
        self.wait = wait
        self.tasks = {}

    def forget(self, key, task):
        if self.tasks.get(key) is task:
            self.tasks.pop(key)

    async def run(self, identity, authorize, work):
        authorize()
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).digest()
        task = self.tasks.get(key)
        if task is None:
            if len(self.tasks) >= 4:
                raise ToolError('file_transfer_busy')
            task = asyncio.create_task(work())
            self.tasks[key] = task

            def done(completed):
                if not completed.cancelled():
                    completed.exception()  # Observe failure even if the caller left.
                asyncio.get_running_loop().call_later(600, self.forget, key, completed)
            task.add_done_callback(done)
        await asyncio.wait({task}, timeout=self.wait)
        authorize()
        if not task.done():
            return CallToolResult(content=[TextContent(type='text', text=json.dumps(PENDING))],
                                  structuredContent=PENDING.copy())
        self.forget(key, task)
        return task.result()
